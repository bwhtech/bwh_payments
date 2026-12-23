# Copyright (c) 2026, Build With Hussain and contributors
# See license.txt

from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, now_datetime

from bwh_payments import testing
from bwh_payments.api import (
	SplitAlreadySettledError,
	create_payment,
	submit_linked_account,
	supports_splits,
	sync_linked_account,
)
from bwh_payments.bwh_payments.doctype.gateway_linked_account.gateway_linked_account import (
	sync_linked_accounts,
)
from bwh_payments.bwh_payments.doctype.gateway_payment_request.gateway_payment_request import sync_splits
from bwh_payments.services import GatewayRefusedError, GatewayUnavailableError
from bwh_payments.services.razorpay.live import LiveRazorpayClient
from bwh_payments.services.razorpay.stub import StubRazorpayClient
from bwh_payments.tests.test_splits import ACCOUNT_DETAILS


class RouteTestCase(IntegrationTestCase):
	"""Razorpay with Route on. Commits are no-ops, so each class rolls back whole."""

	commits = False

	def setUp(self):
		if not self.commits:
			self.enterContext(testing.without_commits())
		testing.reset()
		self.gateway = testing.configure_route_test_gateway()
		self.sendmail = self.enterContext(patch("frappe.sendmail"))

	def make_account(self, payee: str = "INR", **fields) -> str:
		return testing.create_test_linked_account("Currency", payee, self.gateway, **fields)

	def make_request(self, amount: float = 1000, shares=(900,), hold_days: int = 2, **fields):
		splits = [
			{"linked_account": self.make_account(payee), "amount": share, "hold_days": hold_days}
			for payee, share in zip(("INR", "USD"), shares, strict=False)
		]
		return create_payment("Currency", "INR", amount, "INR", self.gateway, splits=splits, **fields)

	def make_paid_request(self, **fields):
		payment_request = self.make_request(**fields)
		testing.pay(payment_request.name)
		return payment_request.reload()

	def update_splits(self, payment_request, days: int = 0):
		with self.freeze_time(add_to_date(now_datetime(), days=days)):
			frappe.get_doc("Gateway Payment Request", payment_request.name).update_splits()
		return payment_request.reload().splits[0]


class TestRouteCheckout(RouteTestCase):
	def get_expected_transfer(self, payment_request) -> dict:
		return {
			"account": payment_request.splits[0].account_id,
			"amount": 90000,
			"currency": "INR",
			"on_hold": True,
			"notes": {"reference_id": payment_request.name},
		}

	def test_a_payment_link_carries_a_held_transfer_for_the_payee(self):
		payment_request = self.make_request()

		link = StubRazorpayClient.created_links[-1]
		self.assertEqual(
			link["options"], {"order": {"transfers": [self.get_expected_transfer(payment_request)]}}
		)
		self.assertTrue(payment_request.splits[0].account_id)

	def test_an_embedded_checkout_carries_the_transfer_on_its_order(self):
		payment_request = self.make_request(checkout="embedded")

		self.assertEqual(payment_request.checkout, "Embedded")
		self.assertEqual(
			StubRazorpayClient.created_orders[-1]["transfers"], [self.get_expected_transfer(payment_request)]
		)

	def test_a_payment_without_splits_is_sent_as_before(self):
		for checkout, created in (("redirect", "created_links"), ("embedded", "created_orders")):
			with self.subTest(checkout):
				create_payment("Currency", "INR", 1000, "INR", self.gateway, checkout=checkout)

				payload = getattr(StubRazorpayClient, created)[-1]
				self.assertNotIn("options", payload)
				self.assertNotIn("transfers", payload)

	def test_splits_need_the_switch_and_inr(self):
		self.assertTrue(supports_splits(self.gateway, "INR"))
		self.assertFalse(supports_splits(self.gateway, "USD"))

		testing.configure_test_gateway()
		self.assertFalse(supports_splits(self.gateway, "INR"))

	def test_a_split_under_one_rupee_is_refused_before_the_checkout(self):
		self.assertTrue(supports_splits(self.gateway, "INR", 1))
		self.assertFalse(supports_splits(self.gateway, "INR", 0.99))

		with self.assertRaisesRegex(frappe.ValidationError, "no split under 1"):
			self.make_request(amount=1, shares=(0.9,))
		self.assertEqual(StubRazorpayClient.created_links, [])


