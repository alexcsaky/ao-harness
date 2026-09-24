# M3 preparation (not a plan yet)

Research gathered on 24 Sep 2026 so that "plan M3" can start from facts. The plan itself still needs the
interview with Alex. M3 in the brief: email and browser behind the gate, ground-truth checks; accept when one
real outreach thread can be reconstructed end to end and every agent claim about it is checked.

## The one issue to settle first: can Operon send cold outreach through AgentMail?

AgentMail's terms prohibit "Spam, phishing, or unsolicited messaging" and allow suspension "for any reason
whatsoever" (https://www.agentmail.to/legal/terms-of-service, read 24 Sep 2026). Operon's charter is built on
contacting real businesses it has never spoken to. Read literally, first-contact outreach is "unsolicited".
Options for Alex:
1. Ask AgentMail directly whether low-volume, personalised B2B outreach with an opt-out is acceptable.
2. Use AgentMail only for replies and warm contacts (people who wrote first, or introductions from Alex), and
   send first contact another way.
3. Use a provider whose terms allow B2B prospecting on Alex's own domain (not yet researched).

Legal floor either way (facts, not legal advice): US CAN-SPAM has no B2B exemption (accurate headers, honest
subject, postal address, working opt-out honoured within 10 business days;
https://www.ftc.gov/business-guidance/resources/can-spam-act-compliance-guide-business). UK PECR allows emailing
corporate subscribers without consent if identity is clear and an opt-out is offered; sole traders and
partnerships need consent (ICO guidance, under review after the Data (Use and Access) Act). The harness could
enforce the mechanical parts in code: a sender identity and postal address footer, an opt-out line, a
do-not-contact list checked by the gate, and a daily send cap.

## AgentMail facts (docs.agentmail.to, read 24 Sep 2026)
- Auth: bearer key. Base `https://api.agentmail.to/v0/`. Python SDK `agentmail` 2.0.3 (Fern-generated).
- Send `POST /inboxes/{id}/messages/send` returns `message_id` and `thread_id`; reply
  `POST /inboxes/{id}/messages/{message_id}/reply`. Drafts API exists (create, update, send): a natural fit
  for staged sends.
- `Idempotency-Key` header on sends, replies and draft sends (24 h, org-scoped; 409 on body mismatch). Fits
  "execute an approved action exactly once", including after a crash.
- Verification: `GET /inboxes/{id}/messages/{message_id}` returns headers, text, `in_reply_to`, `references`;
  `GET .../raw` gives a signed URL to the RFC 822 bytes. So the harness can read back exactly what was sent
  (ground truth) and store the raw bytes as a blob.
- Inbound: webhooks (Svix-signed; needs a public URL) or WebSockets, or polling list endpoints. Polling suits a
  laptop run; spam is filtered out by default.
- Threads: list/get/search per inbox and org-wide.
- Plans: free (3 inboxes, 3,000 emails/month, 100/day, "Sent via AgentMail" footer, no custom domain);
  Developer $20/month (10 inboxes, 10k/month, custom domains, no footer). Custom domains need MX, SPF,
  DKIM, DMARC; warm-up guidance: 10-20 emails a day for the first days, bounces under 2%.
- Not verified: whether reply sets In-Reply-To/References automatically (check by reading one back);
  whether a "sent" system label exists.

Alternatives, one line each: Postmark has the strongest outbound audit trail (raw source and SMTP dump by ID)
but is transactional and strict about unsolicited mail; Resend now stores inbound mail for polling, threading is
left to us. Cold-email policies of both not checked.

## Browser facts
- Jina Reader already renders JavaScript (headless Chrome; `x-engine: browser`, `x-wait-for-selector`), so
  reading pages is covered. A local browser is only needed for interaction.
- Playwright for Python 1.63.0 (Chromium 153). Blocking writes: route every request and abort anything that
  is not GET or HEAD (form posts are requests too); `service_workers="block"`; handle WebSockets separately;
  set `accept_downloads=False` (default is True); `record_har_path` logs every request.
- Docker image `mcr.microsoft.com/playwright/python:v1.63.0-noble`; run as `pwuser` with the seccomp profile.
  Playwright's docs say the image is not recommended for untrusted sites, so treat pages as hostile: no
  credentials in the container, read-only by default, writes only as gated actions.

## Code sandbox and proxy (brief section 7; may fall in M3 or later)
- Docker SDK for Python 7.2.0 (`docker.from_env()`, Windows named pipe; needs pywin32).
- Forcing all container traffic through a logging proxy: put the job container on an `--internal` network
  (no default route) and attach only a mitmproxy container to both networks, so the proxy is the only way out.
  This is our inference from Docker's docs, not an official recipe. mitmproxy 12.2.3; its CA must be trusted
  inside the container.

## Likely shape of M3 (to confirm in the interview)
- Replace the sandbox email executor with an AgentMail executor behind the same gate: drafts for staged
  sends, idempotency keys from action IDs, read-back of the sent message as the ground-truth check, raw
  bytes stored as blobs.
- Poll the inbox for replies; inbound mail stays third-party content (fenced, sender unverified) and wakes
  the thread's owner.
- A `browse` tool (Playwright, GET-only by default) for pages Jina cannot handle; any write is a gated action.
- A claim checker for the acceptance test: every agent statement about the outreach thread ("I emailed X",
  "X replied", "X agreed") matched against harness records and the provider's records.

## Questions for Alex (for the M3 interview)
1. How do we handle AgentMail's "unsolicited messaging" ban? (see the options above)
2. Which sending domain? A new domain for Operon (needs DNS access and about 2 weeks' warm-up) or AgentMail's
   shared domain (free plan footer, lower trust)?
3. Who is the first real outreach thread with? A friendly contact of Alex's (safest for the acceptance test)
   or a real prospect the owners find?
4. Daily send cap and compliance footer (postal address, opt-out): whose details?
5. Does the browser need to interact with sites in M3, or is Jina's JavaScript rendering enough for now?
6. Is the Docker code sandbox part of M3, or kept for later?
