# Copyright (c) 2026, Build With Hussain and contributors
# See license.txt

import frappe
from frappe.tests import IntegrationTestCase, UnitTestCase

from bwh_payments.bwh_payments.utils import named_lock
from bwh_payments.splits import SplitShare, allocate_refund


def is_free(name: str) -> bool:
	return frappe.db.sql("SELECT IS_FREE_LOCK(%s)", (name,))[0][0] == 1


class TestNamedLock(IntegrationTestCase):
	def test_the_lock_is_held_inside_and_free_after(self):
		with named_lock("t"):
			self.assertFalse(is_free("t"))
		self.assertTrue(is_free("t"))

		with self.assertRaises(ValueError), named_lock("t"):
			raise ValueError
		self.assertTrue(is_free("t"))


def share(amount: int, taken: int = 0) -> SplitShare:
	return SplitShare(name="split-1", account_id="child_key", transfer_id="txn-1", amount=amount, taken=taken)


def take(paid: int, refunded_before: int, refund: int, split: SplitShare) -> int:
	return sum(row.amount_minor for row in allocate_refund(paid, refunded_before, refund, [split]))


class TestAllocateRefund(UnitTestCase):
	def test_a_full_refund_takes_the_whole_split(self):
		(row,) = allocate_refund(100000, 0, 100000, [share(90000)])

		self.assertEqual(
			(row.split, row.account_id, row.transfer_id, row.amount_minor),
			("split-1", "child_key", "txn-1", 90000),
		)

	def test_two_partial_refunds_add_up_exactly(self):
		first = take(100000, 0, 33333, share(90000))
		second = take(100000, 33333, 66667, share(90000, taken=first))

		self.assertEqual((first, second), (29999, 60001))

	def test_a_retry_after_a_failed_refund_takes_nothing_twice(self):
		self.assertEqual(take(100000, 33333, 33333, share(90000, taken=29999)), 30000)

	def test_a_pending_refund_counts_on_both_sides(self):
		self.assertEqual(take(100000, 50000, 50000, share(90000, taken=45000)), 45000)

	def test_zero_and_three_decimal_currencies(self):
		self.assertEqual(take(1000, 0, 333, share(900)), 299)
		self.assertEqual(take(10000, 0, 3333, share(9000)), 2999)

	def test_the_take_is_clamped_to_what_is_left(self):
		self.assertEqual(allocate_refund(100000, 0, 100000, [share(90000, taken=90000)]), [])
