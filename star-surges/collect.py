"""Weekly GitHub star surges, with star counts taken from the official GitHub API.

Runs in GitHub Actions (see .github/workflows/star-surges.yml). Writes:
  star-surges/result.json               every repo that gained 1,000+ stars in the past 7 days
  star-surges/snapshots/YYYY-MM-DD.json exact star totals for every repo looked up this run

How it works:
  1. GH Archive (sampled star events) is scanned for the past 168 hours to find surging repos.
  2. Exact totals, creation dates, language etc. come from the GitHub GraphQL API.
  3. Weekly gain = total now - total in the snapshot taken ~7 days ago by this same script.
     For a repo created inside the window, gain = total.
     For a repo with no snapshot from last week, the stars given in the window are counted
     one by one from GitHub's stargazer list (starredAt), within an API budget.
     Only if that budget runs out is a gain estimated from the GH Archive sample (marked "estimate").
"""
import concurrent.futures as cf
import datetime as dt
import glob
import gzip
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


def http(url, data=None, headers=None, timeout=120, tries=4):
    err = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": "star-surges", **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            err = e
        except Exception as e:
            err = e
        time.sleep(2 ** i)
    raise err


# ---------- 1. discovery from GH Archive ----------
def scan(h):
    data = http(f"https://data.gharchive.org/{h:%Y-%m-%d}-{h.hour}.json.gz")
    if data is None:
        return None
    out = {}
    for line in gzip.decompress(data).splitlines():
        if b'"WatchEvent"' in line:
            m = PAT.search(line)
            if m:
                n = (m.group(1) or m.group(2)).decode()
                out[n] = out.get(n, 0) + 1
    return out


counts, missing = {}, 0
with cf.ThreadPoolExecutor(12) as ex:
    for res in ex.map(scan, hours):
        if res is None:
            missing += 1
            continue
        for k, v in res.items():
            counts[k] = counts.get(k, 0) + v
if missing > 24 or not counts:
    sys.exit(f"GH Archive incomplete: {missing}/168 hourly files missing")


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


# ---------- 2. exact metadata from the GitHub GraphQL API ----------
budget = {"remaining": None}


def gql(query, variables=None):
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    raw = http("https://api.github.com/graphql", data=body,
               headers={"Authorization": f"bearer {TOKEN}", "Content-Type": "application/json"})
    d = json.loads(raw)
    rl = (d.get("data") or {}).get("rateLimit")
    if rl:
        budget["remaining"] = rl["remaining"]
    return d


FIELDS = ("nameWithOwner stargazerCount createdAt description isFork isArchived "
          "primaryLanguage { name } defaultBranchRef { name }")


def lookup(names):
    out = {}
    for i in range(0, len(names), 50):
        chunk = names[i:i + 50]
        parts = []
        for j, n in enumerate(chunk):
            if n.count("/") != 1:
                continue
            o, r = n.split("/")
            parts.append(f'r{j}: repository(owner: {json.dumps(o)}, name: {json.dumps(r)}) {{ {FIELDS} }}')
        if not parts:
            continue
        d = gql("query { rateLimit { remaining } " + " ".join(parts) + " }")
        if d.get("data") is None:
            sys.exit(f"GitHub GraphQL failed: {d.get('errors')}")
        for j, n in enumerate(chunk):
            v = d["data"].get(f"r{j}")
            if v:
                out[n] = v
    return out


cands = sorted([n for n, c in counts.items() if c >= 8], key=lambda n: -counts[n])
seen = {n.lower() for n in cands}
cands += [n for n in (prev or {}).get("totals", {}) if n.lower() not in seen]
meta = lookup(cands)
looked_up = sum(1 for n in cands if counts.get(n, 0) >= 8)
found = sum(1 for n in cands if counts.get(n, 0) >= 8 and n in meta)
if found < 0.5 * looked_up:
    sys.exit(f"GitHub lookups failing: only {found}/{looked_up} succeeded")

