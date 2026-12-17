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
	The takes never add up to more than `refund`, so the platform's part is never negative.
	"""
	done = refunded_before + refund
	takes = []
	for amount, taken in shares:
		target = amount if done >= paid else amount * done // paid
		takes.append(max(min(target - taken, amount - taken), 0))
	excess = max(sum(takes) - refund, 0)
	for index in reversed(range(len(takes))):
		trim = min(excess, takes[index])
		takes[index] -= trim
		excess -= trim
	return takes
