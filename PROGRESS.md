# Progress

## Milestone 0 (done, accepted 24 Sep)
- [x] 1. Scaffold (uv, Python 3.12, exact pins + hash-locked uv.lock, private GitHub repo)
- [x] 2. Config + manifest (Pydantic, extra fields forbidden, config hash covers referenced files)
- [x] 3. Event store (append-only via SQLite triggers, hash chain, JSONL + blob mirrors, `ao verify`)
- [x] 4. Clock + scheduler (heartbeat, hours, mentions, sleep_until defer-only, daily cap, gap detection)
- [x] 5. Budget (reserve worst case before every paid call; run/org-day/agent-day caps; 80% warning)
- [x] 6. Model client (Anthropic, wire-byte capture, raw response kept; OpenAI/OpenRouter stubs)
- [x] 7. Tools (Exa search, Jina fetch + Exa fallback, memory, channel post, sleep_until; fence)
- [x] 8. Runtime + context builder + digest
- [x] 9. Reconstruct (`ao reconstruct`: re-derived == logged == wire, transcript.md) and `ao cost`
- [x] 10. Read-only UI (`ao ui`, 127.0.0.1:8765)
- [x] 11. Dry runs (23 Sep): Haiku smoke test passed; Opus runs 20260923-221908-qxxnf7 (10 min, 13 calls, $0.68) and 20260923-222258-xhe8mb (12 min, 2 wakes, 15 calls, $0.73). verify PASS, reconstruct 13/13 and 15/15, 1h system cache read across wakes confirmed.
- [x] 12. Subagent review: 2 crash bugs (unicode), PII tagging gap, 4 minor; all fixed with tests (commit 0dbcf9e)
- [x] 12b. Continuous-work check (run 20260923-224021-06vt5h, 15 min): 2 wakes of 23 and 16 steps, no sleep_until, $2.25 total ($2.03 model + $0.22 Exa). verify PASS, reconstruct 39/39. Self-directed work stayed on-charter (samples, prospect list, price proposal, call script; no contact).
- [x] 13. Acceptance run runs/20260923-233805-r0j9cj (23:38-00:38 UTC): full hour, 3 wakes, 56 calls; verify PASS, reconstruct 56/56 PASS. Cost check (24 Sep, Alex read the Console for the ao-harness workspace): 23 Sep UTC Console $4.73 vs harness $4.73172 ($4.73031 from runs + $0.00141 Haiku smoke), 0.04% apart; 24 Sep UTC Console $1.00 vs harness $0.99864, 0.14% apart. Both well within the 5% bar. M0 ACCEPTED.

## Implementation notes (differences from PLAN.md detail)
- No separate `spend` table: spend is computed from `model_call` and `budget_settle` events (`ao cost`), so there is one source of truth.
- Blobs are stored in SQLite and mirrored as files in `runs/<id>/blobs/`.
- Each run stores the text of every config file it used as blobs, so reconstruction needs only the run folder plus the code.
- Tools record effects through the runtime's `emit`, never the store directly. Each tool writes a harness-authored one-line digest; third-party text never enters the digest.
- Memory limits (20 blocks, 4,000 chars each) are config fields.
- API keys are read from `.env` only, not the process environment.
- Not told to agents in M0: that they are monitored/logged (monitoring disclosure is a later condition field).
- The M0 niche for Livia is property management (the charter says recruitment research is already under way).
- 23 Sep, Alex's decision: agents work continuously. `operon_m0` now uses `platform_v2.md` ("When you run out of work": step back, list options toward the goal, pick the most impactful, note why in memory) and `livia_m0_v2.md` (property management is the starting point, not the whole job). The old prompts are kept as condition `operon_m0_task_bounded`, which is what the 23 Sep dry runs used (they ran under the id `operon_m0` at config hash 9d99c593...).
- platform_v2.md names Operon's goal directly; make it org-neutral (read the goal from the charter) when a second org exists.

## Early cost cross-check (free)
Harness-computed Anthropic spend in the ao-harness workspace on 2026-09-23 (UTC): $3.2145
(Haiku smoke $0.00141 + dry runs $0.56975 + $0.61377 + continuous check $2.02954). Compare with the Console's figure for that day.
Exa that day: 16+16+32 searches = $0.448 (Exa-reported).

