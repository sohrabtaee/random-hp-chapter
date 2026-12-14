"""Weekly GitHub star surges, with star counts taken from the official GitHub API.

Runs in GitHub Actions (see .github/workflows/star-surges.yml). Writes:
  star-surges/result.json               every repo that gained 1,000+ stars in the past ~7 days
                                        (repos shown on last week's page go to "repeats", not "rows")
  star-surges/snapshots/YYYY-MM-DD.json exact star totals for every repo looked up this run

How it works:
  1. GH Archive (sampled star events) is scanned for the past 168 hours to find surging repos.
  2. Exact totals, creation dates, language etc. come from the GitHub GraphQL API.
  3. Weekly gain = total now - total in the snapshot taken 6-8 days ago by this script. The window reported in result.json is the true interval between the two.
     For a repo created inside the window, gain = total.
     For a repo with no snapshot from last week, the stars given in the last 7 full UTC days are
     summed from GitHub's daily star history (REST GET /repos/{o}/{r}/stargazers/history), within an
     API budget. (The stargazer list with starredAt is no longer readable for other people's repos:
     since GitHub's June 2026 change it is limited to a repo's admins and collaborators.)
     Only if that budget runs out is a gain estimated from the GH Archive sample (marked "estimate").
"""
import concurrent.futures as cf
import datetime as dt
import glob
import gzip
import io
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SNAP_DIR = os.path.join(HERE, "snapshots")
TOKEN = os.environ.get("STARS_TOKEN") or os.environ.get("GITHUB_TOKEN")
if not TOKEN:
    sys.exit("no GitHub token: set GITHUB_TOKEN (or STARS_TOKEN)")

now = dt.datetime.now(dt.timezone.utc)
end = now.replace(minute=0, second=0, microsecond=0) - dt.timedelta(hours=2)
hours = [end - dt.timedelta(hours=i) for i in range(168)]
start = hours[-1]
week_ago = now - dt.timedelta(days=7)
PAT = re.compile(rb'"type":"WatchEvent".*?"repo":\{"id":\d+,"name":"([^"]+)"|"repo":\{"id":\d+,"name":"([^"]+)".*?"type":"WatchEvent"')


class RateLimited(Exception):
    pass


class BudgetExhausted(Exception):
    pass


def http(url, data=None, headers=None, timeout=120, tries=4, resp_headers=None):
    """GET/POST with retries. 404 -> None. Primary rate limit -> RateLimited (no point waiting an hour)."""
    err = None
    for i in range(tries):
        wait = 2 ** i
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": "star-surges", **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                if resp_headers is not None:
                    resp_headers.update({k.lower(): v for k, v in r.headers.items()})
                return r.read()
        except urllib.error.HTTPError as e:
            h = {k.lower(): v for k, v in (e.headers or {}).items()}
            if resp_headers is not None:
                resp_headers.update(h)
            if e.code == 404:
                return None
            if e.code in (401, 422):
                raise
            if e.code in (403, 429):
                body = e.read()[:2000].lower()
                if h.get("x-ratelimit-remaining") == "0":  # primary rate limit: give up
                    raise RateLimited(f"{url}: rate limit exhausted until {h.get('x-ratelimit-reset')}")
                if h.get("retry-after", "").isdigit():  # secondary rate limit: wait as told
                    wait = min(int(h["retry-after"]), 300)
                elif e.code == 429 or b"secondary rate limit" in body:
                    wait = max(wait, 60)  # secondary limit without retry-after: wait at least a minute
                else:
                    raise  # a plain 403 (no access, repo blocked) won't fix itself
            err = e
        except Exception as e:
            err = e
        if i < tries - 1:
            time.sleep(wait)
    raise err


# ---------- 1. discovery from GH Archive ----------
def scan(h):
    url = f"https://data.gharchive.org/{h:%Y-%m-%d}-{h.hour}.json.gz"
    try:
        data = http(url)
        if data is None:
            return None
        out = {}
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as f:  # stream: an hour decompresses to ~1 GB
            for line in f:
                if b'"WatchEvent"' in line:
                    m = PAT.search(line)
                    if m:
                        n = (m.group(1) or m.group(2)).decode()
                        out[n] = out.get(n, 0) + 1
        return out
    except Exception as e:  # count as a missing hour rather than killing the whole run
        print(f"  {url}: {e}", file=sys.stderr)
        return None


