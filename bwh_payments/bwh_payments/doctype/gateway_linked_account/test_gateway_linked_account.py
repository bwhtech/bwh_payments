# Copyright (c) 2026, Build With Hussain and contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import now_datetime

from bwh_payments.api import (
	get_linked_account,
	get_split_gateways,
	submit_linked_account,
	supports_splits,
	sync_linked_account,
)
from bwh_payments.bwh_payments.doctype.gateway_linked_account.gateway_linked_account import (
	sync_linked_accounts,
)
from bwh_payments.bwh_payments.doctype.payu_gateway_settings.test_payu_gateway_settings import (
	PAYU_GATEWAY,
	configure_payu_gateway,
)
from bwh_payments.services.payu.stub import StubPayUClient
from bwh_payments.testing import without_commits
from bwh_payments.tests.test_splits import ACCOUNT_DETAILS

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
		configure_payu_gateway(enable_splits=1, parent_mid="8000001")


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

	def test_the_active_account_comes_before_a_newer_pending_one(self):
		active = make_linked_account("Active")
		pending = make_linked_account("Pending")
		make_linked_account("Suspended")

		self.assertEqual(get_linked_account(PAYU_GATEWAY, "Currency", "INR"), active.name)
		active.db_set("status", "Suspended")
		self.assertEqual(get_linked_account(PAYU_GATEWAY, "Currency", "INR"), pending.name)

	def test_an_active_account_needs_an_account_id(self):
		with self.assertRaises(frappe.ValidationError):
			make_linked_account("Active", account_id=None)

	def test_split_gateways_lists_only_split_capable_profiles(self):
		self.assertEqual(get_split_gateways(), [PAYU_GATEWAY])
		self.assertTrue(supports_splits(PAYU_GATEWAY, "inr"))
		self.assertFalse(supports_splits(PAYU_GATEWAY, "USD"))

		configure_payu_gateway(enable_splits=0)
		self.assertEqual(get_split_gateways(), [])
		self.assertFalse(supports_splits(PAYU_GATEWAY, "INR"))


SECRETS = ("ABCTE1234F", "123456789012", "HDFC0000001", "1 MG Road")


def submit(**details):
	return submit_linked_account(PAYU_GATEWAY, "Currency", "INR", {**ACCOUNT_DETAILS, **details})


