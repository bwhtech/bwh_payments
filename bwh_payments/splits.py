"""Integer refund allocation for split payments. Amounts are in minor units."""

from dataclasses import dataclass


@dataclass(frozen=True)
class SplitRefund:
	"""How much of one split a refund takes back from the payee."""

	split: str
	account_id: str
	amount_minor: int


def allocate_refund(paid: int, refunded_before: int, refund: int, shares: list[tuple[int, int]]) -> list[int]:
	"""What each split gives back, for shares of `(amount, taken)`: its share of everything refunded so far,
	less what it already gave (`taken`).

	Working from running totals means rounding never drifts: the last refund takes exactly what is left.
	"""
	done = refunded_before + refund
	takes = []
	for amount, taken in shares:
		target = amount if done >= paid else amount * done // paid
		takes.append(min(max(target - taken, 0), amount - taken))
	return takes
