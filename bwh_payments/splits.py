"""Integer refund allocation for split payments. Amounts are in minor units."""

from dataclasses import dataclass


@dataclass(frozen=True)
class SplitShare:
	name: str
	account_id: str
	transfer_id: str | None
	amount: int
	# The split's share of every Processed and Pending refund before this one.
	taken: int


@dataclass(frozen=True)
class SplitRefund:
	"""How much of one split a refund takes back from the payee."""

	split: str
	account_id: str
	transfer_id: str | None
	amount_minor: int


def allocate_refund(
	paid: int, refunded_before: int, refund: int, splits: list[SplitShare]
) -> list[SplitRefund]:
	"""Each split gives back its share of everything refunded so far, less what it already gave.

	Working from running totals means rounding never drifts: the last refund takes exactly what is left.
	"""
	done = refunded_before + refund
	result = []
	for split in splits:
		target = split.amount if done >= paid else split.amount * done // paid
		take = min(max(target - split.taken, 0), split.amount - split.taken)
		if take > 0:
			result.append(SplitRefund(split.name, split.account_id, split.transfer_id, take))
	return result