raw_counts, missing = {}, 0
with cf.ThreadPoolExecutor(12) as ex:
    for res in ex.map(scan, hours):
        if res is None:
            missing += 1
            continue
        for k, v in res.items():
            raw_counts[k] = raw_counts.get(k, 0) + v
if missing > 24 or not raw_counts:
    sys.exit(f"GH Archive incomplete: {missing}/168 hourly files missing")
# GitHub names are case-insensitive: merge case variants, keyed by lower-case name.
counts, display = {}, {}
for k, v in sorted(raw_counts.items(), key=lambda kv: -kv[1]):
    lk = k.lower()
    counts[lk] = counts.get(lk, 0) + v
    display.setdefault(lk, k)


# ---------- previous snapshot (closest to 7 days ago, 6-8 days old) ----------
def load_prev():
    best = None
    for p in glob.glob(os.path.join(SNAP_DIR, "*.json")):
        s = json.load(open(p))
        age = abs((dt.datetime.fromisoformat(s["taken_at"]) - week_ago).total_seconds())
        if age <= 86400 and (best is None or age < best[0]):
            best = (age, s)
    return best[1] if best else None


prev = load_prev()
prev_totals = {k.lower(): v for k, v in (prev or {}).get("totals", {}).items()}
# Gains are measured over the real interval since the snapshot was taken (6-8 days), not a nominal 7.
since = dt.datetime.fromisoformat(prev["taken_at"]) if prev else week_ago


# ---------- 2. exact metadata from the GitHub GraphQL API ----------
budget = {"remaining": None}


def gql(query, variables=None):
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    raw = http("https://api.github.com/graphql", data=body,
               headers={"Authorization": f"bearer {TOKEN}", "Content-Type": "application/json"})
    d = json.loads(raw) if raw else {"data": None, "errors": [{"message": "HTTP 404"}]}
    rl = (d.get("data") or {}).get("rateLimit")
    if rl:
        budget["remaining"] = rl["remaining"]
    return d


FIELDS = ("nameWithOwner stargazerCount createdAt description isFork isArchived "
          "primaryLanguage { name } defaultBranchRef { name }")


