[OPEN] Debug session: home-videos-previous-games

## Symptoms
- Home page shows “Unable to load videos right now”.
- Home page does not show previous games as expected.

## Expected
- Home page loads recent NBA.com videos with thumbnails.
- Home page shows previous games (most recent date with games), with clickable box score links.

## Hypotheses
- A: NBA.com sitemap requests are timing out / blocked from this environment, returning empty video list.
- B: Video “recency” filter is too strict (no items pass), so UI shows the fallback message.
- C: Scoreboard historical URL format is wrong for non-today dates, so previous games cannot be fetched.
- D: `get_previous_games()` finds games but `home.html` doesn’t render due to missing `previous_games_date` or empty list.
- E: Cached empty results prevent later loads (cache TTL behavior).

## Evidence plan
- Instrument: log counts and key URLs attempted for videos + scoreboards, and the selected previous-games date.
- Reproduce: hit `/` and `/scores?date=<yesterday>` while debug server collects logs.

## Status
- Next: start debug server, add instrumentation, reproduce once (runId=pre-fix).
