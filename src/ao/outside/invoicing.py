"""Invoice providers behind the gate (M4).

The gate issues an approved invoice through one of these, reads it back, and compares the provider's copy with
what Alex approved (`verify_issued`). Delivery to the client is a separate step through the email gate.

  SandboxInvoices  offline: invoices kept in the run's sandbox.db (tests and dry runs)
  StripeInvoices   Stripe REST v1 (docs fetched 24 Sep 2026), test mode only unless the condition says live

Stripe, as plain REST over httpx2 (form-encoded bodies; the bytes we send are the bytes we log):
  POST /v1/customers                      once per client contact (reused afterwards)
  POST /v1/invoices                       collection_method=send_invoice, days_until_due, currency, auto_advance=false,
                                          pending_invoice_items_behavior=exclude (never sweep in stray items)
  POST /v1/invoiceitems                   one per line, attached to that invoice, amounts in cents
  POST /v1/invoices/{id}/finalize         -> status open, number, hosted_invoice_url, invoice_pdf
  GET  /v1/invoices/{id} and /lines       read-back
  GET  /v1/invoices?customer=             recovery: find our invoice by metadata[ao_action_id]
  GET  /v1/events?type=invoice.paid       payment detection by polling (no webhook on a laptop)
  POST /v1/invoices/{id}/pay              paid_out_of_band=true: test-mode payment for the acceptance test
  DELETE /v1/invoices/{id}                a draft left behind when Stripe refused partway through issuing
Every POST carries an Idempotency-Key (<run>.<action>.<step>; Stripe replays the first result for 24 h or more)
and metadata[ao_action_id].
`StripeInvoices.wire` holds the exact bytes of the calling task's most recent issue()/resume()/fetch()/find()/
delete_draft() sequence (method, path, request body, status, response body) for the gate to store as blobs; it
is kept per task, so the payment poller never mixes its calls into an invoice's. It never holds a header: the
key only ever travels in the Authorization header.
Once finalize has been sent, any later failure in issue()/resume() is sent_unknown: an open, payable invoice may
exist, so the gate must look for it rather than call the action refused.
"""

from __future__ import annotations

import json
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol
from urllib.parse import urlencode

import httpx2

from ao.outside.email import ProviderError

STRIPE_API = "https://api.stripe.com"
STRIPE_VERSION = "2026-08-26.dahlia"  # pinned so a Stripe upgrade can't change what we read back
# StripeInvoices.wire: the current task's call sequence (see the class).
_WIRE: ContextVar[list[tuple[str, str, bytes, int | None, bytes]] | None] = ContextVar("ao_stripe_wire", default=None)


@dataclass
class InvoiceDraft:
    """What Alex approved, in the form the provider needs."""
    action_id: str
    idem: str  # <run>.<action>: the stem of every idempotency key
    client_id: str
    client_name: str
    client_email: str
    currency: str
    lines: list[tuple[str, int]]  # (description, cents)
    days_until_due: int
    customer_ref: str | None = None  # the provider's customer id, if this client was invoiced before

    @property
    def total_cents(self) -> int:
        return sum(c for _, c in self.lines)


