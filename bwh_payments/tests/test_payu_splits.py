# Copyright (c) 2026, Build With Hussain and contributors
# See license.txt

import hashlib
import json
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, get_datetime, now_datetime

from bwh_payments.api import SplitAlreadySettledError, create_payment
from bwh_payments.bwh_payments.doctype.gateway_linked_account.test_gateway_linked_account import (
	PayUSplitTestCase,
	make_linked_account,
)
from bwh_payments.bwh_payments.doctype.gateway_payment_request.gateway_payment_request import (
	GatewayPaymentRequest,
	sync_splits,
)
from bwh_payments.bwh_payments.doctype.gateway_refund.gateway_refund import GatewayRefund
from bwh_payments.bwh_payments.doctype.payu_gateway_settings.test_payu_gateway_settings import (
	PAYU_GATEWAY,
	PAYU_KEY,
	PAYU_SALT,
)
from bwh_payments.services import GatewayRefusedError, GatewayUnavailableError
from bwh_payments.services.payu.live import LivePayUClient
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


def make_two_split_request(first: float, second: float, first_hold: int = 2, second_hold: int = 2):
	"""Two payees; the first carries the platform's share at checkout."""
	return make_split_request(
		splits=[
			{"linked_account": make_linked_account().name, "amount": first, "hold_days": first_hold},
			{
				"linked_account": make_linked_account(ref_docname="USD").name,
				"amount": second,
				"hold_days": second_hold,
			},
		]
	)


def pay(payment_request) -> str:
	"""The shopper pays through the checkout form, so PayU holds what its splitRequest names."""
	fields = frappe.get_single("PayU Gateway Settings").build_checkout_form(payment_request)[1]
	mihpayid = StubPayUClient.pay(payment_request.order_ref, json.loads(fields.get("splitRequest") or "null"))
	payment_request.sync_status()
	payment_request.reload()
	return mihpayid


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
			"under one paisa": {"splits": [{"linked_account": account, "amount": 0.004}]},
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


def record_commits(payment_request) -> list[bool]:
	"""Whether the split lock was held at each commit."""
	held = []
	lock = f"bwh_split_{payment_request.name}"

	def commit():
		held.append(not frappe.db.sql("SELECT IS_FREE_LOCK(%s)", (lock,))[0][0])

	return held, patch.object(frappe.db, "commit", side_effect=commit)


def update_splits(payment_request):
	frappe.get_doc("Gateway Payment Request", payment_request.name).update_splits()


def get_split(payment_request):
	payment_request.reload()
	return payment_request.splits[0]


