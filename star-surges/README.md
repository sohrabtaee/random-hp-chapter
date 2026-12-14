# Star surges

A GitHub Action (`.github/workflows/star-surges.yml`, run by hand, with no schedule) finds the repositories that gained 1,000+ stars in the past week and commits `result.json` here. The weekly Claude task that updates the results page starts the run itself, waits for it to finish (retrying if it fails), then reads that file.

- **Discovery:** GH Archive's sampled star events point to which repos are surging.
- **Star counts:** these come from the official GitHub API, using the workflow's own `GITHUB_TOKEN`.
  - Weekly gain = total now - total in the snapshot from 6-8 days ago (`snapshots/`). `window_start` in `result.json` is when that snapshot was taken, so the window is the real interval (not always exactly 7 days).
  - Repos created inside the window: gain = total.
  - Repos with no total in that snapshot: the stars of the last 7 full UTC days are summed from GitHub's daily star history (`GET /repos/{owner}/{repo}/stargazers/history`; window in `history_window`). The old stargazer list with `starredAt` can't be used: since June 2026 GitHub only shows it to a repo's admins and collaborators.
  - Only if the API budget runs out (or the history call fails for a repo) is a gain estimated from GH Archive; those rows have `"method": "estimate"`.
- **Snapshots:** each run saves the totals it looked up (from the GitHub API only); snapshots older than 21 days are deleted. A first run on 2026-12-07 saved `snapshots/2026-12-07.json`, so the scheduled run on 2026-12-14 compares against it. Repos not in that snapshot get their gain from the star history.
- **No repeats:** repos shown on last week's page (its top 10 and its picks) are moved from `rows` to `repeats`, so this week's top 10 and picks are filled by the next ranked repos. The run's `previous_shown` input takes every repo the page showed last week (owner/name, separated by spaces or commas). The top 10 of the previous `result.json` is always left out too, if that file is 3-10 days old. A rerun in the same week reuses the earlier run's list. `previous_shown` in `result.json` lists what was left out.
- **Optional:** add a `STARS_TOKEN` secret (a fine-grained PAT with public read access) to raise the API budget above `GITHUB_TOKEN`'s 1,000 per hour.

Start it from the Actions tab (**GitHub star surges → Run workflow**), or with `POST /repos/sohrabtaee/random-hp-chapter/actions/workflows/star-surges.yml/dispatches` and body `{"ref":"main","inputs":{"previous_shown":"owner/a owner/b ..."}}`. Then wait for the run to finish and check that `generated_at` in `result.json` is new.

## Reading the results (scheduled Claude task)

The OSSInsight API was shut down on 2026-12-04, so the weekly page update should no longer look up star totals itself. Instead it reads this Action's output:

1. Fetch `https://raw.githubusercontent.com/sohrabtaee/random-hp-chapter/main/star-surges/result.json`.
2. Stop with an error if `generated_at` is more than 2 days old (the Action didn't run or failed; check the Actions tab).
3. Use `rows` as the ranked 1,000+ list, for both the top 10 and the picks. It already leaves out last week's repos; `count` still counts them, and they are listed in `repeats`. Each row has `rank` (overall, counting the left-out repeats), `repo`, `gain`, `method` (`exact` / `estimate`), `total`, `created`, `new` (created in the last 30 days), `language`, `description`, `branch`, `fork`, `archived`, `sampled`. `window_start`, `window_end`, `factor` and `count` are at the top level, as before.
4. For the snapshot the page embeds, fetch the file named in `snapshot` (relative to `star-surges/`). It is no longer needed for next week's gains, which come from `snapshots/` here.
