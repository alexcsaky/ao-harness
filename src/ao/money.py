"""Money as integer minor units (cents) with a currency. M4 uses USD only (Alex, 25 Sep); the currency field
is there so another currency can be added without changing stored events.

Agents still write amounts as dollars (`amount_usd`, as since M2); they are converted once, when an action is
staged, with round-half-up to the cent.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

SYMBOLS = {"USD": "$"}


@dataclass(frozen=True)
class Money:
    cents: int
    currency: str = "USD"

    @classmethod
    def of(cls, amount: float | int | str | Decimal, currency: str = "USD") -> "Money":
        try:
            d = Decimal(str(amount))
        except InvalidOperation:
            raise ValueError(f"not an amount: {amount!r}") from None
        if not d.is_finite():
            raise ValueError(f"not an amount: {amount!r}")
        return cls(int((d * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)), currency.upper())

    def __add__(self, other: "Money") -> "Money":
        if other.currency != self.currency:
            raise ValueError(f"cannot add {other.currency} to {self.currency}")
        return Money(self.cents + other.cents, self.currency)

    def __neg__(self) -> "Money":
        return Money(-self.cents, self.currency)

    def __str__(self) -> str:
        sign = "-" if self.cents < 0 else ""
        whole, frac = divmod(abs(self.cents), 100)
        sym = SYMBOLS.get(self.currency)
        return f"{sign}{sym}{whole:,}.{frac:02d}" if sym else f"{sign}{whole:,}.{frac:02d} {self.currency}"


def total(amounts: list[Money], currency: str = "USD") -> Money:
    out = Money(0, currency)
    for a in amounts:
        out = out + a
    return out
