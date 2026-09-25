"""M4 step 1: money in cents and the double-entry ledger derived from invoice events."""

from types import SimpleNamespace

import pytest

from ao.ledger import ledger_from_events, ledger_text
from ao.money import Money, total


def ev(type_, n, **payload):
    return SimpleNamespace(type=type_, event_id=f"E{n}", business_ts=f"2026-09-25T10:0{n}:00-07:00", payload=payload)


def created(n, aid, cents, client="C9"):
    return ev("invoice_created", n, action_id=aid, invoice_id=f"in_{aid}", client_id=client, number=f"INV-{n}",
              total_cents=cents, currency="USD", provider="stripe")


def test_money_rounds_half_up_to_the_cent_and_refuses_nonsense():
    assert Money.of("450") == Money(45000) and Money.of(0.125).cents == 13 and Money.of("19.994").cents == 1999
    assert str(Money(123456)) == "$1,234.56" and str(Money(-5)) == "-$0.05" and str(Money(100, "GBP")) == "1.00 GBP"
    assert total([Money.of(1.1), Money.of(2.2)]) == Money(330)
    with pytest.raises(ValueError):
        Money.of("nan")
    with pytest.raises(ValueError):
        Money(1, "USD") + Money(1, "GBP")


def test_invoice_then_payment_balances_and_clears_the_receivable():
    led = ledger_from_events([created(1, "A7", 45000), ev("invoice_paid", 2, action_id="A7", invoice_id="in_A7",
                                                           amount_cents=45000, currency="USD")])
    assert led.problems() == [] and led.invoices["A7"].status == "paid"
    assert led.balances() == {("revenue", "USD"): -45000, ("stripe_balance", "USD"): 45000}  # receivable is back to 0
    assert "A7 INV-1 to C9: $450.00, paid" in ledger_text(led) and "PASS" in ledger_text(led)


def test_open_and_voided_invoices():
    led = ledger_from_events([created(1, "A7", 45000), created(2, "A8", 1000, client="C3"),
                              ev("invoice_voided", 3, action_id="A8", invoice_id="in_A8")])
    assert led.balances() == {("receivable:C9", "USD"): 45000, ("revenue", "USD"): -45000}
    assert led.invoices["A8"].status == "void" and led.problems() == []


def test_what_does_not_add_up_is_reported():
    led = ledger_from_events([
        created(1, "A7", 45000),
        ev("invoice_paid", 2, action_id="A7", invoice_id="in_A7", amount_cents=40000, currency="USD"),  # short
        ev("invoice_paid", 3, action_id="A7", invoice_id="in_A7", amount_cents=45000, currency="USD"),  # twice
        ev("invoice_paid", 4, action_id="A9", invoice_id="in_A9", amount_cents=100, currency="USD"),  # unknown
        created(5, "A7", 45000),  # recorded twice
    ])
    assert led.problems() == ["A7: paid $400.00, invoice total $450.00",
                              "A7: payment recorded for an invoice that is paid",
                              "A9: invoice_paid for an invoice that was never created",
                              "A7: invoice recorded twice"]
    assert "FAIL" in ledger_text(led)