class TestPayUOnboarding(PayUSplitTestCase):
	def test_entity_type_maps_to_payu_business_entity_id(self):
		account = submit(business_type="trust")

		child = StubPayUClient.created_children[0]
		self.assertEqual((child["business_entity_id"], child["aggregator_parent_mid"]), (7, "8000001"))
		self.assertEqual(
			(account.status, get_linked_account(PAYU_GATEWAY, "Currency", "INR")), ("Pending", account.name)
		)

	def test_the_child_merchant_carries_the_operating_address_and_no_empty_gst_number(self):
		submit()
		submit_linked_account(
			PAYU_GATEWAY, "Currency", "USD", {**ACCOUNT_DETAILS, "gstin": "27ABCTE1234F1Z5"}
		)

		without_gst, with_gst = StubPayUClient.created_children
		self.assertEqual(
			without_gst["operating_address"],
			{"address_line": "1 MG Road", "city": "Pune", "state": "MH", "pincode": "411001"},
		)
		self.assertNotIn("address", without_gst)
		self.assertNotIn("gst_number", without_gst)
		self.assertEqual(with_gst["gst_number"], "27ABCTE1234F1Z5")

	def test_a_failed_bank_step_resumes_without_a_second_child(self):
		StubPayUClient.fail_next_onboarding_call("bank")
		with self.assertRaises(frappe.ValidationError):
			submit()

		submit()

		self.assertEqual(len(StubPayUClient.created_children), 1)
		self.assertEqual(len(StubPayUClient.bank_updates), 1)
		self.assertEqual(StubPayUClient.bank_updates[0]["bank"]["ifsc_code"], "HDFC0000001")

	def test_pan_and_bank_details_are_never_stored(self):
		started = now_datetime()
		StubPayUClient.fail_next_onboarding_call("bank")
		with self.assertRaises(frappe.ValidationError):
			submit()
		with self.assertRaises(frappe.ValidationError) as invalid:
			submit(address="1 MG Road, Pune")
		account = submit()

		self.assertIn("address", str(invalid.exception))
		stored = [frappe.as_json(account), str(invalid.exception)]
		stored += [
			frappe.as_json(log)
			for log in frappe.get_all("Integration Request", fields=["data", "output", "error"])
		]
		stored += [log.error for log in frappe.get_all("Error Log", {"creation": (">=", started)}, ["error"])]
		for text in stored:
			for secret in SECRETS:
				self.assertNotIn(secret, text)

	def test_terms_not_accepted_makes_no_call(self):
		with self.assertRaises(frappe.ValidationError):
			submit(terms_accepted=False)

		self.assertEqual(StubPayUClient.created_children, [])
		self.assertIsNone(get_linked_account(PAYU_GATEWAY, "Currency", "INR"))

	def test_requirements_are_saved_as_text(self):
		# Frappe version-16 refuses a list in a JSON field, so no payee could be synced there.
		account = submit()
		mid = frappe.parse_json(account.gateway_reference)["mid"]
		StubPayUClient.set_sub_account(mid, False, None, [{"reason": "PAN name mismatch"}])

		account.update_from_gateway()

		self.assertIsInstance(account.requirements, str)

	def test_sync_moves_pending_to_needs_clarification_to_active(self):
		account = submit()
		mid = frappe.parse_json(account.gateway_reference)["mid"]

		StubPayUClient.set_sub_account(mid, False, None, [{"reason": "PAN name mismatch"}])
		sync_linked_accounts()
		account.reload()
		self.assertEqual(account.status, "Needs Clarification")
		self.assertEqual(frappe.parse_json(account.requirements), [{"reason": "PAN name mismatch"}])

		StubPayUClient.set_sub_account(mid, True, "pg_key_1", [])
		sync_linked_accounts()
		account.reload()
		self.assertEqual((account.status, account.account_id), ("Active", "pg_key_1"))
		# PayU's listing names no status of its own.
		self.assertIsNone(account.gateway_status)

	def test_a_hand_linked_account_keeps_its_status(self):
		pending = make_linked_account("Pending")
		active = make_linked_account("Active", ref_docname="USD")

		with patch.object(StubPayUClient, "get_sub_account") as get_sub_account:
			sync_linked_accounts()
			sync_linked_account(active.name)

		get_sub_account.assert_not_called()
		self.assertEqual(frappe.db.get_value("Gateway Linked Account", pending.name, "status"), "Pending")
		self.assertEqual(frappe.db.get_value("Gateway Linked Account", active.name, "status"), "Active")

	def test_a_hand_linked_account_is_never_onboarded_again(self):
		account = make_linked_account("Active")

		with self.assertRaises(frappe.ValidationError):
			submit()

		self.assertEqual(StubPayUClient.created_children, [])
		self.assertEqual(account.reload().status, "Active")

	def test_corrected_bank_details_are_sent_again(self):
		submit()
		submit(ifsc_code="ICIC0000001")

		self.assertEqual(len(StubPayUClient.created_children), 1)
		self.assertEqual(
			[update["bank"]["ifsc_code"] for update in StubPayUClient.bank_updates],
			["HDFC0000001", "ICIC0000001"],
		)

	def test_onboarding_holds_the_payee_lock(self):
		lock_free = []
		create_child = StubPayUClient.create_child_merchant

		def create_child_under_lock(client, payload):
			lock_free.append(
				frappe.db.sql(
					"SELECT IS_FREE_LOCK(%s)", (f"bwh_linked_account:{PAYU_GATEWAY}:Currency:INR",)
				)[0][0]
			)
			return create_child(client, payload)

		with patch.object(StubPayUClient, "create_child_merchant", create_child_under_lock):
			submit()

		self.assertEqual(lock_free, [0])

	def test_onboarding_reads_after_a_commit_under_the_payee_lock(self):
		lock = f"bwh_linked_account:{PAYU_GATEWAY}:Currency:INR"
		held = []

		def commit():
			held.append(
				(
					not frappe.db.sql("SELECT IS_FREE_LOCK(%s)", (lock,))[0][0],
					frappe.db.exists("Gateway Linked Account", {"ref_docname": "INR"}),
				)
			)

		with patch.object(frappe.db, "commit", side_effect=commit):
			submit()

		self.assertEqual(held[0], (True, None))

	def test_a_sub_account_missing_from_the_listing_keeps_its_status(self):
		account = submit()
		account.db_set("status", "Active")

		with patch.object(StubPayUClient, "get_sub_account", return_value=None):
			sync_linked_account(account.name)

		self.assertEqual(account.reload().status, "Active")

	def test_a_completed_sub_account_without_a_key_stays_pending(self):
		account = submit()
		mid = frappe.parse_json(account.gateway_reference)["mid"]
		StubPayUClient.set_sub_account(mid, True, None, [])

		sync_linked_accounts()

		self.assertEqual(account.reload().status, "Pending")