class TestSplitLifecycle(PayUSplitTestCase):
	def test_paying_enqueues_the_split_confirmation(self):
		payment_request = make_split_request()

		with patch("frappe.enqueue_doc") as enqueue_doc:
			pay(payment_request)

		enqueue_doc.assert_called_once_with(
			"Gateway Payment Request", payment_request.name, "update_splits", enqueue_after_commit=True
		)

	def test_a_request_without_splits_enqueues_nothing(self):
		payment_request = create_payment("Currency", "INR", 1000, "INR", PAYU_GATEWAY, **CUSTOMER)

		with patch("frappe.enqueue_doc") as enqueue_doc:
			pay(payment_request)

		enqueue_doc.assert_not_called()

	def test_confirm_marks_the_split_held_and_keeps_it_until_due(self):
		payment_request = make_split_request(hold_days=2)
		pay(payment_request)

		update_splits(payment_request)

		self.assertEqual(get_split(payment_request).status, "Held")
		self.assertEqual(StubPayUClient.released, [])

	def test_the_split_status_payu_reports_decides_the_split_status(self):
		account = make_linked_account().name
		for split_status, expected in (("failed", "Failed"), ("in_progress", "Pending"), ("SUCCESS", "Held")):
			with self.subTest(split_status):
				payment_request = make_split_request(
					splits=[{"linked_account": account, "amount": 900, "hold_days": 2}]
				)
				pay(payment_request)
				StubPayUClient.split_status = split_status

				update_splits(payment_request)

				self.assertEqual(get_split(payment_request).status, expected)

	def test_a_split_payu_reports_failed_alerts_once(self):
		payment_request = make_split_request(hold_days=2)
		pay(payment_request)
		StubPayUClient.split_status = "failed"
		split = payment_request.splits[0].name
		events = []

		with (
			patch.object(
				frappe.db,
				"commit",
				side_effect=lambda: events.append(
					frappe.db.get_value("Gateway Payment Split", split, "status")
				),
			),
			patch("frappe.sendmail", side_effect=lambda **kwargs: events.append("sendmail")),
		):
			update_splits(payment_request)
			update_splits(payment_request)

		self.assertEqual(events.count("sendmail"), 1)
		self.assertEqual(events[events.index("sendmail") - 1], "Failed")
		self.assertTrue(frappe.get_all("Error Log", {"reference_name": payment_request.name}))

	def test_hold_days_zero_releases_at_once(self):
		payment_request = make_split_request(hold_days=0)
		mihpayid = pay(payment_request)

		update_splits(payment_request)

		split = get_split(payment_request)
		mid = frappe.parse_json(
			frappe.db.get_value("Gateway Linked Account", split.linked_account, "gateway_reference")
		)["mid"]
		self.assertEqual((split.status, split.gateway_status), ("Settled", "release_accepted"))
		self.assertEqual(StubPayUClient.released, [{"var1": mihpayid, "var2": mid}])

	def test_a_failed_instant_release_is_retried_by_sync(self):
		payment_request = make_split_request(hold_days=0)
		pay(payment_request)
		StubPayUClient.fail_next_release("Release could not be processed")

		update_splits(payment_request)
		self.assertEqual(get_split(payment_request).status, "Held")

		sync_splits()
		self.assertEqual(get_split(payment_request).status, "Settled")

	def test_sync_releases_a_due_split(self):
		payment_request = make_split_request(hold_days=2)
		pay(payment_request)
		update_splits(payment_request)

		sync_splits()
		self.assertEqual(get_split(payment_request).status, "Held")

		with self.freeze_time(add_to_date(now_datetime(), days=2, hours=1)):
			sync_splits()
		self.assertEqual(get_split(payment_request).status, "Settled")

	def test_a_sync_leaves_a_settled_sibling_alone(self):
		payment_request = make_two_split_request(600, 300, first_hold=0, second_hold=2)
		pay(payment_request)
		update_splits(payment_request)
		settled, held = payment_request.reload().splits
		self.assertEqual((settled.status, held.status), ("Settled", "Held"))
		held.db_set("status", "Pending")

		update_splits(payment_request)

		self.assertEqual([split.status for split in payment_request.reload().splits], ["Settled", "Held"])
		self.assertEqual(len(StubPayUClient.released), 1)

	def test_a_stale_save_keeps_a_release_made_meanwhile(self):
		payment_request = make_split_request(hold_days=0)
		pay(payment_request)
		stale = frappe.get_doc("Gateway Payment Request", payment_request.name)
		self.assertEqual(stale.splits[0].status, "Pending")

		update_splits(payment_request)
		stale.save(ignore_permissions=True)

		self.assertEqual(get_split(payment_request).status, "Settled")

	def test_update_splits_reads_after_a_commit_under_the_lock(self):
		payment_request = make_split_request(hold_days=2)
		pay(payment_request)
		held, recording = record_commits(payment_request)

		with recording:
			update_splits(payment_request)

		self.assertTrue(held and all(held))

	def test_a_release_is_committed_as_soon_as_payu_accepts_it(self):
		payment_request = make_split_request(hold_days=0)
		pay(payment_request)
		statuses = []
		split = payment_request.splits[0].name

		with patch.object(
			frappe.db,
			"commit",
			side_effect=lambda: statuses.append(
				frappe.db.get_value("Gateway Payment Split", split, "status")
			),
		):
			update_splits(payment_request)

		self.assertEqual(statuses, ["Pending", "Settled", "Settled"])

	def test_already_accepted_counts_as_settled(self):
		payment_request = make_split_request(hold_days=0)
		StubPayUClient.released_already.add(pay(payment_request))

		update_splits(payment_request)

		split = get_split(payment_request)
		self.assertEqual((split.status, split.gateway_status), ("Settled", "release_accepted"))

	def test_a_refused_release_stays_held(self):
		payment_request = make_split_request(hold_days=0)
		pay(payment_request)
		StubPayUClient.fail_next_release("Invalid child merchant")

		update_splits(payment_request)

		self.assertEqual(get_split(payment_request).status, "Held")
		self.assertTrue(frappe.get_all("Error Log", {"reference_name": payment_request.name}))

	def test_a_payee_without_a_child_mid_is_not_released(self):
		account = make_linked_account(gateway_reference=None).name
		payment_request = make_split_request(
			splits=[{"linked_account": account, "amount": 900, "hold_days": 0}]
		)
		pay(payment_request)

		update_splits(payment_request)

		self.assertEqual(get_split(payment_request).status, "Held")
		self.assertEqual(StubPayUClient.released, [])

	def test_a_split_to_an_account_no_longer_active_waits_and_alerts_once(self):
		payment_request = make_split_request(hold_days=0)
		pay(payment_request)
		account = payment_request.splits[0].linked_account
		frappe.db.set_value("Gateway Linked Account", account, "status", "Suspended")

		with patch("frappe.sendmail") as sendmail:
			update_splits(payment_request)
			sync_splits()

		split = get_split(payment_request)
		self.assertEqual((split.status, split.gateway_status), ("Held", "account_not_active"))
		self.assertEqual(StubPayUClient.released, [])
		sendmail.assert_called_once()

		frappe.db.set_value("Gateway Linked Account", account, "status", "Active")
		sync_splits()

		self.assertEqual(get_split(payment_request).status, "Settled")

	def test_a_release_without_the_payu_id_is_refused(self):
		payment_request = make_split_request(hold_days=0)
		payment_request.gateway_transaction_ref = None

		with self.assertRaises(frappe.ValidationError):
			frappe.get_single("PayU Gateway Settings").release_split(
				payment_request, payment_request.splits[0]
			)

		self.assertEqual(StubPayUClient.released, [])

	def test_sync_ignores_splits_of_unpaid_requests(self):
		make_split_request()

		with patch.object(GatewayPaymentRequest, "update_splits") as update_splits:
			sync_splits()

		update_splits.assert_not_called()

	def test_sync_skips_failed_and_fully_refunded_splits(self):
		account = make_linked_account().name
		failed, refunded = (
			make_split_request(splits=[{"linked_account": account, "amount": 900, "hold_days": 2}])
			for _ in range(2)
		)
		for payment_request in (failed, refunded):
			pay(payment_request)
			update_splits(payment_request)
		failed.reload().splits[0].db_set({"status": "Failed", "gateway_status": "failed"})
		refunded.db_set("status", "Refunded")

		with (
			patch.object(GatewayPaymentRequest, "update_splits") as update,
			self.freeze_time(add_to_date(now_datetime(), days=3)),
		):
			sync_splits()

		update.assert_not_called()

	def test_a_split_unconfirmed_after_24h_fails_and_alerts_once(self):
		payment_request = make_split_request(hold_days=2)
		StubPayUClient.splits.pop(pay(payment_request))
		update_splits(payment_request)
		self.assertEqual(get_split(payment_request).status, "Pending")

		with patch("frappe.sendmail") as sendmail, self.freeze_time(add_to_date(now_datetime(), hours=25)):
			sync_splits()
			sync_splits()

		split = get_split(payment_request)
		self.assertEqual((split.status, split.gateway_status), ("Failed", "not_confirmed"))
		sendmail.assert_called_once()

	def test_the_alert_goes_to_system_manager_emails_after_the_failure_is_committed(self):
		payment_request = make_split_request(hold_days=2)
		StubPayUClient.splits.pop(pay(payment_request))
		events = []
		split = payment_request.splits[0].name

		def commit():
			events.append(("commit", frappe.db.get_value("Gateway Payment Split", split, "status")))

		def sendmail(**kwargs):
			events.append(("sendmail", kwargs["recipients"]))
			raise frappe.OutgoingEmailError("SMTP down")

		with (
			patch.object(frappe.db, "commit", side_effect=commit),
			patch("frappe.sendmail", side_effect=sendmail),
			self.freeze_time(add_to_date(now_datetime(), hours=25)),
		):
			update_splits(payment_request)

		recipients = next(value for event, value in events if event == "sendmail")
		self.assertIn(frappe.db.get_value("User", "Administrator", "email"), recipients)
		self.assertNotIn("Administrator", recipients)
		self.assertLess(events.index(("commit", "Failed")), [event for event, _ in events].index("sendmail"))
		self.assertEqual(get_split(payment_request).status, "Failed")
		self.assertTrue(frappe.get_all("Error Log", {"reference_name": payment_request.name}))

	def test_a_failed_split_payu_lists_later_is_held_again(self):
		payment_request = make_split_request(hold_days=2)
		mihpayid = pay(payment_request)
		listed = StubPayUClient.splits.pop(mihpayid)
		with patch("frappe.sendmail"), self.freeze_time(add_to_date(now_datetime(), hours=25)):
			sync_splits()
		self.assertEqual(get_split(payment_request).status, "Failed")

		StubPayUClient.splits[mihpayid] = listed
		sync_splits()

		self.assertEqual(get_split(payment_request).status, "Held")

	def test_a_split_payu_refuses_to_list_still_fails_after_24h(self):
		payment_request = make_split_request(hold_days=2)
		pay(payment_request)
		refused = frappe.ValidationError("PayU rejected the request: no split found")

		with (
			patch.object(StubPayUClient, "get_split_info", side_effect=refused),
			patch("frappe.sendmail") as sendmail,
			self.freeze_time(add_to_date(now_datetime(), hours=25)),
		):
			sync_splits()

		self.assertEqual(get_split(payment_request).status, "Failed")
		sendmail.assert_called_once()