def lookup_chunk(chunk, out):
    parts = []
    for j, n in enumerate(chunk):
        o, r = n.split("/")
        parts.append(f'r{j}: repository(owner: {json.dumps(o)}, name: {json.dumps(r)}) {{ {FIELDS} }}')
    try:
        d = gql("query { rateLimit { remaining } " + " ".join(parts) + " }")
    except RateLimited as e:
        sys.exit(f"GitHub GraphQL rate limit exhausted: {e}")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            sys.exit("GitHub GraphQL: bad credentials (check GITHUB_TOKEN / STARS_TOKEN)")
        d = {"data": None, "errors": [{"message": str(e)}]}
    except Exception as e:
        d = {"data": None, "errors": [{"message": str(e)}]}
    if d.get("data") is None:  # whole query failed (timeout, 502...): retry in halves, then skip
        errs = d.get("errors") or []
        if any(x.get("type") == "RATE_LIMITED" for x in errs):
            sys.exit(f"GitHub GraphQL rate limit exhausted: {errs}")
        if len(chunk) > 1:
            lookup_chunk(chunk[:len(chunk) // 2], out)
            lookup_chunk(chunk[len(chunk) // 2:], out)
        else:
            print(f"  lookup failed for {chunk[0]}: {errs}", file=sys.stderr)
        return
    for j, n in enumerate(chunk):  # missing/renamed-away repos come back null with a NOT_FOUND error
        v = d["data"].get(f"r{j}")
        if v:
            out[n] = v


def lookup(names):
    names = [n for n in names if n.count("/") == 1 and all(n.split("/"))]
    out = {}
    for i in range(0, len(names), 50):
        lookup_chunk(names[i:i + 50], out)
    return out


cands = sorted([n for n, c in counts.items() if c >= 8], key=lambda n: -counts[n])
seen = set(cands)
# Repos from last week's snapshot that still got some stars this week: their gain can be exact too.
cands += [n for n in prev_totals if n not in seen and counts.get(n, 0) > 0]
meta = lookup([display.get(n, n) for n in cands])
looked_up = sum(1 for n in cands if counts.get(n, 0) >= 8)
found = sum(1 for n in cands if counts.get(n, 0) >= 8 and display.get(n, n) in meta)
if found < 0.5 * looked_up:
    sys.exit(f"GitHub lookups failing: only {found}/{looked_up} succeeded")

repos = {}
for name, d in meta.items():
    fn = d["nameWithOwner"]  # GraphQL follows renames, so this can differ from the archived name
    r = repos.setdefault(fn.lower(), dict(
        repo=fn, sampled=0, total=d["stargazerCount"], created=d["createdAt"],
        language=(d.get("primaryLanguage") or {}).get("name"), description=d.get("description"),
        branch=(d.get("defaultBranchRef") or {}).get("name"), fork=d["isFork"], archived=d["isArchived"],
        aliases=set()))
    if name.lower() not in r["aliases"]:
        r["aliases"].add(name.lower())
        r["sampled"] += counts.get(name.lower(), 0)
for r in repos.values():
    r["aliases"].add(r["repo"].lower())


def ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


calib = [r["total"] / r["sampled"] for r in repos.values() if ts(r["created"]) >= start and r["sampled"] >= 10]
factor = statistics.median(calib) if len(calib) >= 5 else 50.0


# ---------- 3. weekly gains ----------
HIST_RESERVE = 50
rest_budget = {"remaining": None}
day_end = now.replace(hour=0, minute=0, second=0, microsecond=0)  # history uses whole UTC days
day_start = day_end - dt.timedelta(days=7)


def stars_from_history(repo):
    """Stars given in [day_start, day_end) from GitHub's daily star history; None if unavailable."""
    if rest_budget["remaining"] is not None and rest_budget["remaining"] < HIST_RESERVE:
        raise BudgetExhausted
    hdrs = {}
    try:
        raw = http(f"https://api.github.com/repos/{repo}/stargazers/history?per_page=3",
                   headers={"Authorization": f"bearer {TOKEN}", "Accept": "application/vnd.github+json"},
                   timeout=60, resp_headers=hdrs)
    except RateLimited:
        raise BudgetExhausted
    except Exception as e:
        print(f"  history failed for {repo}: {e}", file=sys.stderr)
        return None
    finally:
        if hdrs.get("x-ratelimit-remaining", "").isdigit():
            rest_budget["remaining"] = int(hdrs["x-ratelimit-remaining"])
    if raw is None:
        return None
    weeks = json.loads(raw)
    if not isinstance(weeks, list) or not all(isinstance(w, dict) and "week" in w for w in weeks):
        return None
    lo, hi = day_start.timestamp(), day_end.timestamp()
    if len(weeks) >= 3 and min(w["week"] for w in weeks) > lo:
        return None  # a full page that does not reach back to the window start
    total = 0
    for w in weeks:
        for i, c in enumerate(w.get("days") or []):
            if lo <= w["week"] + i * 86400 < hi:
                total += c
    return total


to_count = []
for r in repos.values():
    old = next((prev_totals[a] for a in r["aliases"] if a in prev_totals), None)
    if old is not None:
        r["gain"], r["method"] = r["total"] - old, "exact"
    elif ts(r["created"]) >= since:
        r["gain"], r["method"] = r["total"], "exact"
    else:
        r["gain"], r["method"] = min(round(r["sampled"] * factor), r["total"]), "estimate"
        if r["gain"] >= 300:  # could plausibly be 1,000+; look it up exactly
            to_count.append(r)
counted = failed_in_a_row = 0
for r in sorted(to_count, key=lambda r: -r["gain"]):
    try:
        c = stars_from_history(r["repo"])
    except BudgetExhausted:
        break
    if c is None:  # this repo stays an estimate; keep going with the others
        failed_in_a_row += 1
        if failed_in_a_row >= 10:
            print("  star history failing for every repo; leaving the rest as estimates", file=sys.stderr)
            break
        continue
    failed_in_a_row = 0
    r["gain"], r["method"] = c, "exact"
    counted += 1


# ---------- no repeats: drop repos shown on last week's page ----------
# Last week's page showed a top 10 plus up to 5 personal picks. Those repos are left out of this
# week's ranked list, so the page's top 10 and its picks are filled by the next ranked repos.
# Sources, all combined:
#   - PREVIOUS_SHOWN (workflow input): every repo last week's page showed, as the page update passes it.
#   - The top 10 of the previous result.json, if it is 3-10 days old (that was last week's top 10).
#   - If the previous result.json is from this same week (a rerun), its own exclusion list is reused.
REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
TOP_N = 10


def load_previous_shown():
    shown = {n for n in re.split(r"[\s,]+", os.environ.get("PREVIOUS_SHOWN", "")) if REPO_NAME.match(n)}
    try:
        old = json.load(open(os.path.join(HERE, "result.json")))
        age = now - dt.datetime.fromisoformat(old["generated_at"])
    except (OSError, ValueError, KeyError):
        return shown
    if age < dt.timedelta(days=3):  # a rerun this week: keep the list that run used
        shown |= set(old.get("previous_shown", []))
    elif age <= dt.timedelta(days=10):
        shown |= {r["repo"] for r in old.get("rows", [])[:TOP_N]}
    return shown


previous_shown = sorted(load_previous_shown(), key=str.lower)
prev_lower = {n.lower() for n in previous_shown}
for r in repos.values():
    r["new"] = ts(r["created"]) >= now - dt.timedelta(days=30)
    r["repeat"] = bool(r["aliases"] & prev_lower)  # aliases also catch a repo renamed since last week
    del r["aliases"]
ranked = sorted([r for r in repos.values() if r["gain"] >= 1000], key=lambda r: -r["gain"])
rows = [r for r in ranked if not r["repeat"]]
repeats = [r for r in ranked if r["repeat"]]
for i, r in enumerate(ranked, 1):
    r["rank"] = i  # overall rank among all 1,000+ repos, repeats included
    del r["repeat"]

# ---------- outputs ----------
os.makedirs(SNAP_DIR, exist_ok=True)
snap_name = f"{now:%Y-%m-%d}.json"
snap = dict(taken_at=now.isoformat(), source="GitHub GraphQL API",
            totals={r["repo"]: r["total"] for r in repos.values()})
json.dump(snap, open(os.path.join(SNAP_DIR, snap_name), "w"), separators=(",", ":"))
for p in glob.glob(os.path.join(SNAP_DIR, "*.json")):  # keep 3 weeks of snapshots
    if os.path.basename(p) != snap_name:
        taken = dt.datetime.fromisoformat(json.load(open(p))["taken_at"])
        if now - taken > dt.timedelta(days=21):
            os.remove(p)
json.dump(dict(generated_at=now.isoformat(), window_start=since.isoformat(), window_end=now.isoformat(),
               source="GitHub GraphQL API (totals), GitHub star history API (daily counts), GH Archive (discovery)",
               factor=round(factor, 1), prev_used=bool(prev), prev_taken_at=(prev or {}).get("taken_at"),
               history_window=[day_start.isoformat(), day_end.isoformat()],
               counted_exactly=counted, missing_hours=missing, snapshot=f"snapshots/{snap_name}",
               count=len(ranked), previous_shown=previous_shown, repeats=repeats, rows=rows),
          open(os.path.join(HERE, "result.json"), "w"), indent=1)
n_est = sum(r["method"] == "estimate" for r in rows)
print(f"{len(ranked)} repos gained 1,000+ stars; {len(repeats)} left out as shown last week; "
      f"{len(rows)} ranked; {len(rows) - n_est} exact, {n_est} estimated; "
      f"snapshot from last week: {prev['taken_at'] if prev else 'none'}; counted from star history: {counted}; "
      f"GraphQL points left: {budget['remaining']}; REST requests left: {rest_budget['remaining']}")
for r in rows[:10]:
    print(f"  {r['repo']} +{r['gain']} ({r['method']})")
