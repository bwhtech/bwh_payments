# Copyright (c) 2026, Build With Hussain and contributors
# See license.txt

import frappe
from frappe.tests import IntegrationTestCase

from bwh_payments.api import get_split_gateways, supports_splits
from bwh_payments.bwh_payments.doctype.payu_gateway_settings.test_payu_gateway_settings import (
	PAYU_GATEWAY,
	configure_payu_gateway,
)
from bwh_payments.services.payu.stub import StubPayUClient
from bwh_payments.testing import without_commits

IGNORE_TEST_RECORD_DEPENDENCIES = ["Address", "Company", "Customer", "Payment Request"]


def make_linked_account(status: str = "Active", ref_docname: str = "INR", **fields):
	return frappe.get_doc(
		{
			"doctype": "Gateway Linked Account",
			"gateway": PAYU_GATEWAY,
			"ref_doctype": "Currency",
			"ref_docname": ref_docname,
			"status": status,
			"account_id": f"child_{frappe.generate_hash(length=8)}",
			"gateway_reference": {"mid": str(frappe.utils.random_string(7))},
			**fields,
		}
	).insert(ignore_permissions=True)


class PayUSplitTestCase(IntegrationTestCase):
	"""PayU with splits on. Commits are no-ops, so each test rolls back whole and nothing escapes it."""

	def setUp(self):
		self.enterContext(without_commits())
		StubPayUClient.reset()
		configure_payu_gateway(enable_splits=1)


class TestGatewayLinkedAccount(PayUSplitTestCase):
	def test_a_gateway_without_splits_is_refused(self):
		configure_payu_gateway(enable_splits=0)

		with self.assertRaises(frappe.ValidationError):
			make_linked_account()

	def test_only_one_active_account_per_payee(self):
		make_linked_account("Active")
		make_linked_account("Pending")

		with self.assertRaises(frappe.ValidationError):
			make_linked_account("Active")

	def test_split_gateways_lists_only_split_capable_profiles(self):
		self.assertEqual(get_split_gateways(), [PAYU_GATEWAY])
		self.assertTrue(supports_splits(PAYU_GATEWAY, "inr"))
		self.assertFalse(supports_splits(PAYU_GATEWAY, "USD"))

		configure_payu_gateway(enable_splits=0)
		self.assertEqual(get_split_gateways(), [])
		self.assertFalse(supports_splits(PAYU_GATEWAY, "INR"))