def get_var8(index: int = -1) -> dict:
	return StubPayUClient.created_refunds[index]["var8"]


class TestSplitRefunds(PayUSplitTestCase):
	def make_held_split(self, hold_days: int = 2):
		payment_request = make_split_request(1000, 900, hold_days=hold_days)
		pay(payment_request)
		update_splits(payment_request)
		payment_request.reload()
		return payment_request

	def settle(self, *refunds):
		for refund in refunds:
			StubPayUClient.set_refund_status(refund.refund_id, "SUCCESS")
		frappe.get_doc("Gateway Payment Request", refunds[0].payment_request).update_pending_refunds()

	def test_a_plain_payu_refund_sends_its_name_as_the_token_and_no_var8(self):
		payment_request = create_payment("Currency", "INR", 1000, "INR", PAYU_GATEWAY, **CUSTOMER)
		pay(payment_request)

		refund = payment_request.create_refund(40)

		self.assertNotIn("var8", StubPayUClient.created_refunds[0])
		self.assertEqual(StubPayUClient.created_refunds[0]["var2"], refund.name)

	def test_partial_then_full_refund_reverse_the_split_exactly(self):
		payment_request = self.make_held_split()
		account_id = payment_request.splits[0].account_id

		first = payment_request.create_refund(333.33)
		second = payment_request.create_refund(666.67)

		self.assertEqual(get_var8(0), {account_id: {"amount": "333.33", "aggregatorRefundAmount": "33.34"}})
		self.assertEqual(get_var8(1), {account_id: {"amount": "666.67", "aggregatorRefundAmount": "66.66"}})
		self.assertEqual(
			[refund["var2"] for refund in StubPayUClient.created_refunds], [first.name, second.name]
		)

		self.settle(first, second)

		payment_request.reload()
		self.assertEqual(payment_request.status, "Refunded")
		self.assertEqual(payment_request.get_split_taken(), {payment_request.splits[0].name: 90000})

	def test_a_second_refund_counts_the_pending_first(self):
		# With the first refund still Pending, the second must not take the first's share again: the payee
		# would give back 1350 of a 900 split.
		payment_request = self.make_held_split()
		account_id = payment_request.splits[0].account_id

		first = payment_request.create_refund(500)
		second = payment_request.create_refund(500)

		self.assertEqual(get_var8(1), {account_id: {"amount": "500.00", "aggregatorRefundAmount": "50.00"}})
		taken = sum(
			row["amount_minor"]
			for refund in (first, second)
			for row in frappe.parse_json(refund.split_refunds)
		)
		self.assertEqual(taken, 90000)

		self.settle(first)
		self.assertEqual(get_split(payment_request).status, "Held")

	def test_split_refunds_are_saved_as_text(self):
		# Frappe version-16 refuses a list in a JSON field, which would block every split refund there.
		# Not dispatched, as that reloads the refund, and the database returns text either way.
		with patch.object(GatewayPaymentRequest, "dispatch_refund", return_value=None):
			refund = self.make_held_split().create_refund(500)

		self.assertIsInstance(refund.split_refunds, str)

	def test_a_failed_refund_frees_its_share(self):
		payment_request = self.make_held_split()
		StubPayUClient.refuse_next_refund()
		with self.assertRaises(frappe.ValidationError):
			payment_request.create_refund(500)

		payment_request.create_refund(500)

		self.assertEqual(get_var8()[payment_request.splits[0].account_id]["amount"], "500.00")

	def test_a_split_refund_payu_did_not_answer_stays_pending_and_is_resent_as_itself(self):
		payment_request = self.make_held_split()
		timeout = GatewayUnavailableError("PayU did not answer")
		with (
			patch.object(StubPayUClient, "refund", side_effect=timeout),
			self.assertRaises(GatewayUnavailableError),
		):
			payment_request.create_refund(500)
		refund = frappe.get_last_doc("Gateway Refund", {"payment_request": payment_request.name})
		self.assertEqual((refund.status, refund.refund_id), ("Pending", None))

		sync_splits()

		refund.reload()
		self.assertEqual(StubPayUClient.created_refunds[-1]["var2"], refund.name)
		self.assertEqual(refund.status, "Pending")
		self.assertTrue(refund.refund_id)

	def test_a_split_refund_commits_none_of_the_callers_work_before_it_validates(self):
		payment_request = self.make_held_split()
		commits = []

		with (
			patch.object(frappe.db, "commit", side_effect=lambda: commits.append(True)),
			self.assertRaises(frappe.ValidationError),
		):
			payment_request.create_refund(5000)

		self.assertEqual(commits, [])

	def test_a_split_refund_reads_the_committed_rows_under_the_lock(self):
		# The caller's transaction may hold a snapshot older than the lock, so only a locking read is current.
		payment_request = self.make_held_split()
		queries = []
		sql = frappe.db.sql

		def record(query, *args, **kwargs):
			queries.append(str(query))
			return sql(query, *args, **kwargs)

		with patch.object(frappe.db, "sql", side_effect=record):
			payment_request.create_refund(100)

		for table in ("Gateway Payment Request", "Gateway Payment Split", "Gateway Refund"):
			with self.subTest(table):
				self.assertTrue(
					any(f"`tab{table}`" in query and "FOR UPDATE" in query.upper() for query in queries)
				)

	def test_a_resent_split_refund_holds_the_split_lock(self):
		payment_request = self.make_held_split()
		with (
			patch.object(
				StubPayUClient, "refund", side_effect=GatewayUnavailableError("PayU did not answer")
			),
			self.assertRaises(GatewayUnavailableError),
		):
			payment_request.create_refund(500)
		held, recording = record_commits(payment_request)

		with recording:
			payment_request.reload().update_pending_refunds()

		self.assertTrue(held and all(held))

	def send_unanswered(self, payment_request, amount: float):
		with (
			patch.object(
				StubPayUClient, "refund", side_effect=GatewayUnavailableError("PayU did not answer")
			),
			self.assertRaises(GatewayUnavailableError),
		):
			payment_request.create_refund(amount)
		return frappe.get_last_doc("Gateway Refund", {"payment_request": payment_request.name})

	def test_a_payu_outage_on_resend_keeps_the_refund_pending_for_the_next_sync(self):
		payment_request = self.make_held_split()
		unanswered = self.send_unanswered(payment_request, 200)

		with (
			patch.object(
				StubPayUClient, "refund", side_effect=GatewayUnavailableError("PayU did not answer")
			),
			self.assertRaises(GatewayUnavailableError),
		):
			payment_request.reload().update_pending_refunds()

		unanswered.reload()
		self.assertEqual((unanswered.status, unanswered.error), ("Pending", None))

		payment_request.reload().update_pending_refunds()
		self.assertTrue(unanswered.reload().refund_id)

	def test_each_resent_split_refund_is_committed_once_payu_takes_it(self):
		payment_request = self.make_held_split()
		self.send_unanswered(payment_request, 100)
		self.send_unanswered(payment_request, 200)
		events = []
		refund = StubPayUClient.refund

		def send(client, *args, **kwargs):
			events.append("send")
			return refund(client, *args, **kwargs)

		with (
			patch.object(StubPayUClient, "refund", send),
			patch.object(
				frappe.db,
				"commit",
				side_effect=lambda: events.append(
					frappe.db.count(
						"Gateway Refund",
						{"payment_request": payment_request.name, "refund_id": ["is", "set"]},
					)
				),
			),
		):
			payment_request.reload().update_pending_refunds()

		second_send = [index for index, event in enumerate(events) if event == "send"][1]
		self.assertIn(1, events[:second_send])

	def test_syncing_a_payment_without_splits_takes_no_lock_and_commits_nothing(self):
		payment_request = create_payment("Currency", "INR", 1000, "INR", PAYU_GATEWAY, **CUSTOMER)
		pay(payment_request)
		refund = payment_request.create_refund(40)
		StubPayUClient.set_refund_status(refund.refund_id, "SUCCESS")
		commits = []

		with (
			patch.object(frappe.db, "commit", side_effect=lambda: commits.append(True)),
			patch(f"{GatewayPaymentRequest.__module__}.fresh_named_lock") as fresh_named_lock,
		):
			payment_request.reload().update_pending_refunds()

		self.assertEqual(commits, [])
		fresh_named_lock.assert_not_called()
		self.assertEqual(refund.reload().status, "Processed")

	def test_sending_a_refund_leaves_a_refusal_to_its_caller(self):
		payment_request = self.make_held_split()
		refund = self.send_unanswered(payment_request, 100)
		StubPayUClient.refuse_next_refund()
		commits = []

		with (
			patch.object(frappe.db, "commit", side_effect=lambda: commits.append(True)),
			self.assertRaises(GatewayRefusedError),
		):
			payment_request.send_refund(payment_request.get_gateway_settings(), refund)

		self.assertEqual((refund.reload().status, commits), ("Pending", []))

	def test_a_refund_the_gateway_took_is_never_marked_failed(self):
		payment_request = create_payment("Currency", "INR", 1000, "INR", PAYU_GATEWAY, **CUSTOMER)
		pay(payment_request)
		save = GatewayRefund.save
		saves = []

		def save_once_failing(refund, *args, **kwargs):
			saves.append(refund.status)
			if len(saves) == 1:
				raise frappe.ValidationError("could not save")
			return save(refund, *args, **kwargs)

		with (
			patch.object(GatewayRefund, "save", save_once_failing),
			self.assertRaises(frappe.ValidationError),
		):
			payment_request.create_refund(40)

		refund = frappe.get_last_doc("Gateway Refund", {"payment_request": payment_request.name})
		self.assertEqual(refund.status, "Pending")

	def test_a_resent_split_refund_payu_refuses_stays_pending_for_a_person(self):
		payment_request = self.make_held_split()
		with (
			patch.object(
				StubPayUClient, "refund", side_effect=GatewayUnavailableError("PayU did not answer")
			),
			self.assertRaises(GatewayUnavailableError),
		):
			payment_request.create_refund(500)
		refund = frappe.get_last_doc("Gateway Refund", {"payment_request": payment_request.name})
		StubPayUClient.refuse_next_refund("Duplicate request")
		events = []

		def commit():
			events.append(("commit", frappe.db.get_value("Gateway Refund", refund.name, "error")))

		with (
			patch.object(frappe.db, "commit", side_effect=commit),
			patch("frappe.sendmail", side_effect=lambda **kwargs: events.append(("sendmail", None))),
		):
			payment_request.reload().update_pending_refunds()
			payment_request.update_pending_refunds()

		refund.reload()
		self.assertEqual((refund.status, refund.refund_id), ("Pending", None))
		self.assertIn("Duplicate request", refund.error)
		self.assertEqual(len(StubPayUClient.created_refunds), 1)
		self.assertTrue(frappe.get_all("Error Log", {"reference_name": refund.name}))
		alerted = events.index(("sendmail", None))
		self.assertEqual([event for event in events if event[0] == "sendmail"], [("sendmail", None)])
		self.assertTrue(any(event == "commit" and error for event, error in events[:alerted]))

	def test_the_platform_part_stays_on_the_first_payee(self):
		payment_request = make_two_split_request(0.50, 899)
		pay(payment_request)
		update_splits(payment_request)
		first, second = (split.account_id for split in payment_request.reload().splits)

		payment_request.create_refund(10)

		self.assertEqual(
			get_var8(),
			{
				first: {"amount": "1.01", "aggregatorRefundAmount": "1.01"},
				second: {"amount": "8.99", "aggregatorRefundAmount": "0.00"},
			},
		)

	def test_a_refund_too_small_to_take_from_the_payee_is_still_a_split_refund(self):
		payment_request = self.make_held_split()

		refund = payment_request.create_refund(0.01)

		self.assertEqual(
			get_var8(),
			{payment_request.splits[0].account_id: {"amount": "0.01", "aggregatorRefundAmount": "0.01"}},
		)
		self.assertEqual(StubPayUClient.created_refunds[-1]["var2"], refund.name)

	def test_a_failed_split_gives_back_nothing(self):
		payment_request = make_two_split_request(600, 300)
		pay(payment_request)
		update_splits(payment_request)
		held, failed = payment_request.reload().splits
		failed.db_set({"status": "Failed", "gateway_status": "not_confirmed"})

		payment_request.reload().create_refund(100)

		taken = payment_request.get_split_taken()
		self.assertEqual((taken[held.name], taken[failed.name]), (6000, 0))

	def test_a_fully_refunded_split_is_never_released(self):
		payment_request = self.make_held_split()
		self.settle(payment_request.create_refund())

		with self.freeze_time(add_to_date(now_datetime(), days=3)):
			sync_splits()

		self.assertEqual(get_split(payment_request).status, "Held")
		self.assertEqual(StubPayUClient.released, [])

	def test_a_pending_refund_holds_back_the_release(self):
		payment_request = self.make_held_split()
		refund = payment_request.create_refund(100)

		with self.freeze_time(add_to_date(now_datetime(), days=3)):
			update_splits(payment_request)
		self.assertEqual(get_split(payment_request).status, "Held")

		self.settle(refund)
		with self.freeze_time(add_to_date(now_datetime(), days=3)):
			update_splits(payment_request)
		self.assertEqual(get_split(payment_request).status, "Settled")

	def test_sync_settles_pending_refunds_before_releasing(self):
		payment_request = self.make_held_split()
		payment_request.create_refund(100)
		calls = []

		with (
			patch.object(
				GatewayPaymentRequest, "update_pending_refunds", lambda doc: calls.append("refunds")
			),
			patch.object(GatewayPaymentRequest, "update_splits", lambda doc: calls.append("splits")),
			self.freeze_time(add_to_date(now_datetime(), days=3)),
		):
			sync_splits()

		self.assertEqual(calls, ["refunds", "splits"])

	def test_a_refund_beyond_the_platform_share_holds_the_release_and_alerts_once(self):
		payment_request = self.make_held_split()
		payment_request.record_external_refund("rfnd_dashboard", 200).apply_gateway_status("processed")

		with patch("frappe.sendmail") as sendmail, self.freeze_time(add_to_date(now_datetime(), days=3)):
			sync_splits()
			sync_splits()

		split = get_split(payment_request)
		self.assertEqual((split.status, split.gateway_status), ("Held", "refund_exceeds_platform"))
		self.assertEqual(StubPayUClient.released, [])
		sendmail.assert_called_once()

	def test_a_refund_within_the_platform_share_still_releases(self):
		payment_request = self.make_held_split()
		payment_request.record_external_refund("rfnd_dashboard", 100).apply_gateway_status("processed")

		with self.freeze_time(add_to_date(now_datetime(), days=3)):
			sync_splits()

		self.assertEqual(get_split(payment_request).status, "Settled")

	def test_a_split_held_again_after_a_plain_refund_is_not_released(self):
		payment_request = self.make_held_split()
		payment_request.splits[0].db_set({"status": "Failed", "gateway_status": "not_confirmed"})
		self.settle(payment_request.reload().create_refund(200))

		with patch("frappe.sendmail"), self.freeze_time(add_to_date(now_datetime(), days=3)):
			sync_splits()

		split = get_split(payment_request)
		self.assertEqual((split.status, split.gateway_status), ("Held", "refund_exceeds_platform"))
		self.assertEqual(StubPayUClient.released, [])

	def test_sync_settles_an_external_refund_before_releasing(self):
		payment_request = self.make_held_split()
		payment_request.record_external_refund("8800000001", 50)
		StubPayUClient.add_refund("8800000001", "SUCCESS", payment_request.gateway_transaction_ref, "50.00")

		with self.freeze_time(add_to_date(now_datetime(), days=3)):
			sync_splits()

		self.assertEqual(
			frappe.db.get_value("Gateway Refund", {"refund_id": "8800000001"}, "status"), "Processed"
		)
		self.assertEqual(get_split(payment_request).status, "Settled")

	def test_a_refund_with_every_split_failed_is_a_plain_refund(self):
		payment_request = self.make_held_split()
		payment_request.splits[0].db_set({"status": "Failed", "gateway_status": "not_confirmed"})

		refund = payment_request.reload().create_refund(100)

		self.assertNotIn("var8", StubPayUClient.created_refunds[-1])
		self.assertIsNone(refund.reload().split_refunds)

	def test_a_refund_after_release_is_refused_without_a_gateway_call(self):
		payment_request = self.make_held_split(hold_days=0)
		self.assertEqual(payment_request.splits[0].status, "Settled")

		with self.assertRaises(SplitAlreadySettledError):
			payment_request.create_refund(100)

		self.assertEqual(StubPayUClient.created_refunds, [])
		self.assertFalse(frappe.db.exists("Gateway Refund", {"payment_request": payment_request.name}))