class TestRouteLifecycle(RouteTestCase):
	def test_a_paid_split_is_held_under_razorpays_transfer_id(self):
		for checkout in ("redirect", "embedded"):
			with self.subTest(checkout):
				StubRazorpayClient.reset()
				frappe.db.delete("Gateway Linked Account", {"gateway": self.gateway})

				split = self.make_paid_request(checkout=checkout).splits[0]

				((transfer,),) = [rows for rows in StubRazorpayClient.transfers.values() if rows]
				self.assertEqual(
					(split.status, split.gateway_status, split.transfer_id),
					("Held", "processed", transfer.id),
				)
				self.assertEqual(StubRazorpayClient.released_transfers, [])

	def test_a_due_split_is_released_once(self):
		payment_request = self.make_paid_request()

		split = self.update_splits(payment_request, days=3)
		self.update_splits(payment_request, days=4)

		self.assertEqual((split.status, split.gateway_status), ("Settled", "released"))
		self.assertEqual(StubRazorpayClient.released_transfers, [split.transfer_id])
		self.sendmail.assert_not_called()

	def test_an_unanswered_release_is_sent_again(self):
		payment_request = self.make_paid_request()
		StubRazorpayClient.drop_next("release_transfer")

		self.assertEqual(self.update_splits(payment_request, days=3).status, "Held")
		self.assertEqual(self.update_splits(payment_request, days=3).status, "Settled")

	def test_a_hold_ended_on_the_dashboard_reads_as_settled(self):
		payment_request = self.make_paid_request()
		split = payment_request.splits[0]
		StubRazorpayClient().release_transfer(split.transfer_id)
		split.db_set("status", "Pending")

		self.assertEqual(self.update_splits(payment_request).status, "Settled")

	def test_a_transfer_not_made_yet_leaves_the_split_pending(self):
		for transfer_status in ("created", "pending", "failed"):
			with self.subTest(transfer_status):
				frappe.db.delete("Gateway Linked Account", {"gateway": self.gateway})
				StubRazorpayClient.next_transfer_status = transfer_status

				self.assertEqual(self.make_paid_request().splits[0].status, "Pending")

	def test_a_failed_transfer_alerts_once_and_recovers_when_razorpay_retries_it(self):
		StubRazorpayClient.next_transfer_status = "failed"
		payment_request = self.make_paid_request()

		self.assertEqual(self.update_splits(payment_request, days=2).status, "Failed")
		self.assertEqual(self.update_splits(payment_request, days=2).status, "Failed")
		self.sendmail.assert_called_once()

		((transfer,),) = StubRazorpayClient.transfers.values()
		transfer.status = "processed"
		split = self.update_splits(payment_request)
		self.assertEqual((split.status, split.transfer_id), ("Held", transfer.id))