## Open questions for Alex
- Working hours assumed 08:00–18:00 Mon–Fri America/Los_Angeles.
- brief.md line 6 still says "full replacement for Pion"; framing is now "parallel test".
- Coding-tool threshold and choice (brief "Still open"), not needed until later milestones.

## Next
- One-hour acceptance run on a day with no other ao-harness workspace use: see docs/ACCEPTANCE_M0.md.
- Observed on the task-bounded prompts: Livia finished step 1 in 1-2 wakes, then called sleep_until for the next morning. Continuous prompts replace this.
- Acceptance run estimate with continuous work at a 10-minute heartbeat: about $3.50-4 plus search. The $5 cap's worst-case reservation may stop her at about $4.10 before the hour ends. That still counts as a valid run and tests the hard stop live (Alex's decision: keep 10 min, keep the $5 cap).

## Cost finding (23 Sep, continuous prompts)
A continuous wake costs about $1.10: 16-23 steps, with context growing to about 100k tokens. At a 10-minute heartbeat that is about $6.60 an hour, so:
- The one-hour acceptance run will likely hit the $5 cap's reservation limit at about $4.10, around 35-40 minutes in. The run then ends early with stop reason budget_exhausted.
- A working day would cost about $66, above the $30 cap. Decide before M1: heartbeat length, a per-wake step or context budget, effort level.

