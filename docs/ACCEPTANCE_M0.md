# Milestone 0 acceptance runbook

Brief: "Accept when a one-hour run can be reconstructed call by call from the log and computed cost is within 5% of the provider dashboard."

## Before
1. Pick a day with no other use of the `ao-harness` Console workspace (no smoke tests or dry runs), so the Console's daily cost for that workspace is the acceptance run alone.
2. Plug the laptop in and stop it sleeping for the run: `powercfg /change standby-timeout-ac 0` (undo afterwards with `powercfg /change standby-timeout-ac 30`, or your usual value).
3. Start inside working hours (08:00–18:00 Pacific, Mon–Fri), or add `--ignore-hours` (recorded in the manifest).

## Run (60 minutes, 20-minute heartbeat = 3 wakes, about $3.30 expected, hard cap $5)
```
uv run ao run config/conditions/operon_m0.yaml --duration 60m
```
Note the run id it prints (`runs/<id>`).

## Check
```
uv run ao verify runs/<id>        # hash chain, JSONL mirror, blobs -> RESULT: PASS
uv run ao reconstruct runs/<id>   # N/N matched (re-derived == logged == wire) -> RESULT: PASS
uv run ao cost runs/<id>          # harness-computed spend, per call
uv run ao ui                      # http://127.0.0.1:8765, the run call by call
```

## Cost comparison
1. Wait for the Console usage to settle (it can lag; next day is safest).
2. Console → Cost → filter workspace `ao-harness` → the run's date (UTC; the run window is printed by `ao cost`).
3. `uv run ao cost runs/<id> --console-usd <figure>` prints the difference and PASS/FAIL against 5%.
4. Exa spend is separate: compare `tool exa/search` in `ao cost` with the Exa dashboard.

## Pass criteria
- verify: PASS
- reconstruct: every model call matched, RESULT: PASS
- cost: difference ≤ 5%
- no `nonstandard_pricing` incidents and no "possibly billed" calls (if any, they explain a gap)