LISTING = {
	"child_merchants": {
		"product_accounts": [
			{
				"uuid": "11f0-badd-c184cc6c-8834-02975f21d323",
				"mid": 30949833,
				"onboarding_completed": True,
				"product_account_detail": {"pg_key": "zuHLVs"},
			}
		]
	},
	"total_childs": 1,
}


class TestLivePayUClient(IntegrationTestCase):
	def client(self):
		return LivePayUClient("key", "salt", test_mode=True)

	def test_the_sub_account_listing_is_read_from_product_accounts(self):
		with patch.object(LivePayUClient, "send", return_value=LISTING):
			sub_account = self.client().get_sub_account("8000001", "30949833")
			missing = self.client().get_sub_account("8000001", "30949834")

		self.assertEqual((sub_account.onboarding_completed, sub_account.pg_key), (True, "zuHLVs"))
		self.assertIsNone(missing)

	def test_a_child_merchant_mid_may_come_back_as_a_number(self):
		created = {"product_account": {"uuid": "11ec-d682", "mid": 20000012}}
		with patch.object(LivePayUClient, "send", return_value=created):
			child = self.client().create_child_merchant({})

		self.assertEqual((child.uuid, child.mid), ("11ec-d682", "20000012"))

	def test_an_unreadable_hub_answer_never_repeats_it(self):
		cases = {
			"child merchant": (
				{"product_account": {"uuid": "11ec-d682", "pancard_number": "ABCTE1234F"}},
				lambda client: client.create_child_merchant({}),
			),
			"token": (
				{"error": "invalid_client ABCTE1234F"},
				lambda client: client.get_hub_token("fetch_child_merchants"),
			),
		}
		for case, (answer, call) in cases.items():
			with (
				self.subTest(case),
				patch.object(LivePayUClient, "send", return_value=answer),
				self.assertRaises(frappe.ValidationError) as raised,
			):
				call(self.client())
			self.assertNotIn("ABCTE1234F", str(raised.exception))
			self.assertIsNone(raised.exception.__cause__)
			self.assertIsNone(raised.exception.__context__)

	def test_a_failed_call_keeps_the_request_out_of_the_error(self):
		# The request body carries the payee's PAN and bank details, the client secret and the merchant key.
		leak = Exception("pancard_number=ABCTE1234F")
		session = MagicMock()
		session.request.side_effect = leak
		cases = {
			"hub": (
				patch("bwh_payments.services.payu.live.get_request_session", return_value=session),
				lambda client: client.send("POST", "https://hub", "/api", json={}),
				frappe.ValidationError,
			),
			"postservice": (
				patch("bwh_payments.services.payu.live.make_post_request", side_effect=leak),
				lambda client: client.verify_payment("txn"),
				GatewayUnavailableError,
			),
		}
		for case, (failing, call, error) in cases.items():
			with (
				self.subTest(case),
				failing,
				patch("bwh_payments.services.payu.live.log_request"),
				self.assertRaises(error) as raised,
			):
				call(self.client())
			self.assertIsNone(raised.exception.__cause__)
			self.assertIsNone(raised.exception.__context__)

	def test_hub_tokens_are_cached_per_hub(self):
		self.addCleanup(frappe.cache.delete_keys, "bwh_payments:payu_hub_token")
		token = {"access_token": "token", "expires_in": 3600}
		with patch.object(LivePayUClient, "send", return_value=token) as send:
			LivePayUClient("key", "salt", test_mode=True, hub_client_id="client").get_hub_token("scope")
			LivePayUClient("key", "salt", test_mode=False, hub_client_id="client").get_hub_token("scope")

		self.assertEqual(send.call_count, 2)

	def test_postservice_calls_time_out(self):
		with patch("bwh_payments.services.payu.live.make_post_request", return_value={"status": 1}) as post:
			LivePayUClient("key", "salt", test_mode=True).release_settlement("403993715", "8000002")

		self.assertTrue(post.call_args.kwargs.get("timeout"))
