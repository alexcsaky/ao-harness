"""An offline stand-in for the parts of Stripe's v1 REST API the harness uses (docs fetched 24 Sep 2026).

Stateful. It enforces what the real API enforces and the harness relies on:
- form-encoded POST bodies, a Bearer key, and a Stripe-Version header;
- Idempotency-Key: the same key replays the first result; the same key with different parameters is an error;
- integer amounts in cents; invoice items attach only to a draft invoice; finalizing sets number, hosted link and
  PDF link; `pending_invoice_items_behavior=exclude` keeps stray items out;
- invoice.paid events for /pay (paid_out_of_band);
- DELETE of an invoice only while it is a draft.
Tests can make one response "get lost" after the server has done the work (`lose_response_on`), which is what a
crash or network drop mid-sequence looks like to the client.
"""

from __future__ import annotations

from urllib.parse import parse_qsl

import httpx2

API_HOST = "api.stripe.test"
FILES_HOST = "files.stripe.test"
KEY = "rk_test_fake"
PDF = b"%PDF-1.4 fake invoice\n"


def unflatten(pairs: list[tuple[str, str]]) -> dict:
    out: dict = {}
    for k, v in pairs:
        if "[" in k:
            head, rest = k.split("[", 1)
            out.setdefault(head, {})[rest.rstrip("]")] = v
        else:
            out[k] = v
    return out


