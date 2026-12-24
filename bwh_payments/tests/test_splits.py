# Copyright (c) 2026, Build With Hussain and contributors
# See license.txt

from unittest.mock import patch

import frappe
import pydantic
from frappe.tests import IntegrationTestCase, UnitTestCase

from bwh_payments.base_class import LinkedAccountDetails, PaymentGatewayBase
from bwh_payments.bwh_payments.utils import fresh_named_lock, named_lock
from bwh_payments.splits import allocate_refund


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

	def test_a_fresh_lock_commits_once_held_and_again_on_success(self):
		events = []
		with patch.object(frappe.db, "commit", side_effect=lambda: events.append(is_free("t"))):
			with fresh_named_lock("t"):
				events.append("inside")
			with self.assertRaises(ValueError), fresh_named_lock("t"):
				raise ValueError

		self.assertEqual(events, [False, "inside", False, False])
		self.assertTrue(is_free("t"))


def take(paid: int, refunded_before: int, refund: int, amount: int, taken: int = 0) -> int:
	return allocate_refund(paid, refunded_before, refund, [(amount, taken)])[0]


class TestAllocateRefund(UnitTestCase):
	def test_a_full_refund_takes_the_whole_split(self):
		self.assertEqual(allocate_refund(100000, 0, 100000, [(90000, 0), (5000, 0)]), [90000, 5000])

	def test_two_partial_refunds_add_up_exactly(self):
		first = take(100000, 0, 33333, 90000)
		second = take(100000, 33333, 66667, 90000, taken=first)

		self.assertEqual((first, second), (29999, 60001))

	def test_a_retry_after_a_failed_refund_takes_nothing_twice(self):
		self.assertEqual(take(100000, 33333, 33333, 90000, taken=29999), 30000)

	def test_a_pending_refund_counts_on_both_sides(self):
		self.assertEqual(take(100000, 50000, 50000, 90000, taken=45000), 45000)

	def test_zero_and_three_decimal_currencies(self):
		self.assertEqual(take(1000, 0, 333, 900), 299)
		self.assertEqual(take(10000, 0, 3333, 9000), 2999)

	def test_the_take_is_clamped_to_what_is_left(self):
		self.assertEqual(take(100000, 0, 100000, 90000, taken=90000), 0)

	def test_a_split_that_failed_after_a_refund_takes_nothing(self):
		self.assertEqual(take(100000, 10000, 10000, 0, taken=9000), 0)

	def test_the_takes_never_add_up_to_more_than_the_refund(self):
		self.assertEqual(allocate_refund(100, 0, 2, [(45, 0), (45, 0)]), [0, 0])
		self.assertEqual(allocate_refund(100, 2, 1, [(45, 0), (45, 0)]), [1, 0])


class GatewayWithoutSplits(PaymentGatewayBase):
	def create_session(self, amount, currency, reference=None, customer=None, return_url=None):
		pass

	def get_payment_status(self, session_id):
		pass

	def refund_payment(self, session_id, amount, currency=None):
		pass

	def handle_webhook(self, payload, headers):
		pass


ACCOUNT_DETAILS = {
	"business_type": "trust",
	"business_category": "media_and_entertainment",
	"business_subcategory": "ticketing",
	"legal_name": "Asha Events Trust",
	"contact_name": "Asha",
	"email": "asha@example.com",
	"phone": "9876543210",
	"pan": "ABCTE1234F",
	"address": {"line1": "1 MG Road", "city": "Pune", "state": "MH", "postal_code": "411001"},
	"bank_account_number": "123456789012",
	"ifsc_code": "HDFC0000001",
	"beneficiary_name": "Asha Events Trust",
	"terms_accepted": True,
}


class TestSplitContract(UnitTestCase):
	def test_a_gateway_without_splits_keeps_every_default(self):
		gateway = GatewayWithoutSplits()

		self.assertEqual(gateway.split_currencies(), ())
		self.assertEqual(gateway.get_split_transfers(None), [])
		self.assertIsNone(gateway.get_linked_account_state(None))
		with self.assertRaises(NotImplementedError):
			gateway.release_split(None, None)
		with self.assertRaises(NotImplementedError):
			gateway.submit_linked_account(None, LinkedAccountDetails(**ACCOUNT_DETAILS))

	def test_terms_must_be_accepted(self):
		with self.assertRaises(pydantic.ValidationError):
			LinkedAccountDetails(**{**ACCOUNT_DETAILS, "terms_accepted": False})
