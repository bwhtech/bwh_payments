# Copyright (c) 2026, Build With Hussain and contributors
# See license.txt

import hashlib
import json

import frappe
from frappe.utils import add_to_date, get_datetime

from bwh_payments.api import create_payment
from bwh_payments.bwh_payments.doctype.gateway_linked_account.test_gateway_linked_account import (
	PayUSplitTestCase,
	make_linked_account,
)
from bwh_payments.bwh_payments.doctype.payu_gateway_settings.test_payu_gateway_settings import (
	PAYU_GATEWAY,
	PAYU_KEY,
	PAYU_SALT,
)
from bwh_payments.services.payu.stub import StubPayUClient, build_payment_event

CUSTOMER = {
	"customer_email": "asha@example.com",
	"customer_phone": "9876543210",
	"customer_forenames": "Asha",
}


def make_split_request(amount: float = 1000, payee: float = 900, hold_days: int = 2, splits=None):
	if splits is None:
		splits = [{"linked_account": make_linked_account().name, "amount": payee, "hold_days": hold_days}]
	return create_payment("Currency", "INR", amount, "INR", PAYU_GATEWAY, splits=splits, **CUSTOMER)


def pay(payment_request):
	StubPayUClient.pay(payment_request.order_ref)
	payment_request.sync_status()
	payment_request.reload()
	return payment_request


class TestSplitRequest(PayUSplitTestCase):
	def test_splits_are_validated(self):
		account = make_linked_account(ref_docname="USD").name
		pending = make_linked_account("Pending", ref_docname="EUR").name
		cases = {
			"wrong currency": {"currency": "USD", "splits": [{"linked_account": account, "amount": 9}]},
			"duplicate account": {
				"splits": [{"linked_account": account, "amount": 9}, {"linked_account": account, "amount": 9}]
			},
			"zero amount": {"splits": [{"linked_account": account, "amount": 0}]},
			"pending account": {"splits": [{"linked_account": pending, "amount": 9}]},
			"total over amount": {"splits": [{"linked_account": account, "amount": 1001}]},
		}
		for case, args in cases.items():
			with self.subTest(case), self.assertRaises(frappe.ValidationError):
				create_payment(
					"Currency",
					"INR",
					1000,
					args.get("currency", "INR"),
					PAYU_GATEWAY,
					splits=args["splits"],
					**CUSTOMER,
				)

	def test_a_request_without_splits_has_no_split_rows_and_the_same_form(self):
		payment_request = create_payment("Currency", "INR", 1000, "INR", PAYU_GATEWAY, **CUSTOMER)

		fields = frappe.get_single("PayU Gateway Settings").build_checkout_form(payment_request)[1]

		self.assertEqual(len(payment_request.splits), 0)
		self.assertNotIn("api_version", fields)
		self.assertNotIn("splitRequest", fields)

	def test_a_split_gets_a_transfer_id_from_the_txnid(self):
		payment_request = make_split_request()

		split = payment_request.splits[0]
		self.assertEqual(
			(split.transfer_id, split.status, split.hold_until),
			(f"{payment_request.order_ref}-1", "Pending", None),
		)

	def test_hold_until_counts_from_the_payment(self):
		payment_request = make_split_request(hold_days=2)
		paid_at = "2026-12-01 10:00:00"

		with self.freeze_time(paid_at):
			pay(payment_request)

		self.assertEqual(payment_request.splits[0].hold_until, add_to_date(get_datetime(paid_at), days=2))
		payment_request.save(ignore_permissions=True)
		payment_request.reload()
		self.assertEqual(payment_request.splits[0].hold_until, add_to_date(get_datetime(paid_at), days=2))


class TestPayUSplitCheckout(PayUSplitTestCase):
	def get_settings(self):
		return frappe.get_single("PayU Gateway Settings")

	def test_the_split_form_is_signed_with_split_request_after_the_salt(self):
		payment_request = make_split_request(1000, 900)
		split = payment_request.splits[0]

		fields = self.get_settings().build_checkout_form(payment_request)[1]

		split_request = (
			f'{{"type":"absolute","splitInfo":{{"{split.account_id}":{{"aggregatorSubTxnId":'
			f'"{payment_request.order_ref}-1","aggregatorSubAmt":"900.00","aggregatorCharges":"100.00"}}}}}}'
		)
		self.assertEqual((fields["api_version"], fields["splitRequest"]), ("7", split_request))
		expected = (
			f"{PAYU_KEY}|{payment_request.order_ref}|1000.00|{payment_request.name}|Asha|asha@example.com"
			f"|||||||||||{PAYU_SALT}|{split_request}"
		)
		self.assertEqual(fields["hash"], hashlib.sha512(expected.encode()).hexdigest())

	def test_a_signed_event_with_split_info_is_accepted(self):
		split_info = json.dumps({"child_key": {"aggregatorSubAmt": "900.00"}})
		StubPayUClient.pay("txn_split", {"splitInfo": {"child_key": {"aggregatorSubAmt": "900.00"}}})

		event = self.get_settings().handle_webhook(
			build_payment_event("txn_split", PAYU_KEY, PAYU_SALT, split_info=split_info),
			{"Content-Type": "application/x-www-form-urlencoded"},
		)

		self.assertEqual(event.status, "Paid")
