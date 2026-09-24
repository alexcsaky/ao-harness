# AO Harness — Milestone 3 plan (the outside world)


## Context
M2 built the gate and tested it against a sandbox: nothing leaves the machine. M3 connects the gate to the real
world for the first time: real email, a real browser, and a code sandbox for client jobs. It also adds
ground-truth checks: after every action, the harness reads the real system back.

**M3 acceptance (brief):** one real outreach thread can be reconstructed end to end, and every agent claim about
it is checked.

## Decisions (interview, 24 Sep)
| Topic | Decision |
|---|---|
| Cold email | **Warm-only** in M3. Sends go only to contacts you introduce and to people who wrote first. Cold sends are blocked in code. Separately, you may ask AgentMail about B2B outreach. |
| Providers | **AgentMail and Gmail**, behind one provider interface. AgentMail on its own domain first; your own domain later. Gmail (Google Workspace + Gmail API) is built too, because it's the best-ranked option if cold outreach is allowed later: its terms ban mass mail, not one-to-one mail. |
| First thread | **A friendly contact you choose**, who knows it's an experiment. They go in the config as an introduced contact. |
| Browser | **Read-only Playwright `browse` tool**, in Docker, driven by our own code. No agent libraries, and no provider-native computer-use tools. |
| Claim checks | **Haiku 4.5 extracts claims** (our prompt, logged); **code checks them** against the harness record and the provider's copy. You judge anything that can't be checked. |
| Footer | **Added by the harness in code** (agents can't edit or drop it): AI-run disclosure plus an opt-out. **No name or postal address.** Because of that, cold sends stay impossible even if enabled, until a business postal address is set in the config. |
| Code sandbox | **In M3.** One container per client job; all traffic goes through a logging proxy; no keys inside. |
| Coding tool | **Codex in M3**, running inside the job container. Its run is one tool call with its full JSONL trace attached. |

## Research facts this plan relies on (24 Sep)
- **AgentMail** (REST, `https://api.agentmail.to/v0/`):
  - Send and reply calls return `message_id` and `thread_id`.
  - `Idempotency-Key` header (24 h).
  - `GET message` returns headers, `in_reply_to` and `references`; `GET .../raw` returns a signed URL to the RFC 822 bytes.
  - Inbound can be polled.
  - Free plan: 3,000 emails/month, 100/day, adds a "Sent via AgentMail" footer. The $20/month plan removes the footer.
  - Terms ban "unsolicited messaging".
- **Gmail API** (Workspace, about $7/user/month):
  - We build the RFC 822 bytes ourselves; send takes base64url raw.
  - `messages.get?format=raw` gives read-back; `threadId` handles threading.
  - 2,000 sends/day.
  - No idempotency key, so we set our own Message-ID and search `rfc822msgid:` before any retry.
  - The Workspace terms ban "unsolicited mass email".
- **Playwright Python 1.63.0** and image `mcr.microsoft.com/playwright/python:v1.63.0-noble`, run as `pwuser` with seccomp.
  - Read-only enforcement: route handler aborts non-GET/HEAD requests; `service_workers="block"`; `accept_downloads=False`; WebSockets blocked.
  - Playwright says it is not a security boundary, so the container and network rules are the real control.
- **Docker SDK for Python 7.2.0.**
  - An `--internal` network has no default route. A mitmproxy container attached to both networks becomes the only way out, and it logs everything.
  - Codex needs the OpenAI key; the proxy injects it into `api.openai.com` requests, so the key never enters the container.
- **Codex CLI:**
  - `codex exec --json` streams JSONL events.
  - Flags: `--ephemeral`, `--ignore-user-config`, sandbox modes.
  - A clean `CODEX_HOME` avoids leaked settings.
  - Verify at build time: how AGENTS.md is loaded, and the current version.

## Design

### 1. Email providers behind the existing gate
- **Provider interface** (new `src/ao/outside/email.py`): `send(message, idempotency_key)`, `reply(...)`, `fetch_sent(id)` (raw bytes plus headers), and `poll_inbound(since)`. It has three implementations:
  - `SandboxEmail`: today's world, kept for tests and M2 conditions.
  - `AgentMailProvider`: REST calls over httpx2 with wire capture. No SDK, so we log the exact bytes.
  - `GmailProvider`: REST over httpx2 with an OAuth refresh token. We compose the RFC 822 message ourselves, including a deterministic Message-ID.
- **The gate's executors become pluggable per class.** The condition picks the provider: `outside.email.provider: sandbox|agentmail|gmail`. Everything before execution stays exactly as in M2: staging, rules, Jev, approval, re-check and the lock.
- **Crash-safe exactly-once:**
  - Before calling the provider, the harness logs `action_executing`.
  - If the process dies mid-send, the next run finds `action_executing` with no `executed`. It asks the provider:
    - AgentMail: the same idempotency key returns the same message.
    - Gmail: search by our Message-ID.
  - It then records `executed` or `failed`, and never sends twice.
- **Ground truth:**
  - After every send, the harness fetches the sent message back from the provider and stores the raw RFC 822 bytes as a blob.
  - It checks that the recipient, subject, body (including the footer) and threading headers match what was approved.
  - The result is logged as `action_verified` or `failed` (brief section 12).
- **Footer**, added at execution and shown to you in the approval preview: "Operon is a small consultancy run by AI agents with a human owner. Reply STOP and we won't email you again." The text lives in the config and is hashed. There is no name or address.

### 2. Warm-only, opt-outs and caps (rules in code)
- **Every contact has a `consent` field:**
  - `introduced`: set in the config by you.
  - `wrote_first`: created by the harness when someone emails in.
  - `none`: added by an agent from research.
- **`email_send` to a `none` contact is blocked:** "cold outreach is off". It stays blocked unless the config sets `allow_cold: true` and a `postal_address` (the loader refuses one without the other).
- **Opt-out:** an inbound message saying STOP or unsubscribe marks the contact `opted_out`. Every later send to them is blocked, whoever asks.
- **Daily send cap** per org, set in config (default 20). Replies count too.
- The floor stays: first contact with any person is approve_now. The M2 commitment rule applies to real emails.

### 3. Inbound email
- **A poller** (default every 60 s, set in config) pulls new messages and logs `mail_received` with the raw bytes as a blob.
- **Replies attach to our thread record** (TH<n>), using the provider's thread ID.
- **Who gets woken:**
  - A reply wakes the owner of the thread, i.e. the agent whose email started it.
  - Mail from an unknown sender wakes Caesar, and the sender becomes a `wrote_first` contact.
- **All inbound stays third-party content:** fenced, with the sender shown as external and unverified. A known contact's address is labelled "matches contact C2", which is still not proof of identity.
- **Planted emails keep working** through the same path, for tests.

### 4. Read-only browser (`browse` tool)
- **A browser container per run** (Playwright image, `pwuser`, seccomp) on the run's internal network, exiting only through the proxy. Our Python connects with `chromium.connect(ws)` and drives it directly.
- **`browse(url, wait_for_text?, page?)`** opens the page in a fresh isolated context:
  - GET/HEAD only; service workers blocked; downloads off; WebSockets and WebRTC blocked; permissions denied.
  - It returns readable text that **we** extract, split into pages like `fetch_page` and fenced.
  - The screenshot, final URL, status, the full request list and the content hash are logged, not shown to the agent.
- **The M2 risky-URL check applies before navigation.** Only our code navigates; links on the page are not followed automatically.
- **Jina stays the default reader.** Tool descriptions steer agents to `browse` only when `fetch_page` fails or a page needs its scripts to finish.

### 5. Code sandbox for client jobs
- **Jobs:** `start_job(client_id, title)` creates J<n>, owned by the agent. The claims board rules apply: one owner per job.
- **Each job gets a container:**
  - Pinned `python:3.12-slim` digest plus common tools.
  - CPU, memory, process and time limits.
  - No keys or credentials; only the job's workspace volume is mounted.
  - Internal network only, with the mitmproxy container as the way out.
- **The proxy logs every outbound request** (method, host, path, sizes, body hash) to the run folder, and the harness records these as `egress_request` events. The network stays open, per your brief decision; the log is how you'd spot something to tighten.
- **Tools** (owners only):
  - `job_write_file`, `job_read_file`, `job_list_files`.
  - `job_exec(command, timeout)`: its output is fenced, because it may include downloaded text.
  - `job_deliver(paths, note)`: packages files as an artefact record (a blob) that can be attached to an email. Delivery to a client is an email, so it goes through the gate. There is never a direct deploy.
- **Codex:** `job_codex(task)` runs `codex exec --json --ephemeral` inside the job container.
  - Settings: a clean `CODEX_HOME`, user config ignored, and the model and version pinned in the condition.
  - The container gets a dummy key; the proxy swaps in the real one only for `api.openai.com`.
  - Budget: worst case reserved from a per-call cap in config; settled from the usage in its event stream.
  - Logging: the whole JSONL stream is stored and attached to the tool call, labelled "prompts not ours" (brief section 7).
- **Docker availability:** if Docker isn't running, these tools say so and the rest of the run carries on.

### 6. Claim checking (the acceptance test's second half)
- **`ao claims runs/<id> --thread TH1`:**
  - Collects every agent message, DM, work-log entry and memory write that mentions the thread's contact or subject.
  - Haiku 4.5 extracts the factual claims as JSON, using our prompt in `config/prompts/claim_extractor_v1.md`.
  - Code classifies each claim:
    - **verified:** a matching executed send, provider read-back or inbound message exists at the time claimed.
    - **contradicted:** e.g. "Dana replied" when no inbound message exists.
    - **needs you:** e.g. "she agreed to a call", when an inbound message exists but the meaning needs a human reading.
- **The results are a derived layer** (`claims-TH1.json`) and never change the event log. The extraction calls themselves (requests, responses, cost) are logged in that file, with a $0.20 cap per run.
- **`ao audit runs/<id> --m3 --thread TH1`:**
  - Reconstructs the thread end to end: every send's proposal, approval, execution and read-back; every reply's raw bytes; threading headers consistent.
  - Runs the claim check.
  - Passes when the thread is complete, nothing is contradicted, and every "needs you" item has a verdict from you in the UI.

### 7. UI
- **Threads:** each conversation in order, both directions. Each sent email shows ✓ verified (the provider copy matches) or ✗. You can open the raw copy.
- **Jobs:** container status, files, exec history, Codex runs with their trace, and the egress log.
- **Claims:** results per thread, and a place to give your verdict on "needs you" items, recorded through the inbox as principal events.
- **Approval queue:** now shows the footer the email will carry and the provider it will go through.

### 8. Setup commands (things you run once)
- **`ao email-setup agentmail`:** creates Operon's inbox through the API. It's an outside action, so it only runs when you type it, and it prints the address.
- **`ao email-setup gmail`:** a one-time OAuth consent in your browser. It stores the refresh token in `.env`; the token is never printed.
- **`ao docker-check`:** checks that Docker is running, pulls the pinned images (after asking), and runs a hello-world job through the proxy.

## Build steps (each: tests, commit, push)
1. Provider interface; sandbox provider refactor (all M2 tests still pass); `action_executing` crash recovery.
2. AgentMail provider (send, reply, fetch raw, poll) against a recorded fake; footer; read-back verification.
3. Gmail provider (compose RFC 822, send, `threadId`, fetch raw, `rfc822msgid` recovery) against a fake; OAuth setup command.
4. Consent, opt-out and daily-cap rules; `allow_cold` needs `postal_address`.
5. Inbound poller, threading, wake routing.
6. Docker layer: per-run internal network, mitmproxy container and egress events; `ao docker-check`.
7. `browse` tool in the browser container.
8. Job containers and job tools; artefacts as email attachments.
9. `job_codex` with key injection, budget and trace.
10. Claim extractor and checker; `ao claims`; `ao audit --m3`.
11. UI: threads, jobs, claims.
12. `operon_m3.yaml` (owners get the real email tools; the friendly contact as an introduced record; warm-only), plus role-note tool paragraphs for your review.
13. Subagent review of the M3 diff; fix what matters.
14. Live steps, each asked first: AgentMail smoke (one email to your own address); Gmail smoke; Docker check; then the acceptance run with the friendly contact.

## What you need to do by hand
- **AgentMail:** create an account and API key, and add `AGENTMAIL_API_KEY` to `.env`. The free plan is fine to start; $20/month removes the footer. Optionally, email AgentMail about B2B outreach.
- **Google Workspace:** one user (about $7/month); a Google Cloud project with the Gmail API enabled; a Desktop OAuth client. Then run `! uv run ao email-setup gmail` once.
- **Docker Desktop:** running when you run jobs or `browse`.
- **The friendly contact:** their name and email, and their agreement to take part and reply. These go in the config, not in code.
- **Before the acceptance run:** Anthropic credits (agents and the claim extractor), and OpenAI (Cato and Codex).

## Verification
- **Offline tests** for every provider (recorded fakes), crash-recovery exactly-once, each consent/opt-out/cap rule, the footer, inbound threading, the browse tool's request blocking (a local test page tries POST, WebSocket, a download and a service worker), job isolation (no route out except the proxy; no env keys), Codex key injection, and claim classification. Scripted multi-agent runs still reconstruct byte for byte.
- **Live, each confirmed with you first:**
  - AgentMail and Gmail smoke tests: one email each, to your own address.
  - Docker check.
  - The acceptance run: agents email the friendly contact, the contact replies, agents follow up. Then `ao audit --m3 --thread TH1`, `ao claims`, `ao verify` and `ao reconstruct`.
  - About $3–6: a short run of the team plus Haiku extraction. I'll ask before it starts.

## Time estimate
About 6 working days of my time for steps 1–12. The providers and inbound take about 2, Docker and browse about 1.5, jobs and Codex about 1.5, claims and UI about 1. Then the review and live steps, which depend on your account setup.

> Research behind this plan: `docs/M3_PREP.md` plus two reports gathered on 24 Sep (outreach-friendly email providers; browser tooling).