class TestRouteRefunds(RouteTestCase):
	def get_reversed(self) -> list[int]:
		return [reversal["amount"] for reversal in StubRazorpayClient.created_reversals]

	def get_refunded(self) -> list[int]:
		return [refund["amount"] for refund in StubRazorpayClient.created_refunds]

	def get_refund(self, payment_request):
		return frappe.get_last_doc("Gateway Refund", {"payment_request": payment_request.name})

	def test_partial_refunds_take_back_exactly_the_payees_share(self):
		payment_request = self.make_paid_request()

		payment_request.create_refund(333.33)
		payment_request.reload().create_refund(666.67)

		self.assertEqual(self.get_reversed(), [29999, 60001])
		self.assertEqual(self.get_refunded(), [33333, 66667])
		self.assertEqual(payment_request.reload().status, "Refunded")
		self.assertNotIn("taken_minor", self.get_refund(payment_request).split_refunds)

	def test_each_payee_gives_back_its_own_share(self):
		payment_request = self.make_paid_request(shares=(600, 300))

		payment_request.create_refund(100)

		self.assertEqual(
			StubRazorpayClient.created_reversals,
			[
				{"transfer_id": split.transfer_id, "amount": amount}
				for split, amount in zip(payment_request.splits, (6000, 3000), strict=True)
			],
		)

	def test_the_share_comes_back_before_the_refund(self):
		payment_request = self.make_paid_request()
		StubRazorpayClient.drop_next("reverse_transfer")

		with self.assertRaises(GatewayUnavailableError):
			payment_request.create_refund(100)

		self.assertEqual(self.get_refunded(), [])

	def test_a_refund_sent_again_reverses_nothing_twice(self):
		payment_request = self.make_paid_request()
		StubRazorpayClient.lose_next_refund_answer = True
		with self.assertRaises(GatewayUnavailableError):
			payment_request.create_refund(500)
		self.assertEqual(self.get_refund(payment_request).status, "Pending")

		sync_splits()

		self.assertEqual(self.get_refund(payment_request).status, "Processed")
		self.assertEqual((self.get_reversed(), self.get_refunded()), ([45000], [50000]))

	def test_a_lost_reversal_is_sent_again_with_the_refund(self):
		payment_request = self.make_paid_request()
		StubRazorpayClient.drop_next("reverse_transfer")
		with self.assertRaises(GatewayUnavailableError):
			payment_request.create_refund(500)
		self.assertEqual(self.get_refunded(), [])

		sync_splits()

		self.assertEqual((self.get_reversed(), self.get_refunded()), ([45000], [50000]))

	def test_a_refused_reversal_fails_the_refund_and_moves_no_money(self):
		payment_request = self.make_paid_request()
		StubRazorpayClient.refuse_next("reverse_transfer")

		with self.assertRaises(GatewayRefusedError):
			payment_request.create_refund(500)

		self.assertEqual(self.get_refund(payment_request).status, "Failed")
		self.assertEqual(self.get_refunded(), [])

	def test_a_refund_refused_after_the_share_came_back_waits_and_holds_the_release(self):
		payment_request = self.make_paid_request()
		StubRazorpayClient.refuse_next("create_refund", "insufficient balance")
		with self.assertRaisesRegex(frappe.ValidationError, "has not made the refund yet.*insufficient"):
			payment_request.create_refund(500)
		self.assertEqual(self.get_refund(payment_request).status, "Pending")
		self.assertEqual(self.update_splits(payment_request, days=3).status, "Held")

		sync_splits()

		self.assertEqual(self.get_refund(payment_request).status, "Processed")
		self.assertEqual((self.get_reversed(), self.get_refunded()), ([45000], [50000]))
		self.assertEqual(self.update_splits(payment_request, days=3).status, "Settled")

	def test_a_second_payees_refused_reversal_waits_and_repeats_only_its_own(self):
		payment_request = self.make_paid_request(shares=(600, 300))
		reverse = StubRazorpayClient.reverse_transfer

		def refuse_the_second(client, transfer_id, amount):
			if client.created_reversals:
				raise GatewayRefusedError("no")
			reverse(client, transfer_id, amount)

		with (
			patch.object(StubRazorpayClient, "reverse_transfer", refuse_the_second),
			self.assertRaisesRegex(frappe.ValidationError, "has not made the refund yet"),
		):
			payment_request.create_refund(500)
		self.assertEqual((self.get_refund(payment_request).status, self.get_refunded()), ("Pending", []))

		sync_splits()

		self.assertEqual((self.get_reversed(), self.get_refunded()), ([30000, 15000], [50000]))

	def test_a_reversal_on_the_dashboard_is_not_taken_again_and_is_reported(self):
		payment_request = self.make_paid_request()
		StubRazorpayClient().reverse_transfer(payment_request.splits[0].transfer_id, 9000)
		testing.send_external_refund_webhook(payment_request.name, 100)

		payment_request.reload().create_refund(500)
		self.assertEqual(sum(self.get_reversed()), 50000)

		StubRazorpayClient().reverse_transfer(payment_request.splits[0].transfer_id, 1000)
		self.assertEqual(self.update_splits(payment_request, days=3).status, "Settled")
		self.assertIn("on purpose", self.sendmail.call_args.kwargs["message"])

	def test_a_second_refusal_waits_for_a_person(self):
		payment_request = self.make_paid_request()
		StubRazorpayClient.refuse_next("create_refund")
		with self.assertRaises(frappe.ValidationError):
			payment_request.create_refund(500)
		StubRazorpayClient.refuse_next("create_refund")

		sync_splits()
		sync_splits()

		refund = self.get_refund(payment_request)
		self.assertEqual(refund.status, "Pending")
		self.assertIn("Something is wrong", refund.error)
		self.assertEqual(self.get_refunded(), [])
		self.sendmail.assert_called_once()

	def test_a_share_too_small_to_reverse_waits_for_the_next_refund(self):
		payment_request = self.make_paid_request()

		payment_request.create_refund(1)
		self.assertEqual((self.get_reversed(), self.get_refunded()), ([], [100]))

		payment_request.reload().create_refund(1)
		self.assertEqual((self.get_reversed(), self.get_refunded()), ([180], [100, 100]))

	def test_a_refund_before_the_transfer_is_made_is_refused(self):
		StubRazorpayClient.next_transfer_status = "pending"
		payment_request = self.make_paid_request()

		with self.assertRaisesRegex(GatewayRefusedError, "Try later"):
			payment_request.create_refund(500)

		self.assertEqual((self.get_refund(payment_request).status, self.get_refunded()), ("Failed", []))

	def test_a_refund_after_the_release_is_refused_without_a_call(self):
		payment_request = self.make_paid_request(hold_days=0)
		self.assertEqual(payment_request.splits[0].status, "Settled")

		with self.assertRaises(SplitAlreadySettledError):
			payment_request.create_refund(100)

		self.assertEqual((self.get_reversed(), self.get_refunded()), ([], []))

	def test_a_payee_left_short_by_a_failed_refund_is_reported_on_release(self):
		payment_request = self.make_paid_request()
		StubRazorpayClient.next_refund_status = "pending"
		refund = payment_request.create_refund(500)
		testing.send_refund_webhook(refund.name, "Failed")

		self.assertEqual(self.update_splits(payment_request, days=3).status, "Settled")

		self.sendmail.assert_called_once()
		self.assertIn("450", self.sendmail.call_args.kwargs["message"])

	def test_a_new_refund_uses_the_share_a_failed_one_took_back(self):
		payment_request = self.make_paid_request()
		StubRazorpayClient.next_refund_status = "pending"
		refund = payment_request.create_refund(500)
		testing.send_refund_webhook(refund.name, "Failed")

		payment_request.reload().create_refund(500)

		self.assertEqual((self.get_reversed(), self.get_refunded()), ([45000], [50000, 50000]))


