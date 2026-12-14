# Star surges

A weekly GitHub Action (`.github/workflows/star-surges.yml`, Mondays 04:17 UTC, with backup runs at 05:37 and 06:43 that skip themselves if the week's results already exist) finds the repositories that gained 1,000+ stars in the past week and commits `result.json` here. A scheduled Claude task reads that file to update the results page.

- **Discovery:** GH Archive's sampled star events point to which repos are surging.
- **Star counts:** these come from the official GitHub API, using the workflow's own `GITHUB_TOKEN`.
  - Weekly gain = total now - total in the snapshot from 6-8 days ago (`snapshots/`). `window_start` in `result.json` is when that snapshot was taken, so the window is the real interval (not always exactly 7 days).
  - Repos created inside the window: gain = total.
  - Repos with no total in that snapshot: the stars of the last 7 full UTC days are summed from GitHub's daily star history (`GET /repos/{owner}/{repo}/stargazers/history`; window in `history_window`). The old stargazer list with `starredAt` can't be used: since June 2026 GitHub only shows it to a repo's admins and collaborators.
  - Only if the API budget runs out (or the history call fails for a repo) is a gain estimated from GH Archive; those rows have `"method": "estimate"`.
- **Snapshots:** each run saves the totals it looked up (from the GitHub API only); snapshots older than 21 days are deleted. A first run on 2026-12-07 saved `snapshots/2026-12-07.json`, so the scheduled run on 2026-12-14 compares against it. Repos not in that snapshot get their gain from the star history.
- **Optional:** add a `STARS_TOKEN` secret (a fine-grained PAT with public read access) to raise the API budget above `GITHUB_TOKEN`'s 1,000 per hour.

The schedule only fires once the workflow is on the default branch (`main`). Run it by hand from the Actions tab (**GitHub star surges → Run workflow**).

## Reading the results (scheduled Claude task)

The OSSInsight API was shut down on 2026-12-04, so the weekly page update should no longer look up star totals itself. Instead it reads this Action's output:

1. Fetch `https://raw.githubusercontent.com/sohrabtaee/random-hp-chapter/main/star-surges/result.json`.
2. Stop with an error if `generated_at` is more than 2 days old (the Action didn't run or failed; check the Actions tab).
3. Use `rows` as the ranked 1,000+ list. Each row has `repo`, `gain`, `method` (`exact` / `estimate`), `total`, `created`, `new` (created in the last 30 days), `language`, `description`, `branch`, `fork`, `archived`, `sampled`. `window_start`, `window_end`, `factor` and `count` are at the top level, as before.
4. For the snapshot the page embeds, fetch the file named in `snapshot` (relative to `star-surges/`). It is no longer needed for next week's gains, which come from `snapshots/` here.