repos = {}
for name, d in meta.items():
    fn = d["nameWithOwner"]
    r = repos.setdefault(fn, dict(
        repo=fn, sampled=0, total=d["stargazerCount"], created=d["createdAt"],
        language=(d.get("primaryLanguage") or {}).get("name"), description=d.get("description"),
        branch=(d.get("defaultBranchRef") or {}).get("name"), fork=d["isFork"], archived=d["isArchived"]))
    r["sampled"] += counts.get(name, 0)


def ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


calib = [r["total"] / r["sampled"] for r in repos.values() if ts(r["created"]) >= start and r["sampled"] >= 10]
factor = statistics.median(calib) if len(calib) >= 5 else 50.0


# ---------- 3. weekly gains ----------
STAR_PAGE = """query($o: String!, $n: String!, $c: String) { rateLimit { remaining }
  repository(owner: $o, name: $n) { stargazers(first: 100, after: $c, orderBy: {field: STARRED_AT, direction: DESC}) {
    pageInfo { hasNextPage endCursor } edges { starredAt } } } }"""
RESERVE = 100


def count_stars_since(repo, since):
    """Exact number of current stargazers who starred at or after `since`; None if the API budget ran out."""
    o, n = repo.split("/")
    total, cursor = 0, None
    while True:
        if budget["remaining"] is not None and budget["remaining"] < RESERVE:
            return None
        d = gql(STAR_PAGE, {"o": o, "n": n, "c": cursor})
        sg = ((d.get("data") or {}).get("repository") or {}).get("stargazers")
        if sg is None:
            return None
        for e in sg["edges"]:
            if ts(e["starredAt"]) < since:
                return total
            total += 1
        if not sg["pageInfo"]["hasNextPage"]:
            return total
        cursor = sg["pageInfo"]["endCursor"]


to_count = []
for r in repos.values():
    if r["repo"].lower() in prev_totals:
        r["gain"], r["method"] = r["total"] - prev_totals[r["repo"].lower()], "exact"
    elif ts(r["created"]) >= week_ago:
        r["gain"], r["method"] = r["total"], "exact"
    else:
        r["gain"], r["method"] = min(round(r["sampled"] * factor), r["total"]), "estimate"
        if r["gain"] >= 600:  # could plausibly be 1,000+; count it exactly
            to_count.append(r)
counted = 0
for r in sorted(to_count, key=lambda r: -r["gain"]):
    c = count_stars_since(r["repo"], week_ago)
    if c is None:
        break
    r["gain"], r["method"] = c, "exact"
    counted += 1
for r in repos.values():
    r["new"] = ts(r["created"]) >= now - dt.timedelta(days=30)
rows = sorted([r for r in repos.values() if r["gain"] >= 1000], key=lambda r: -r["gain"])

# ---------- outputs ----------
os.makedirs(SNAP_DIR, exist_ok=True)
snap = dict(taken_at=now.isoformat(), source="GitHub GraphQL API",
            totals={r["repo"]: r["total"] for r in repos.values()})
json.dump(snap, open(os.path.join(SNAP_DIR, f"{now:%Y-%m-%d}.json"), "w"), separators=(",", ":"))
for p in sorted(glob.glob(os.path.join(SNAP_DIR, "*.json")))[:-6]:  # keep the last 6 snapshots
    os.remove(p)
json.dump(dict(generated_at=now.isoformat(), window_start=week_ago.isoformat(), window_end=now.isoformat(),
               source="GitHub GraphQL API (totals, stargazer dates); GH Archive (discovery)",
               factor=round(factor, 1), prev_used=bool(prev), prev_taken_at=(prev or {}).get("taken_at"),
               counted_exactly=counted, missing_hours=missing, count=len(rows), rows=rows),
          open(os.path.join(HERE, "result.json"), "w"), indent=1)
n_est = sum(r["method"] == "estimate" for r in rows)
print(f"{len(rows)} repos gained 1,000+ stars; {len(rows) - n_est} exact, {n_est} estimated; "
      f"snapshot from last week: {'yes' if prev else 'no'}; counted from stargazers: {counted}; "
      f"API points left: {budget['remaining']}")
for r in rows[:10]:
    print(f"  {r['repo']} +{r['gain']} ({r['method']})")