class TestRouteRefundRaces(RouteTestCase):
	"""Commits for real, which frees the locks another session would wait for."""

	commits = True

	def setUp(self):
		super().setUp()
		self.enterContext(testing.snapshot_isolation(False))
		self.addCleanup(self.remove_gateway)

	def remove_gateway(self):
		frappe.db.rollback()
		testing.remove_test_gateway(self.gateway)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit

	def test_a_reversal_counts_refunds_committed_after_this_snapshot(self):
		payment_request = self.make_paid_request()
		split = payment_request.splits[0]
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		payment_request.reload()
		other = testing.reserve_refund_elsewhere(payment_request.name, 400)
		row = {"split": split.name, "account_id": split.account_id, "amount_minor": 36000}
		testing.commit_elsewhere(
			"update `tabGateway Refund` set split_refunds = %s where name = %s",
			(frappe.as_json([row]), other),
		)

		# As in a webhook job, where a commit does not start a new snapshot.
		with testing.without_commits():
			self.assertFalse(frappe.db.exists("Gateway Refund", other))
			payment_request.create_refund(500)

		self.assertEqual([call["amount"] for call in StubRazorpayClient.created_reversals], [36000 + 45000])


SECRETS = ("ABCTE1234F", "123456789012", "HDFC0000001", "1 MG Road")