class FakeStripe:
    def __init__(self):
        self.customers: dict[str, dict] = {}
        self.invoices: dict[str, dict] = {}
        self.items: dict[str, dict] = {}
        self.events: list[dict] = []
        self.idem: dict[str, tuple[bytes, dict]] = {}
        self.requests: list[tuple[str, str, dict, bytes]] = []
        self.lose_response_on: str | None = None  # path suffix: do the work, then drop the connection once
        self.fail_next: tuple[str, int] | None = None  # (path suffix, status): refuse once without doing the work
        # (path suffix, status or None): fail one GET once; None drops the connection instead of answering
        self.fail_next_get: tuple[str, int | None] | None = None
        self.tamper_total = 0  # cents added to an invoice's total when it is finalized (a provider-side mismatch)
        self._n = 0
        self._t = 1790300000

    def _id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}_{self._n:04d}"

    def _tick(self) -> int:
        self._t += 5
        return self._t

    def created_invoices(self) -> list[dict]:
        return list(self.invoices.values())

    # -- HTTP ----------------------------------------------------------------------------------------

    def handle(self, req: httpx2.Request) -> httpx2.Response:
        self.requests.append((req.method, str(req.url), dict(req.headers), req.content))
        if req.url.host == FILES_HOST:
            return httpx2.Response(200, content=PDF, headers={"content-type": "application/pdf"})
        if req.headers.get("authorization") != f"Bearer {KEY}":
            return httpx2.Response(401, json={"error": {"type": "invalid_request_error", "message": "bad key"}})
        if not req.headers.get("stripe-version"):
            return httpx2.Response(400, json={"error": {"message": "missing Stripe-Version"}})
        path = req.url.path
        if req.method == "POST":
            if req.headers.get("content-type") != "application/x-www-form-urlencoded":
                return httpx2.Response(400, json={"error": {"message": "form-encoded bodies only"}})
            if self.fail_next and path.endswith(self.fail_next[0]):
                status, self.fail_next = self.fail_next[1], None
                return httpx2.Response(status, json={"error": {"message": "refused"}})
            key = req.headers.get("idempotency-key")
            if key and key in self.idem:
                body, out = self.idem[key]
                if body != req.content:
                    return httpx2.Response(400, json={"error": {"type": "idempotency_error",
                                                                "message": "Keys for idempotent requests can only be "
                                                                           "used with the same parameters"}})
                return httpx2.Response(200, json=out)
            status, out = self._post(path, unflatten(parse_qsl(req.content.decode())))
            if status == 200 and key:
                self.idem[key] = (req.content, out)
            if status == 200 and self.lose_response_on and path.endswith(self.lose_response_on):
                self.lose_response_on = None
                raise httpx2.ReadError("connection dropped after the server did the work")
            return httpx2.Response(status, json=out)
        if req.method == "DELETE":
            return self._delete(path)
        if self.fail_next_get and path.endswith(self.fail_next_get[0]):
            status, self.fail_next_get = self.fail_next_get[1], None
            if status is None:
                raise httpx2.ReadError("connection dropped during a read")
            return httpx2.Response(status, json={"error": {"message": "server error"}})
        return self._get(path, dict(req.url.params))

    def _delete(self, path: str) -> httpx2.Response:
        """DELETE /v1/invoices/{id}: drafts only (an open invoice must be voided)."""
        parts = [p for p in path.split("/") if p][1:]
        if len(parts) == 2 and parts[0] == "invoices" and parts[1] in self.invoices:
            inv = self.invoices[parts[1]]
            if inv["status"] != "draft":
                return httpx2.Response(400, json={"error": {"message": "only draft invoices can be deleted"}})
            for it in inv["_items"]:
                self.items.pop(it, None)
            del self.invoices[parts[1]]
            return httpx2.Response(200, json={"id": parts[1], "object": "invoice", "deleted": True})
        return httpx2.Response(404, json={"error": {"message": f"unknown DELETE {path}"}})

    def _post(self, path: str, d: dict) -> tuple[int, dict]:
        parts = [p for p in path.split("/") if p][1:]  # drop 'v1'
        if parts == ["customers"]:
            c = {"id": self._id("cus"), "object": "customer", "name": d.get("name"), "email": d.get("email"),
                 "metadata": d.get("metadata", {})}
            self.customers[c["id"]] = c
            return 200, c
        if parts == ["invoices"]:
            if d.get("customer") not in self.customers:
                return 400, {"error": {"message": "No such customer"}}
            if d.get("collection_method") == "send_invoice" and not d.get("days_until_due"):
                return 400, {"error": {"message": "days_until_due required for send_invoice"}}
            inv = {"id": self._id("in"), "object": "invoice", "customer": d["customer"],
                   "customer_email": self.customers[d["customer"]]["email"], "status": "draft",
                   "collection_method": d.get("collection_method", "charge_automatically"),
                   "days_until_due": int(d["days_until_due"]) if d.get("days_until_due") else None,
                   "currency": d.get("currency", "usd"), "auto_advance": d.get("auto_advance") == "true",
                   "metadata": d.get("metadata", {}), "number": None, "hosted_invoice_url": None, "invoice_pdf": None,
                   "total": 0, "amount_paid": 0, "status_transitions": {}, "_items": []}
            self.invoices[inv["id"]] = inv
            return 200, self._public(inv)
        if parts == ["invoiceitems"]:
            inv = self.invoices.get(d.get("invoice", ""))
            if inv is None or inv["status"] != "draft":
                return 400, {"error": {"message": "invoice must be a draft"}}
            if not str(d.get("amount", "")).lstrip("-").isdigit():
                return 400, {"error": {"message": "amount must be an integer number of cents"}}
            it = {"id": self._id("ii"), "object": "invoiceitem", "invoice": inv["id"], "amount": int(d["amount"]),
                  "currency": d.get("currency"), "description": d.get("description"), "metadata": d.get("metadata", {})}
            self.items[it["id"]] = it
            inv["_items"].append(it["id"])
            inv["total"] += it["amount"]
            return 200, it
        if len(parts) == 3 and parts[0] == "invoices" and parts[1] in self.invoices:
            inv = self.invoices[parts[1]]
            if parts[2] == "finalize":
                if inv["status"] != "draft":
                    return 400, {"error": {"message": "invoice is not a draft"}}
                n = sum(1 for i in self.invoices.values() if i["number"]) + 1
                inv["total"] += self.tamper_total
                inv.update(status="open", number=f"FAKE-{n:04d}",
                           hosted_invoice_url=f"https://invoice.stripe.test/i/{inv['id']}",
                           invoice_pdf=f"https://{FILES_HOST}/pdf/{inv['id']}")
                return 200, self._public(inv)
            if parts[2] == "pay":
                if inv["status"] != "open":
                    return 400, {"error": {"message": "invoice is not open"}}
                t = self._tick()
                inv.update(status="paid", amount_paid=inv["total"], status_transitions={"paid_at": t})
                self.events.insert(0, {"id": self._id("evt"), "type": "invoice.paid", "created": t,
                                       "data": {"object": self._public(inv)}})
                return 200, self._public(inv)
            if parts[2] == "void":
                if inv["status"] != "open":
                    return 400, {"error": {"message": "invoice is not open"}}
                inv["status"] = "void"
                return 200, self._public(inv)
        return 404, {"error": {"message": f"unknown POST {path}"}}

    def _get(self, path: str, q: dict) -> httpx2.Response:
        parts = [p for p in path.split("/") if p][1:]
        if parts == ["customers"]:
            data = [c for c in self.customers.values() if "email" not in q or c["email"] == q["email"]]
            return httpx2.Response(200, json={"object": "list", "data": data, "has_more": False})
        if parts == ["invoices"]:
            data = [self._public(i) for i in reversed(list(self.invoices.values()))
                    if "customer" not in q or i["customer"] == q["customer"]]
            return httpx2.Response(200, json={"object": "list", "data": data, "has_more": False})
        if len(parts) >= 2 and parts[0] == "invoices" and parts[1] in self.invoices:
            inv = self.invoices[parts[1]]
            if len(parts) == 3 and parts[2] == "lines":
                lines = [{"id": f"il_{i}", "object": "line_item", "amount": self.items[i]["amount"],
                          "description": self.items[i]["description"], "metadata": self.items[i]["metadata"]}
                         for i in inv["_items"]]
                return httpx2.Response(200, json={"object": "list", "data": lines, "has_more": False})
            return httpx2.Response(200, json=self._public(inv))
        if parts == ["events"]:
            data = [e for e in self.events if e["type"] == q.get("type", e["type"])
                    and e["created"] > int(q.get("created[gt]", 0))]
            return httpx2.Response(200, json={"object": "list", "data": data, "has_more": False})
        return httpx2.Response(404, json={"error": {"message": f"unknown GET {path}"}})

    @staticmethod
    def _public(inv: dict) -> dict:
        return {k: v for k, v in inv.items() if not k.startswith("_")}


def stripe_client(fake: FakeStripe) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(fake.handle))