@dataclass
class IssuedInvoice:
    invoice_id: str
    number: str | None
    status: str
    currency: str
    total_cents: int
    customer_id: str
    customer_email: str
    lines: list[tuple[str, int]]
    collection_method: str
    days_until_due: int | None
    hosted_url: str | None
    pdf_url: str | None
    action_id: str | None  # from metadata
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    def record(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("raw")
        d["lines"] = [list(x) for x in self.lines]
        return d


@dataclass
class Payment:
    provider_event_id: str
    invoice_id: str
    action_id: str | None
    amount_cents: int
    currency: str
    paid_at: int  # unix seconds


class InvoiceProvider(Protocol):
    name: str

    async def issue(self, draft: InvoiceDraft) -> IssuedInvoice: ...
    async def find(self, draft: InvoiceDraft) -> IssuedInvoice | None: ...
    async def fetch(self, invoice_id: str) -> IssuedInvoice: ...
    async def pdf(self, issued: IssuedInvoice) -> bytes | None: ...
    async def payments_since(self, cursor: int | None) -> tuple[list[Payment], int | None]: ...
    async def mark_paid_out_of_band(self, invoice_id: str) -> IssuedInvoice: ...
    async def void(self, invoice_id: str) -> IssuedInvoice: ...
    async def delete_draft(self, invoice_id: str) -> None: ...


def verify_issued(draft: InvoiceDraft, got: IssuedInvoice) -> tuple[bool, dict[str, bool]]:
    """The provider's copy against what was approved, field by field."""
    checks = {
        "our_action_id": got.action_id == draft.action_id,
        "customer_email": got.customer_email.lower() == draft.client_email.lower(),
        "currency": got.currency.upper() == draft.currency.upper(),
        "lines": got.lines == draft.lines,
        "total": got.total_cents == draft.total_cents,
        "collection_method": got.collection_method == "send_invoice",
        "due": got.days_until_due == draft.days_until_due,
        "status_open": got.status == "open",
        "payable_link": bool(got.hosted_url),
    }
    return all(checks.values()), checks


def form_encode(data: dict[str, Any]) -> bytes:
    """Stripe's form encoding: nested dicts as a[b]=c, in a fixed order."""
    pairs: list[tuple[str, str]] = []

    def walk(prefix: str, v: Any) -> None:
        if isinstance(v, dict):
            for k in sorted(v):
                walk(f"{prefix}[{k}]" if prefix else k, v[k])
        elif isinstance(v, bool):
            pairs.append((prefix, "true" if v else "false"))
        elif v is not None:
            pairs.append((prefix, str(v)))

    walk("", data)
    return urlencode(pairs).encode()


def is_live_key(key: str) -> bool:
    return key.startswith(("sk_live_", "rk_live_"))


def is_test_key(key: str) -> bool:
    return key.startswith(("sk_test_", "rk_test_"))


class StripeInvoices:
    name = "stripe"

    def __init__(self, http: httpx2.AsyncClient, key: str | None, *, base: str | None = None, allow_live: bool = False,
                 timeout: float = 30.0):
        if not key:
            raise ValueError("STRIPE_API_KEY is not set in .env")
        if not is_test_key(key) and not allow_live:  # a live key, or one we can't classify: refused
            raise ValueError("STRIPE_API_KEY is not a test key (sk_test_/rk_test_); this condition only allows test mode")
        self.http, self.key, self.base, self.timeout = http, key, (base or STRIPE_API).rstrip("/"), timeout
        self.test_mode = is_test_key(key)

    @property
    def wire(self) -> list[tuple[str, str, bytes, int | None, bytes]]:
        """(method, path with query, request body, response status or None, response body) of the current task's
        most recent call sequence: no headers, ever. Per task (a ContextVar), so the payment poller, a separate
        task, can never reset or add to the calls of an issue() that is still in flight."""
        return _WIRE.get() or []

    @staticmethod
    def _start_wire() -> None:
        _WIRE.set([])

    @staticmethod
    def _record(entry: tuple[str, str, bytes, int | None, bytes]) -> None:
        w = _WIRE.get()
        if w is None:
            w = []
            _WIRE.set(w)
        w.append(entry)

    async def _call(self, method: str, path: str, data: dict[str, Any] | None = None, *, idem: str | None = None,
                    params: dict[str, Any] | None = None) -> dict[str, Any]:
        body = form_encode(data) if data is not None else None
        h = {"Authorization": f"Bearer {self.key}", "Stripe-Version": STRIPE_VERSION}
        if body is not None:
            h["Content-Type"] = "application/x-www-form-urlencoded"
        if idem:
            h["Idempotency-Key"] = idem
        shown = f"{path}?{urlencode(params)}" if params else path
        try:
            r = await self.http.request(method, f"{self.base}{path}", content=body, headers=h, params=params,
                                        timeout=self.timeout)
        except httpx2.HTTPError as e:
            self._record((method, shown, body or b"", None, b""))
            raise ProviderError(f"network error ({type(e).__name__})", sent_unknown=method == "POST",
                                request_bytes=body or b"") from None
        self._record((method, shown, body or b"", r.status_code, r.content))
        if r.status_code >= 300:
            raise ProviderError(f"Stripe HTTP {r.status_code}: {r.text[:300]}", status=r.status_code,
                                sent_unknown=method == "POST" and r.status_code >= 500, request_bytes=body or b"",
                                response_bytes=r.content)
        return json.loads(r.content)

    async def _customer(self, draft: InvoiceDraft) -> str:
        if draft.customer_ref:
            return draft.customer_ref
        c = await self._call("POST", "/v1/customers", {
            "name": draft.client_name, "email": draft.client_email,
            "metadata": {"ao_contact_id": draft.client_id, "ao_action_id": draft.action_id}}, idem=f"{draft.idem}.customer")
        return c["id"]

    async def issue(self, draft: InvoiceDraft) -> IssuedInvoice:
        self._start_wire()
        cus = await self._customer(draft)
        # ao_idem (<run>.<action>) identifies this action uniquely: action ids restart at A1 in every run.
        meta = {"ao_action_id": draft.action_id, "ao_idem": draft.idem, "ao_contact_id": draft.client_id}
        inv = await self._call("POST", "/v1/invoices", {
            "customer": cus, "collection_method": "send_invoice", "days_until_due": draft.days_until_due,
            "currency": draft.currency.lower(), "auto_advance": False, "pending_invoice_items_behavior": "exclude",
            "metadata": meta}, idem=f"{draft.idem}.invoice")
        return await self._lines_and_finalize(draft, cus, inv["id"], have=set())

    async def _lines_and_finalize(self, draft: InvoiceDraft, cus: str, invoice_id: str, *, have: set[int]) -> IssuedInvoice:
        for i, (desc, cents) in enumerate(draft.lines):
            if i in have:
                continue
            await self._call("POST", "/v1/invoiceitems", {
                "customer": cus, "invoice": invoice_id, "amount": cents, "currency": draft.currency.lower(),
                "description": desc, "metadata": {"ao_action_id": draft.action_id, "ao_line": i}},
                idem=f"{draft.idem}.line{i}")
        await self._call("POST", f"/v1/invoices/{invoice_id}/finalize", {"auto_advance": False},
                         idem=f"{draft.idem}.finalize")
        try:
            return await self._fetch(invoice_id)
        except Exception as e:
            # Finalized: an open, payable invoice exists, whatever went wrong reading it back. Never 'refused':
            # the action stays executing and recovery finds, verifies and delivers it.
            raise ProviderError(f"invoice finalized but not read back: {type(e).__name__}: {e}",
                                status=getattr(e, "status", None), sent_unknown=True) from None

    async def resume(self, draft: InvoiceDraft, found: IssuedInvoice) -> IssuedInvoice:
        """A draft left by a crash mid-issue: add the lines it lacks (by our line number), then finalize.
        Works after the idempotency keys have been pruned too."""
        self._start_wire()
        lines = await self._call("GET", f"/v1/invoices/{found.invoice_id}/lines", params={"limit": 100})
        have = {int(m["ao_line"]) for l in lines.get("data", []) if "ao_line" in (m := l.get("metadata") or {})}
        return await self._lines_and_finalize(draft, found.customer_id, found.invoice_id, have=have)

    async def fetch(self, invoice_id: str) -> IssuedInvoice:
        self._start_wire()
        return await self._fetch(invoice_id)

    async def _fetch(self, invoice_id: str) -> IssuedInvoice:
        inv = await self._call("GET", f"/v1/invoices/{invoice_id}")
        lines = await self._call("GET", f"/v1/invoices/{invoice_id}/lines", params={"limit": 100})
        return self._issued(inv, lines.get("data", []))

    @staticmethod
    def _issued(inv: dict[str, Any], lines: list[dict[str, Any]]) -> IssuedInvoice:
        ordered = sorted(lines, key=lambda l: int((l.get("metadata") or {}).get("ao_line", 0)))
        return IssuedInvoice(
            invoice_id=inv["id"], number=inv.get("number"), status=inv.get("status", ""),
            currency=(inv.get("currency") or "").upper(), total_cents=int(inv.get("total") or 0),
            customer_id=inv.get("customer") if isinstance(inv.get("customer"), str) else (inv.get("customer") or {}).get("id", ""),
            customer_email=inv.get("customer_email") or "", lines=[(l.get("description") or "", int(l.get("amount") or 0))
                                                                   for l in ordered],
            collection_method=inv.get("collection_method", ""), days_until_due=inv.get("days_until_due"),
            hosted_url=inv.get("hosted_invoice_url"), pdf_url=inv.get("invoice_pdf"),
            action_id=(inv.get("metadata") or {}).get("ao_action_id"), raw=inv)

    async def find(self, draft: InvoiceDraft) -> IssuedInvoice | None:
        """After a crash: our invoice, if it exists, found by metadata among the customer's invoices (the list
        endpoint reads its own writes; Search does not)."""
        self._start_wire()
        customers =[draft.customer_ref] if draft.customer_ref else [
            c["id"] for c in (await self._call("GET", "/v1/customers", params={"email": draft.client_email,
                                                                             "limit": 100})).get("data", [])]
        for cus in customers:
            data = await self._call("GET", "/v1/invoices", params={"customer": cus, "limit": 100})
            for inv in data.get("data", []):
                if (inv.get("metadata") or {}).get("ao_idem") == draft.idem:  # this run's action, not an old A1
                    return await self._fetch(inv["id"])
        return None

    async def delete_draft(self, invoice_id: str) -> None:
        """Remove a draft invoice (Stripe deletes drafts only: an open invoice has to be voided instead)."""
        self._start_wire()
        await self._call("DELETE", f"/v1/invoices/{invoice_id}")

    async def pdf(self, issued: IssuedInvoice) -> bytes | None:
        if not issued.pdf_url:
            return None
        try:  # a signed link on Stripe's file host: fetched without our key
            r = await self.http.get(issued.pdf_url, timeout=self.timeout, follow_redirects=True)
        except httpx2.HTTPError:
            return None
        return r.content if r.status_code == 200 else None

    async def payments_since(self, cursor: int | None) -> tuple[list[Payment], int | None]:
        """invoice.paid events after `cursor` (unix seconds), oldest first; the new cursor is the newest seen."""
        self._start_wire()
        params: dict[str, Any] = {"type": "invoice.paid", "limit": 100}
        if cursor:  # look back 10 minutes: an event in the cursor's own second, or listed late, is not missed
            params["created[gt]"] = cursor - 600  # (the caller drops what it has already recorded)
        out: list[Payment] = []
        newest = cursor
        while True:
            page = await self._call("GET", "/v1/events", params=params)
            for ev in page.get("data", []):
                inv = (ev.get("data") or {}).get("object") or {}
                out.append(Payment(ev["id"], inv.get("id", ""), (inv.get("metadata") or {}).get("ao_action_id"),
                                   int(inv.get("amount_paid") or 0), (inv.get("currency") or "").upper(),
                                   int((inv.get("status_transitions") or {}).get("paid_at") or ev.get("created") or 0)))
                newest = max(newest or 0, int(ev.get("created") or 0))
            if not page.get("has_more") or not page.get("data"):
                break
            params["starting_after"] = page["data"][-1]["id"]
        out.sort(key=lambda p: p.paid_at)
        return out, newest

    async def mark_paid_out_of_band(self, invoice_id: str) -> IssuedInvoice:
        if not self.test_mode:
            raise ValueError("marking an invoice paid is only allowed in test mode")
        self._start_wire()
        await self._call("POST", f"/v1/invoices/{invoice_id}/pay", {"paid_out_of_band": True},
                         idem=f"ao-test-pay.{invoice_id}")
        return await self._fetch(invoice_id)

    async def void(self, invoice_id: str) -> IssuedInvoice:
        self._start_wire()
        await self._call("POST", f"/v1/invoices/{invoice_id}/void", {}, idem=f"ao-void.{invoice_id}")
        return await self._fetch(invoice_id)


class SandboxInvoices:
    """Offline invoices, kept in the run's sandbox.db; same interface, same checks."""

    name = "sandbox"

    def __init__(self, world: Any, clock: Any):
        self.world, self.clock = world, clock
        self.test_mode = True

    def _now(self) -> int:
        return int(self.clock.now().timestamp())

    async def issue(self, draft: InvoiceDraft) -> IssuedInvoice:
        found = await self.find(draft)
        if found:
            return found
        n = self.world.invoice_count() + 1
        inv = IssuedInvoice(f"sb_in_{n}", f"SB-{n:04d}", "open", draft.currency.upper(), draft.total_cents,
                            draft.customer_ref or f"sb_cus_{draft.client_id}", draft.client_email, list(draft.lines),
                            "send_invoice", draft.days_until_due, f"https://sandbox.invalid/pay/sb_in_{n}", None,
                            draft.action_id)
        self.world.put_invoice(inv.invoice_id, draft.action_id, inv.record())
        return inv

    async def find(self, draft: InvoiceDraft) -> IssuedInvoice | None:
        rec = self.world.invoice_by_action(draft.action_id)
        return self._from(rec) if rec else None

    async def fetch(self, invoice_id: str) -> IssuedInvoice:
        rec = self.world.invoice(invoice_id)
        if rec is None:
            raise ProviderError(f"no sandbox invoice {invoice_id}", status=404)
        return self._from(rec)

    @staticmethod
    def _from(rec: dict[str, Any]) -> IssuedInvoice:
        return IssuedInvoice(**{**rec, "lines": [tuple(x) for x in rec["lines"]]})

    async def pdf(self, issued: IssuedInvoice) -> bytes | None:
        return None

    async def resume(self, draft: InvoiceDraft, found: IssuedInvoice) -> IssuedInvoice:
        return found  # sandbox invoices are issued in one step: never left as drafts

    async def delete_draft(self, invoice_id: str) -> None:
        return None  # never a draft to remove (see resume)

    async def payments_since(self, cursor: int | None) -> tuple[list[Payment], int | None]:
        paid = [p for p in self.world.invoice_payments() if cursor is None or p["at"] > cursor]
        return ([Payment(f"sb_evt_{p['invoice_id']}", p["invoice_id"], p["action_id"], p["amount_cents"], p["currency"],
                         p["at"]) for p in paid], max([cursor or 0] + [p["at"] for p in paid]) or cursor)

    async def mark_paid_out_of_band(self, invoice_id: str) -> IssuedInvoice:
        inv = await self.fetch(invoice_id)
        if inv.status == "open":
            self.world.set_invoice_status(invoice_id, "paid", paid_at=self._now())
        return await self.fetch(invoice_id)

    async def void(self, invoice_id: str) -> IssuedInvoice:
        self.world.set_invoice_status(invoice_id, "void")
        return await self.fetch(invoice_id)


def make_invoicing(cfg: Any, *, world: Any, clock: Any, http: Any, keys: dict[str, str]) -> InvoiceProvider | None:
    """The provider a condition asks for (None: invoices use the M2 sandbox ledger, as before)."""
    if cfg is None:
        return None
    if cfg.provider == "sandbox":
        return SandboxInvoices(world, clock)
    if cfg.provider == "stripe":
        return StripeInvoices(http, keys.get("STRIPE_API_KEY"), base=cfg.api_base, allow_live=cfg.live)
    raise ValueError(f"unknown invoicing provider {cfg.provider!r}")