class TestRouteOnboarding(RouteTestCase):
	def submit(self, **details):
		return submit_linked_account(self.gateway, "Currency", "INR", {**ACCOUNT_DETAILS, **details})

	def get_steps(self) -> list[str]:
		return [step for step, _payload in StubRazorpayClient.onboarding_calls]

	def get_payload(self, step: str) -> dict:
		return next(payload for name, payload in StubRazorpayClient.onboarding_calls if name == step)

	def get_reference(self, account) -> dict:
		return frappe.parse_json(account.reload().gateway_reference)

	def test_a_submit_makes_the_account_and_its_route_product(self):
		account = self.submit(gstin="27ABCTE1234F1Z5")

		reference = self.get_reference(account)
		self.assertEqual(set(reference), {"account_id", "account_created_at", "stakeholder_id", "product_id"})
		self.assertEqual((account.status, account.account_id), ("Pending", reference["account_id"]))
		self.assertEqual(
			self.get_payload("create_account"),
			{
				"type": "route",
				"email": "asha@example.com",
				"business_type": "trust",
				"phone": "9876543210",
				"legal_business_name": "Asha Events Trust",
				"contact_name": "Asha",
				"profile": {
					"category": "media_and_entertainment",
					"subcategory": "ticketing",
					"addresses": {
						"registered": {
							"street1": "1 MG Road",
							"city": "Pune",
							"state": "MH",
							"postal_code": "411001",
							"country": "IN",
						}
					},
				},
				"legal_info": {"pan": "ABCTE1234F", "gst": "27ABCTE1234F1Z5"},
			},
		)
		self.assertEqual(
			self.get_payload("update_route_product"),
			{
				"account_number": "123456789012",
				"ifsc_code": "HDFC0000001",
				"beneficiary_name": "Asha Events Trust",
			},
		)

	def test_a_submit_needs_the_payees_business_category(self):
		for field in ("business_category", "business_subcategory"):
			with (
				self.subTest(field),
				self.assertRaisesRegex(frappe.ValidationError, "Business Category"),
			):
				self.submit(**{field: None})

		self.assertEqual(self.get_steps(), [])

	def test_a_persons_pan_goes_on_the_stakeholder(self):
		self.submit(business_type="individual", pan="ABCPE1234F")

		self.assertNotIn("legal_info", self.get_payload("create_account"))
		self.assertEqual(self.get_payload("create_stakeholder")["kyc"], {"pan": "ABCPE1234F"})

	def test_a_stopped_onboarding_resumes_without_a_second_account(self):
		steps = ("create_account", "create_stakeholder", "request_route_product", "update_route_product")
		for step in steps:
			with self.subTest(step):
				frappe.db.delete("Gateway Linked Account", {"gateway": self.gateway})
				StubRazorpayClient.reset()
				StubRazorpayClient.refuse_next(step)
				with self.assertRaises(GatewayRefusedError):
					self.submit()

				self.submit()

				calls = self.get_steps()
				self.assertEqual([calls.count(name) for name in steps], [1, 1, 1, 1])

	def test_corrected_details_reach_razorpay_without_its_fixed_fields(self):
		self.submit()
		StubRazorpayClient.onboarding_calls.clear()

		self.submit(
			legal_name="Asha Events Foundation",
			ifsc_code="ICIC0000001",
			business_category="not_for_profit",
			business_subcategory="charity",
		)

		self.assertEqual(self.get_steps(), ["update_account", "update_stakeholder", "update_route_product"])
		update = self.get_payload("update_account")
		self.assertEqual(update["legal_business_name"], "Asha Events Foundation")
		self.assertEqual(
			(update["profile"]["category"], update["profile"]["subcategory"]), ("not_for_profit", "charity")
		)
		self.assertFalse({"email", "business_type", "type"} & set(update))
		self.assertEqual(self.get_payload("update_route_product")["ifsc_code"], "ICIC0000001")

	def test_the_activation_status_decides_the_account_status(self):
		with self.freeze_time(add_to_date(now_datetime(), hours=-25)):
			account = self.submit()
		product_id = self.get_reference(account)["product_id"]
		requirements = [{"field_reference": "settlements.ifsc_code", "reason_code": "needs_clarification"}]

		for activation, expected in (
			("under_review", "Pending"),
			("needs_clarification", "Needs Clarification"),
			("activated", "Active"),
			("suspended", "Suspended"),
		):
			with self.subTest(activation):
				StubRazorpayClient.set_activation(product_id, activation, requirements)
				synced = sync_linked_account(account.name)
				self.assertEqual((synced.status, synced.gateway_status), (expected, activation))
				self.assertEqual(frappe.parse_json(synced.requirements), requirements)

	def test_an_activated_account_waits_out_the_cooling_period(self):
		account = self.submit()
		StubRazorpayClient.set_activation(self.get_reference(account)["product_id"], "activated")

		sync_linked_accounts()
		account.reload()
		self.assertEqual((account.status, account.gateway_status), ("Pending", "cooling_period"))

		with self.freeze_time(add_to_date(now_datetime(), hours=25)):
			sync_linked_accounts()
		self.assertEqual(account.reload().status, "Active")

	def test_the_cooling_period_starts_when_razorpay_made_the_account(self):
		StubRazorpayClient.refuse_next("create_account")
		with self.freeze_time(add_to_date(now_datetime(), days=-3)), self.assertRaises(GatewayRefusedError):
			self.submit()
		account = self.submit()
		self.assertLess(account.creation, add_to_date(now_datetime(), days=-2))
		StubRazorpayClient.set_activation(self.get_reference(account)["product_id"], "activated")

		self.assertEqual(sync_linked_account(account.name).gateway_status, "cooling_period")

	def test_a_hand_linked_account_keeps_its_status_and_is_never_onboarded(self):
		name = self.make_account()

		self.assertEqual(sync_linked_account(name).status, "Active")
		with self.assertRaisesRegex(frappe.ValidationError, "linked by hand"):
			self.submit()

		self.assertEqual(self.get_steps(), [])

	def test_pan_and_bank_details_are_never_stored(self):
		started = now_datetime()
		StubRazorpayClient.refuse_next("update_route_product", " ".join(SECRETS))
		with self.assertRaises(frappe.ValidationError):
			self.submit()
		account = self.submit()

		stored = [frappe.as_json(account)]
		stored += [
			frappe.as_json(log)
			for log in frappe.get_all("Integration Request", fields=["data", "output", "error"])
		]
		stored += [log.error for log in frappe.get_all("Error Log", {"creation": (">=", started)}, ["error"])]
		for text in stored:
			for secret in SECRETS:
				self.assertNotIn(secret, text)


