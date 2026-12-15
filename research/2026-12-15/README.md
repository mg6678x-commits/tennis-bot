# Model tests, Dec 15 2026

Data and scripts from the Dec 15 test session. Results:

- **Pre-match winner (993 Challenger matches, Nov 17 - Dec 15):** nothing beat Polymarket's closing price.
  Tested: Elo (sheet file is from ~Dec 1, so it leaks earlier results; no gain after Dec 1), surface,
  altitude, indoor, home country, fatigue, price drift, time of day. Pinnacle close slightly better (222 matches).
  Hints to watch: favorites at 75c+ (85.6% priced, 89.4% won), indoor favorites (+5 pts), altitude favorites (-5 pts).
- **Sets/games:** the point model overrated 3-setters and overs at every price. Correction in
  model.SIDE_CAL (fitted here, `calib.py`). Real rates by favorite price are in the betting skill.
- **Serve stats (hold/break %, 14 matches):** no help for totals, much worse for winners (`serve_test.py`).
- **Live winner (5,467 snapshots, 106 ITF matches):** model and market both underrate the player ahead;
  scaling the score effect by 1.5 beat the market (`live.py`) -> model.SCORE_BOOST.
  Set 1 winners at 70-95c went 68-4 -> SET 1 WINNER alert.
- **Score lag (498 big score changes, 1-minute snapshots):** price moves before the feed's score; no
  lag to exploit at 1-minute resolution (`lag.py`). Finer test: lagtest.py.

Files: feats.json (one row per Challenger match with features and results),
live_snapshot_rows.json, score_change_events.json, and the scripts that made them.
Big raw downloads (events.json, price histories) were not kept; build.py / pull_events.py recreate them.

## Per-level sets/games correction (later Dec 15)
Each level fitted on its own settled matches (fitlvl.py, itf_wta_rows.json): Challenger 775,
M15 409, M25 164, W15 330, W35 144, W50+WTA 256. Matches whose pre-match price sat at a stale
50c were left out (many ITF markets never trade before the start). ITF third sets are often a
match tiebreak (counted as 1 game), which lowers ITF game totals. Note: on Polymarket only
Challenger and WTA events have set/games markets; ITF events are moneyline only.
