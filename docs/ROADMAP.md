# Roadmap to v0.8

Set 12-21 with Joe. v0.8 is a claim, not a feature list:

**The Cove forecast beats weather.gov on every field a person reads, at every lead, on independent truth, and keeps doing it
without hand maintenance.**

Milestones (set 12-21 so we know when we are behind; the digest prints them daily from analysis/runlog/roadmap.json and flags
a gate BEHIND when it is more than 3 days past due and not done):

| Due | Milestone |
|---|---|
| 2026-12-31 | Gate 4: runs itself |
| 2027-01-10 | Gate 5: smaller machine; Gate 1: station-truth table |
| 2027-01-24 | Gate 2: every level field has a win or a verdict; Gate 3: card verdict |
| 2027-01-31 | **v0.8 ships** |

Risk outside our control: the rain reads (pp, pa) need wet days. A dry January can stall gate 2 on rain without the work being
behind; then roadmap.json marks it waiting_on_weather and the digest says so instead of BEHIND. Mark a gate done by setting
its "done" date in roadmap.json.

| # | Gate | Exit criterion | Status 12-23 (gate 2 updated 12-30) |
|---|---|---|---|
| 1 | Measure what a person feels | The vs-weather.gov table also on station/Mesonet truth for t, h and pp, where station truth is clean; a field counts as beating weather.gov only if it wins on both. dp, ws, wg and wd stay on URMA (station wind pool includes model and airport values), and the scoreboard says so. | DONE 12-23: the digest's SELECTOR block prints t/h vs weather.gov on stations and URMA since each serve change; pp has no station truth. |
| 2 | No field merely level | Every field x band is "winning" on the Losing list, or carries a ledger verdict that no available input moves it. | 12-23: cc 2-23h and pa 0-5h have no-ship verdicts for every input on hand; wg rescale and L2 delta verdicts too. Open: ECMWF gust (~01-10), ensemble pp (~01-05; early read 12-30 no gain), rain timing (01-10). Closed since: GEM t now serves in the 2-5h nudge (v0.7.244); ws residual no ship (12-30). |
| 3 | The 10-day card wins | Card highs, lows and rain % for days 0-6 beat weather.gov at >= 10 valid days each. | Days 2+ graded on real weather.gov since 12-13; v0.7.224 average-with-weather.gov read ~01-04. |
| 4 | Runs itself | Every served table refit by the cloud refitter (none by hand); a staleness alarm on each; a fallback serving more than one tick raises an alert; the digest writes nothing a deploy can ship. | DONE 12-22: t_resid_gbm refit nightly in the cloud (v0.7.225); deploys ship HEAD only, digest churn cannot ship (12-21); fallback-streak and refit-staleness alarms (v0.7.226). |
| 5 | Smaller machine | Code that cannot reach a served hour is deleted; docs/SERVED_PATH.md describes the whole system. | DONE 12-22: 6 dead collector modules + 19 dead digest scripts and 6 tables deleted (v0.7.227-229); three off-but-wired modules kept and documented in SERVED_PATH.md. |

Out of scope for v0.8: new UI, area averages (Cove only), cloud layers beyond the GOES check (no independent truth).

Order of work: 4 -> 5 -> 1, with 2 and 3 on their dated reads (12-22 ensemble pp, 12-28 t model, 12-29 GEM, 12-31 cc,
~01-04 card, ~01-10 ECMWF gust).

## After v0.8

**v0.9 (direction only; dated milestones are set the day v0.8 ships):** beat weather.gov on the days that matter, not just on
average. Score the forecast's big misses (share of hours badly wrong, worst-day error) on fronts, storms, sea-breeze days and
gale gusts, where a person remembers the forecast. Plan one stage ahead in detail; never date a stage before the one before it ships.
