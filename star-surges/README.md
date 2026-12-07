# Star surges

A weekly GitHub Action (`.github/workflows/star-surges.yml`, Mondays 04:17 UTC) finds the repositories that gained 1,000+ stars in the past 7 days and commits `result.json` here. A scheduled Claude task reads that file to update the results page.

- **Discovery:** GH Archive's sampled star events point to which repos are surging.
- **Star counts:** these come from the official GitHub GraphQL API, using the workflow's own `GITHUB_TOKEN`.
  - Weekly gain = total now - total in last week's snapshot (`snapshots/`).
  - Repos created this week: gain = total.
  - Repos with no snapshot from last week: the stars given this week are counted from GitHub's stargazer list (by `starredAt`).
  - Only if the API budget runs out is a gain estimated from GH Archive; those rows have `"method": "estimate"`.
- **Optional:** add a `STARS_TOKEN` secret (a fine-grained PAT with public read access) to raise the API budget above `GITHUB_TOKEN`'s.

Run it by hand from the Actions tab (**GitHub star surges → Run workflow**).