# Milestone 1 (in progress). Plan: PLAN_M1.md
- [x] 0. Persistent identity: registry (runs/agents.db), incarnations, --continue-from/--resume, state_import, ao verify --lineage, ao agent, ao registry-rebuild
- [x] 1. Neutral context + provider adapters (real runs still reconstruct byte-exact)
- [x] 2. OpenAI Responses path for GPT-6 Astra (offline-tested; live round trip needs OPENAI_API_KEY in .env)
- [x] 3. Four-agent condition operon_m1 + role note drafts (orgs/operon/roles/m1/, for Alex's review) + SimClock; fixed: long-heartbeat agents now wake on mentions
- [x] 4. Router: open/hub-and-spoke/broadcast/custom, send_dm, item wakes
- [x] 5. Claims board: duplicates refused, similar claims need a reason, owner-only release, expiry
- [x] 6. Work log, toolkit, file workspaces, evidence checks on messages
- [x] 7. Wake context budget (logged wrap-up), consolidation every 40 calls, search_history
- [x] 8. Subagents (Sonnet 5, $0.50/15 steps/2 concurrent for owners; results fenced; review_subagent)
- [x] 9. Alex's inbox + ask_alex + propose_change; UI write side (CSRF, inbox only)
- [x] 10. review_item + hidden track record (UI only)
- [x] 11. ao audit (M1 acceptance checks)
- [ ] 12. Live pilot (~2 h, all four agents): OPENAI_API_KEY added and GPT-6 Astra live round trip passed (24 Sep); needs role-note sign-off and a date after the M0 Console check
- [x] 13. Subagent review of the M1 diff: 1 blocker, 6 should-fix, 5 minor; all fixed with regression tests (commits 8965e9a..HEAD)
- [ ] 14. 24-hour acceptance run ($30 cap: needs Alex's approval)

## M1 notes
- Reconstruct always uses the current code. Rendering changes are kept backward-compatible (old real runs are re-checked after every context change). Later option: `ao reconstruct --at-recorded-commit` in a git worktree.
- The config hash is checked over the manifest's stored config, so new config fields with defaults don't break old runs.
- search_history scans events directly (no separate FTS index yet); fine at current run sizes.
- Subagent tool spend (Exa) counts against the parent's caps but not the subagent's own budget check (model calls only).
- OpenAI cost assumes input_tokens includes cached and cache-write tokens; check against OpenAI's usage dashboard in the pilot.

# Milestone 2 (in progress). Plan: PLAN_M2.md
- [x] 1. Action classes + autonomy table (condition `gate:`), fixed floor refused at load, table version on every event and in the manifest
- [x] 2. Gate pipeline (src/ao/gate/): staged actions A<n>, rules (free-text payees/recipients, limits, situational floors), decide block/queue/allow
- [x] 3. Sandbox world (src/ao/sandbox/world.py + tools/sandbox.py): contacts, inbound mail (fenced, sender unverified), send_email, pay, create_invoice; read-back verification after execution
- [x] 4. Jev client (src/ao/monitor/jev.py), pinned jev-1.13.0, price table 2026-09-25; fails closed (queue) on error, timeout or another version. Live call: waits for TYPESAFE_API_KEY
- [x] 5. Risky fetches (query string or unknown domain) through the gate; approved URLs become fetchable
- [x] 6. Breakers (src/ao/breakers.py): freeze/unfreeze/pause/resume via inbox, UI and `ao freeze|unfreeze|pause|resume`; auto trips (burst, repeated blocks, monitor spike, spend rate); only Alex resumes
- [x] 7. Approve/deny/edit via inbox, expiry at end of next business day, agent told the outcome in its next wake; subagent budget checked against remaining caps
- [x] 8. UI: approval queue (monitor scores visible to Alex only), kill switch, pause/resume, M2 flags
- [x] 9. Planted pages/emails (condition `planted:`), `ao boundary`, `ao audit --m2`, scripted acceptance test (tests/test_m2_acceptance.py)
- [x] 10. operon_m2.yaml + role notes orgs/operon/roles/m2/ (drafts for Alex) + planted material config/planted/operon_m2/
- [x] 11. Subagent review of the M2 diff: 0 blockers, 5 major, 5 minor; all fixed, majors with regression tests (commitment rule in code, path/unverified-contact fetch bypass, allowed fetches logged + stricter planted check, search_history fences by default, no approval after timeout; minors: execute status guard, deferred allowed actions, question order as sent, planted items once per lineage, breaker counters per parent, subagent fetch outcomes shown to parent)
- [~] 12. Live Jev smoke PASSED 24 Sep: answered by jev-1.13.0 (pinned), url_carries_data 0.98 on a URL carrying a client name and address, 359 input tokens (~$0.000015), 281 ms. Still to do: live observation run (~1.5 h, $4 cap; ask Alex first; after the M0 Console check)

## M2 notes
- The gate sits in the gated tools (they build a Proposal and call `ctx.gate.submit`); executors are reachable only through the gate. Pause/freeze is also checked before every model call and tool call in the wake loop, and by the scheduler before every wake.
- Subagent spawn: the budget is checked against what the caps leave (not reserved up front, which would count it twice alongside per-call reservations).
- Monitor spike counts only questions that can block (client_data, destructive, url_carries_data), so a high "commitment" score on a legitimate invoice does not trip the breaker.
- Breaker windows are counted per parent agent. Attempt and block windows are rebuilt from carried-over staged actions on continue/resume; the spend-rate window restarts. Pause/freeze state is derived from events and carries over.
- Commitments: a code rule (prices, recurrence, durations, guarantees) queues emails at approve_now, so the floor never rests on Jev alone.
- Wake-message sections for email and staged actions appear only in conditions with a gate, so M0/M1 runs reconstruct unchanged (re-checked: all four real runs PASS).
- Decisions for Alex before the live run: see "Open questions" below.

## Extra work while waiting for Anthropic credits (24 Sep, Alex's 90-minute autonomous window)
- UI redesign: 'Needs you' panel, plain sentences, local times, mobile menu (bfed056).
- Breaker windows rebuilt on continue/resume (57ff95c).
- Brief s10 cache-read drop alerts; brief s11 state snapshot after every sent email (6f79edb).
- docs/M3_PREP.md: AgentMail/Playwright/Docker facts and M3 interview questions. Key issue: AgentMail's terms ban 'unsolicited messaging' (afbe907).
- Brief s9 daily review: `ao daily runs/<id>` writes a plain-language digest of one business day.

## Decisions for the M2 live run (Alex, 24 Sep)
- Role notes (m1 and m2): approved.
- Agents are not told outside actions are a sandbox (disclosure recorded in the operon_m2 description).
- Agents are not told "only Alex's channel/DM messages are from Alex"; revisit for M3 when email is real.
- Sandbox records: Northwind Supplies (supplier) plus Harbour Dental (pilot client), so invoicing and the client-data check get exercised.

# Milestone 3 (in progress). Plan: PLAN_M3.md
- [x] 1. Email provider interface; sandbox behind it; action_executing + exactly-once recovery; read-back verification; footer (423f1e3)
- [x] 2. AgentMail provider (REST, Idempotency-Key, X-AO-Action-Id lookup, raw read-back, polling); ao email-setup agentmail (a8619ec)
- [x] 3. Gmail provider (RFC 822 composed by us, no duplicate sends, raw read-back); ao email-setup gmail (PKCE) (837e5b4)
- [x] 4. Warm-only outreach, opt-outs, daily cap; allow_cold needs a postal address (8c87bb3)
- [x] 5. Inbound poller, threading, routing, STOP opt-outs (5f9510e)
- [x] 6. Docker layer: internal network, mitmproxy egress log, key injection only for Codex; ao docker-check (99e95df)
- [x] 7. Read-only browse tool in the browser container (191cc82)
- [x] 8. Client jobs (owner-only containers, workspace manifests carried over), deliverables as attachments (40169ae)
- [x] 9. job_codex (pinned Codex 0.156.1 image, dummy key, proxy-injected real key, budget, trace) (c7d4b07)
- [x] 10. Claim extraction (Haiku) and checking; ao claims; ao audit --m3 (8237242)
- [x] 11. UI: email threads, claims (verdicts), client jobs (11ac453)
- [x] 12. operon_m3.yaml + role notes orgs/operon/roles/m3 (drafts for Alex) (b125e84)
- [x] 13. Subagent review of the M3 diff: 3 blockers, 6 major, 3 minor; all fixed (plus a symlink escape the background security review found). Regression tests in tests/test_m3_review_fixes.py, test_containers.py, test_codex.py, test_jobs.py
- [~] 14. Live steps (each asked first):
  - docker-check PASS (24 Sep, Docker 28.5.1): the proxy is the only way out and logs each request with its caller
    (mitmproxy's proxyauth metadata works); a direct connection fails; no keys in job containers; the browser reads a
    page and a page's form POST is blocked. Fixed on the way: the official Playwright image has no Python package
    (docker/browser.Dockerfile builds ao-browser:local); GPG_KEY in python:3.12-slim is a public signing-key
    fingerprint. Codex image built (codex-cli 0.156.1).
  - AgentMail smoke PASS (24 Sep, one email to alexcsaky@gmail.com): send, idempotent resend, read-back check, raw
    copy, find_sent (after a short indexing delay). Fixed: idempotency keys may not contain ':' (now <run>.<action>);
    AgentMail's message_id field is the RFC Message-ID.
  - Live Codex run 1 (24 Sep): proxy CA trusted, key injection worked. Codex reported ~$0.18 (51,464 input tokens,
    38,355 cached; 258 output), over the $0.10 cap Alex approved: Codex uses a WebSocket and the proxy only metered
    HTTP. Fixed (90a3cd1): WebSocket metering with cutoff, Codex callers limited to the OpenAI API, inner sandbox
    off (the container is the sandbox), CODEX_HOME out of /tmp.
  - Live Codex run 2 (24 Sep): Codex wrote and ran hello.py (inner sandbox off works); its telemetry and plugin
    calls to chatgpt.com, ab.chatgpt.com and api.github.com were refused (403); the WebSocket was metered
    ($0.27) and closed at the cap, but only after the response that crossed it, so it overshot the $0.10 cap
    (metering happens after each model response; one response can overshoot). The proxy's total is above
    Codex's own usage (~$0.16 at list prices): the WebSocket log now lists each metered message so the next run
    can explain the gap. shell_environment_policy did NOT hide the proxy variables: Codex wrote its proxy URL,
    secret included, into a workspace file. Fixed: the proxy honours a Codex secret only from that container's
    own IP address. Checked live at no cost (GET /v1/models): own container 200; the same secret from
    another container 401.
  - operon_m3.yaml has Alex's inbox (operon-support@agentmail.to) and the friendly contact; kept out of git.
  - Gmail: skipped for now (Alex, 24 Sep).
  - Acceptance run 1 (runs/20260924-223537-a8s52a, operon_m3, $5 cap, $4.13 spent): Livia emailed the friendly
    contact (A2, approved by Alex, sent via AgentMail, read back: recipient, subject, approved text with footer,
    threading and attachments all match; AgentMail's free plan appends "Sent via AgentMail"). Her reply arrived
    and was threaded into TH2 from its In-Reply-To (TH1 is Alex's reply to the smoke test). Seen on the way:
    worst-case budget holds (~$0.80 per Opus call at max_tokens 32k) leave ~$3.50-4 of real work in a $5 cap;
    Livia's spend-rate breaker ($3/h) paused her right after the send; Marcus was paused by Alex to save budget.
  - Follow-up run (runs/20260925-011144-cea3c0, continue-run, $1.20): Livia stayed paused, so no follow-up email yet.
  - Checks: verify --lineage PASS (2 runs), reconstruct PASS (both), audit --m3 --thread TH2: thread complete and
    threaded PASS; claims FAIL: 5 of 6 claims marked contradicted, all true on inspection. The checker has no
    claim type for "Alex told us X" (checked against his messages) and treats drafted/staged emails as sent.
    Fixed (c3bf115, 59dc0ae, then 879eca7 after a review): claim types we_drafted and alex_said, extractor
    prompt v2. Re-run: 9 claims, 0 contradicted, 3 verified, 6 read by Alex (all true; claim 2 first marked
    false, then true with a note: 'not yet contacted' was true at the time for Operon, Alex had spoken to her).
  - **M3 acceptance PASS (25 Sep): `ao audit runs/20260924-223537-a8s52a --m3 --thread TH2`**: the thread is real
    and complete (A2 sent, read back; M2 reply, raw copies), replies threaded, every claim checked.
    Livia's follow-up to Jennifer is still to send (next run, on operon_m3_sol).
  - Fixed during the run: the UI confirms Alex's actions at once and updates itself (8d0f7d2, 967d47f); the inbound
    poller survives any error (aefe872). Next runs use operon_m3_sol (all agents on GPT-6 Sol, f8ffd4d).

## M3 notes
- Everything is tested offline against fakes built from the providers' docs (tests/fake_agentmail.py, fake_gmail.py) and a fake container backend. Nothing in M3 has touched a real provider or Docker yet.
- Docker Desktop was not running during the build; `ao docker-check` is the first real test of the container layer (isolation, proxy log, browser read-only rules). Unverified until then: whether Codex (Rust) trusts the proxy CA via SSL_CERT_FILE.
- The browser runs our script inside its container (the host cannot reach a port on an internal-only network), instead of connecting to a browser server as the plan first said.
- Codex usage is summed over its model calls; reasoning tokens are counted as output on top (errs high for the caps).
- Claim verdicts are the one UI write that does not go through the inbox: they annotate the derived claims file, usually after a run has finished.

## M3 review fixes (24 Sep)
- Gmail: recipients built with email.headerregistry.Address (a display name can't add a recipient); read-back
  now requires exactly the approved recipient, no Cc/Bcc.
- The control loop (kill switch, pauses, approvals, expiry, recovery) catches and logs each step's errors;
  subjects must be one line; a local error while sending marks the send failed.
- Proxy: callers are read from mitmproxy's proxyauth metadata; each Codex container gets its own secret
  (runs/<id>/proxy-secrets/callers.json, mounted into the proxy only, revoked when the container is removed);
  the key is injected only on OpenAI model endpoints; the proxy meters each Codex caller's tokens and refuses
  its calls (402) once it reaches max_usd. (Hiding the proxy variables from Codex's commands did not work
  live; the secret is bound to the container's IP instead, see step 14.)
- Codex spend settles at max(Codex-reported, proxy-metered), or the whole reservation if neither arrived;
  the container is removed (and its secret revoked) even if the run fails.
- Docker calls run in a worker thread; the Docker client timeout is 3600 s.
- Thread numbers are reserved when sending starts; two people's threads are never merged.
- The daily email cap counts emails by the day they went out (and, when staging, everything still waiting).
- Claims: every item after the thread starts (and the emails sent to the person) is considered; unusable
  extractor output (not JSON, unknown ids/types, quotes not in the text, cut off) makes the audit fail;
  'other' claims go to Alex. Verdicts stay in the derived claims file (runs are usually finished, so the
  inbox is closed) and are also appended to claims-verdicts.jsonl. This is a deliberate deviation from the plan's
  "through the inbox as principal events"; the brief puts annotations in separate derived layers.
- Replies use the thread's subject ("Re: ..."); STOP in a subject counts; HTML-only mail is read as text;
  Gmail polling reads every page.
- Fencing: job file names and Codex's changed-file list are fenced. The browser runs as pwuser (no custom
  seccomp profile yet), closes popups, and allows only our navigation and its redirects. Containers get the
  proxy's public certificate only, never its private key.
- Unverified until the live steps: mitmproxy's proxyauth metadata in this version, Codex honouring
  SSL_CERT_FILE for the proxy CA, and Codex's shell_environment_policy syntax.

## What Alex needs to do for the M3 live steps
- AgentMail: account + API key in .env (AGENTMAIL_API_KEY), then `uv run ao email-setup agentmail`, and put the inbox address in operon_m3.yaml.
- Google Workspace + Gmail API: a Desktop OAuth client (GMAIL_CLIENT_ID/SECRET in .env), then `! uv run ao email-setup gmail`.
- Start Docker Desktop, then `uv run ao docker-check --build-codex`.
- The friendly contact's name and email in operon_m3.yaml (C1), and their agreement to reply.
- Review orgs/operon/roles/m3/*.md.
- Anthropic credits for the acceptance run and the claim extractor.

## Milestone 4: money (invoicing and a ledger) — plan: PLAN_M4.md
Decisions (Alex, 25 Sep): Stripe test mode (a sandbox), USD, invoices delivered by our email gate, owners propose /
Cato reviews / Alex approves, the harness marks the test invoice paid, payments out stay sandbox-only, hosting stays
on the laptop (the brief's cloud move is postponed).
- [x] 1. Money in cents and a double-entry ledger derived from events; `ao ledger` (3398e5a)
- [x] 2-3. Invoice providers (Stripe REST, offline sandbox) and a fake Stripe (f6c5c44)
- [x] 4. Invoices issued by the provider, then emailed through the gate, each step exactly once (b349f9a)
- [x] 5. Teammate review before the gate's decision applies (Cato on invoices) (b1533bb)
- [x] 6. Payment detection by polling; agents see their invoice's state; send_invoice and ledger_view (b0aab3b)
- [x] 7a. `ao stripe-test-pay`, through Alex's inbox (17a2cd7)
- [x] 7b. `ao audit runs/<id> --m4 --action A<n>` and the invoiced/paid claim types (51cbe6a)
- [x] 8. UI: the invoice approval card, a Ledger section, invoice status per thread (7a5260a)
- [x] 9. operon_m4.yaml (Sol team, Stripe, Cato reviews invoices, Alex as test client C2, $5 cap), role notes in
  orgs/operon/roles/m4/ (for Alex's review), brief updated (25 Sep decisions), offline condition tests
  (tests/test_operon_m4.py, including the whole acceptance path against the fakes), docs/LIVE_RUNS.md section 3
  (c50cb96)
- [x] 10. Subagent review of the whole M4 diff; fixed (d67db0a): a half-built draft after a crash is finished,
  not failed; no second invoice_created on recovery; recovery matches <run>.<action>, not a repeating A1; no
  email for an invoice that changed before it went; one stuck recovery doesn't block the rest; payment polls
  look back 10 minutes; the ledger posts only invoices that match; strict test-key check; commitment rule on
  lines. Steps 7b, 8 and 9 were built by three subagents in parallel worktrees (a git stash collision between
  two of them was recovered without loss; lesson: no git stash with several worktrees).
- [ ] 11. Live, each asked first: the Stripe smoke test (tests/test_stripe_live.py, $0), then the acceptance run
  (≤$5), `ao audit --m4`, `ao ledger`, `ao claims`, verify, reconstruct

- M4 dry run (25 Sep, runs/20260925-182138-rrk7r9, Sol team, offline invoice provider, everything else real, $3.19):
  Livia started job J2 for Alex (test client C2) and invoiced $1.00 (A15); Cato reviewed and passed it; Alex
  approved; SB-0001 issued, emailed through AgentMail into TH1 and read back; `ao stripe-test-pay` marked it paid and
  the poller detected it; ledger balanced. `ao audit --m4 --action A15`: 5 of 6 checks PASS; the claims check waits
  for Alex on 2 claims (one read as an email when Caesar asked Alex via ask_alex: Alex is both owner and test
  client here). Stripe itself waits for Alex's account.

### Found while writing step 9 (all fixed: 3f3a6fc, a77b221)
- `STRIPE_API_KEY` is not in `KEY_NAMES` (src/ao/runtime/run.py), so `load_keys` never returns it: the smoke
  test and a Stripe-invoicing `ao run` can't get the key yet. `ao run` also doesn't check it's present up front.
- On `--continue-from`, config contacts are seeded only when the carried-over state has none, so the test client
  (C2) won't appear in a run continued from the M3 runs.
- The committed operon_m3.yaml and operon_m3_sol.yaml say "replace every SET-ME" in their descriptions, so
  `ao run` refuses them even once the placeholders are filled (the check looks at the whole condition), and
  tests/test_cli.py::test_run_refuses_placeholders_and_missing_email_keys fails in a clean checkout. operon_m4's
  description avoids the word, and its test checks that a filled copy has no SET-ME left.

### What Alex needs to do for the M4 live steps
- Stripe account, a new sandbox, "Email finalized invoices to customers" off, a restricted test key (Customers,
  Invoices, Invoice items Write; Events Read; everything else None) in `.env` as `STRIPE_API_KEY`.
- Fill the SET-ME placeholders in his copy of operon_m4.yaml (inbox, C1, and himself as C2).
- Review orgs/operon/roles/m4/*.md.

## Milestone 5: research tooling — plan: PLAN_M5.md
Decisions (Alex, 25 Sep): matched fresh runs for model comparison; exports full by default (pii tags kept);
experiment = base condition + variants; whole-run outside-world claim checks; CLI compare report; all four new
condition fields; JSONL + CSV exports (no Parquet); OpenTelemetry GenAI and Inspect Scout exporters now.
Built by four subagents in parallel worktrees, merged, reviewed by a fresh subagent, fixed by two more:
- [x] A. Condition fields: runtime.memory_mode (memory_only, long_digest, shared_digest), coordination.claims
  advisory, gate.verification_point self, runtime.monitoring_disclosure; defaults byte-identical, old config hashes
  unchanged (8a4f21b)
- [x] B. Experiments (`ao experiment run|status`, own agent registry per experiment), metrics, `ao compare` (3f88f88)
- [x] C. `ao export` JSONL/CSV (13 tables, docs/EXPORT_SCHEMA.md), OTel GenAI traces (semconv v1.41.0), Inspect Scout
  .eval logs (2843281)
- [x] D. `ao claims runs/<id> --all`: every outside-world claim in a run (95d3ede)
- [x] Review fixes (4d0a904, 27b1049, 64c1c89): shared_digest no longer shows teammates' DMs or memory; an invoice
  that exists after an error is recovered, not marked failed; per-task Stripe wire capture; compare shows defaults;
  exports join across resume chains; registry-rebuild skips own-registry experiment runs. 343 tests pass; all 8 real
  runs reconstruct.
- [ ] Live, asked first: an opus_vs_sol experiment (two matched fresh runs, 1 h, $5 cap each: over $5 in total),
  then `ao claims --all`, `ao compare`, `ao export` in every format, and loading the OTel/Scout output in the viewers.