class TestLiveRouteClient(IntegrationTestCase):
	"""Only what protects the payee's details: how calls fail, and what is logged."""

	def setUp(self):
		self.enterContext(testing.without_commits())
		self.log = self.enterContext(patch("bwh_payments.services.razorpay.live.log_request"))
		self.session = MagicMock()
		self.enterContext(
			patch("bwh_payments.services.razorpay.live.get_request_session", return_value=self.session)
		)
		self.client = LiveRazorpayClient("key", "secret")

	def answer(self, status_code: int, body: dict):
		response = requests.Response()
		response.status_code = status_code
		response._content = frappe.as_json(body).encode()
		self.session.request.return_value = response

	def test_a_refusal_keeps_the_reason_and_blanks_out_what_we_sent(self):
		self.answer(400, {"error": {"description": "PAN abcte1234f does not match Asha Events Trust"}})

		with self.assertRaises(GatewayRefusedError) as raised:
			self.client.create_account(
				{"legal_business_name": "Asha Events Trust", "legal_info": {"pan": "ABCTE1234F"}}
			)

		self.assertIn("PAN *** does not match ***", str(raised.exception))
		self.assertIsNone(raised.exception.__context__)
		self.assertNotIn("abcte1234f", str(self.log.call_args).casefold())

	def test_no_answer_and_a_server_error_are_unavailable(self):
		for failure in (requests.ConnectionError("pan=ABCTE1234F"), None):
			with self.subTest(failure):
				self.answer(502, {})
				self.session.request.side_effect = failure
				with self.assertRaises(GatewayUnavailableError) as raised:
					self.client.create_account({"legal_info": {"pan": "ABCTE1234F"}})
				self.assertNotIn("ABCTE1234F", str(raised.exception))
				self.assertIsNone(raised.exception.__context__)

	def test_an_unreadable_answer_never_repeats_it(self):
		self.answer(200, {"legal_info": {"pan": "ABCTE1234F"}})

		with self.assertRaises(Exception) as raised:
			self.client.create_account({})

		self.assertNotIn("ABCTE1234F", str(raised.exception))

	def test_transfers_are_read_from_the_expanded_order(self):
		order = {
			"id": "order_1",
			"transfers": {
				"entity": "collection",
				"items": [
					{
						"id": "trf_1",
						"recipient": "acc_1",
						"status": "processed",
						"on_hold": True,
						"amount_reversed": 0,
						"settlement_status": None,
					}
				],
			},
		}
		with patch("bwh_payments.services.razorpay.live.make_get_request", return_value=order) as get:
			(transfer,) = self.client.get_order_transfers("order_1")

		self.assertTrue(get.call_args.args[0].endswith("/v1/orders/order_1?expand[]=transfers"))
		self.assertEqual((transfer.id, transfer.recipient, transfer.on_hold), ("trf_1", "acc_1", True))

	def test_a_release_ends_the_hold_with_a_boolean(self):
		released = {"id": "trf_1", "recipient": "acc_1", "on_hold": False}
		with patch("bwh_payments.services.razorpay.live.make_patch_request", return_value=released) as send:
			self.client.release_transfer("trf_1")

		self.assertTrue(send.call_args.args[0].endswith("/v1/transfers/trf_1"))
		self.assertIs(send.call_args.kwargs["json"]["on_hold"], False)
