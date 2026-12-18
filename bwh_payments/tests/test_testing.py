# Copyright (c) 2026, Build With Hussain and contributors
# See license.txt

from threading import Thread
from unittest.mock import patch

import frappe
from frappe.geo.doctype.currency.currency import Currency
from frappe.tests import IntegrationTestCase
from frappe.utils.data import flt

from bwh_payments import testing
from bwh_payments.api import confirm_embedded_payment, create_payment, refund, sync_refunds

# Not the default "Test Gateway": a consumer app's settings on the same site may still link to that one.
GATEWAY = "bwh_payments Helpers Gateway"


class TestConsumerTestHelpers(IntegrationTestCase):
	def setUp(self):
		testing.reset()
		self.gateway = testing.configure_test_gateway(GATEWAY)

	@classmethod
	def tearDownClass(cls):
		super().tearDownClass()
		frappe.db.rollback()
		testing.remove_test_gateway(GATEWAY)
		frappe.db.commit()

	def make_paid_payment(self):
		payment_request = create_payment("Currency", "INR", 100, "INR", self.gateway)
		testing.pay(payment_request.name)
		payment_request.reload()
		return payment_request

	def test_pay_settles_the_payment_and_tells_the_document(self):
		payment_request = create_payment("Currency", "INR", 100, "INR", self.gateway)

		with patch.object(Currency, "on_payment_authorized", create=True) as on_payment_authorized:
			testing.pay(payment_request.name)

		on_payment_authorized.assert_called_once_with("Completed")
		self.assertEqual(
			frappe.db.get_value("Gateway Payment Request", payment_request.name, "status"), "Paid"
		)

	def test_pay_records_the_payment_method_the_test_asks_for(self):
		payment_request = create_payment("Currency", "INR", 100, "INR", self.gateway)

		testing.pay(payment_request.name, payment_method="card_debit")

		self.assertEqual(
			frappe.db.get_value("Gateway Payment Request", payment_request.name, "payment_method"),
			"card_debit",
		)

	def test_an_embedded_checkout_paid_in_the_dialog_is_confirmed_by_the_request(self):
		payment_request = create_payment("Currency", "INR", 100, "INR", self.gateway, checkout="embedded")

		result = testing.complete_embedded_checkout(payment_request.name, payment_method="card_credit")

		self.assertEqual(result["razorpay_order_id"], payment_request.order_ref)
		self.assertEqual(confirm_embedded_payment(payment_request.name, result), "Paid")
		self.assertEqual(
			frappe.db.get_value("Gateway Payment Request", payment_request.name, "payment_method"),
			"card_credit",
		)

	def test_a_pending_refund_settles_when_its_webhook_arrives(self):
		payment_request = self.make_paid_payment()
		testing.set_next_refund_status("Pending")
		gateway_refund = refund(payment_request.name, 40)

		testing.send_refund_webhook(gateway_refund.name, "Processed")

		gateway_refund.reload()
		self.assertEqual(gateway_refund.status, "Processed")

	def test_a_refund_raised_outside_the_app_is_recorded(self):
		payment_request = self.make_paid_payment()

		testing.send_external_refund_webhook(payment_request.name, 25, "Processed")

		payment_request.reload()
		self.assertEqual(flt(payment_request.refund_amount), 25)

	def test_a_refund_the_gateway_refuses_raises(self):
		payment_request = self.make_paid_payment()
		testing.set_next_refund_status("Failed")

		with self.assertRaises(frappe.ValidationError):
			refund(payment_request.name, 40)

	def test_a_pending_refund_settles_when_synced_after_the_gateway_reports_it(self):
		payment_request = self.make_paid_payment()
		testing.set_next_refund_status("Pending")
		gateway_refund = refund(payment_request.name, 40)

		testing.set_refund_status(gateway_refund.name, "Processed")
		sync_refunds(payment_request.name)

		gateway_refund.reload()
		self.assertEqual(gateway_refund.status, "Processed")

	def test_without_commits_keeps_a_refund_inside_the_test_transaction(self):
		payment_request = self.make_paid_payment()

		with testing.without_commits():
			gateway_refund = refund(payment_request.name, 40)
		frappe.db.rollback()

		self.assertFalse(frappe.db.exists("Gateway Refund", gateway_refund.name))


class TestSplitTestHelpers(IntegrationTestCase):
	def setUp(self):
		self.enterContext(testing.without_commits())
		testing.reset()
		self.gateway = testing.configure_split_test_gateway()
		self.account = testing.create_test_linked_account("Currency", "INR")

	def make_split_payment(self, hold_days: int = 2):
		return create_payment(
			"Currency",
			"INR",
			1000,
			"INR",
			self.gateway,
			splits=[{"linked_account": self.account, "amount": 900, "hold_days": hold_days}],
			customer_email="asha@example.com",
			customer_phone="9876543210",
		)

	def test_pay_on_the_split_gateway_holds_the_split(self):
		payment_request = self.make_split_payment()

		testing.pay(payment_request.name)

		payment_request.reload()
		self.assertEqual((payment_request.status, payment_request.splits[0].status), ("Paid", "Held"))

	def test_a_split_refund_settles_by_webhook(self):
		payment_request = self.make_split_payment()
		testing.pay(payment_request.name)
		gateway_refund = refund(payment_request.name, 500)

		testing.send_refund_webhook(gateway_refund.name, "Processed")

		gateway_refund.reload()
		self.assertEqual(gateway_refund.status, "Processed")
		self.assertEqual(frappe.parse_json(gateway_refund.split_refunds)[0]["amount_minor"], 45000)

	def test_a_split_refund_settles_when_synced_after_the_gateway_reports_it(self):
		payment_request = self.make_split_payment()
		testing.pay(payment_request.name)
		gateway_refund = refund(payment_request.name, 500)

		testing.set_refund_status(gateway_refund.name, "Processed")
		sync_refunds(payment_request.name)

		gateway_refund.reload()
		self.assertEqual(gateway_refund.status, "Processed")

	def test_a_refund_raised_outside_the_app_is_recorded_on_the_split_gateway(self):
		payment_request = self.make_split_payment()
		testing.pay(payment_request.name)

		testing.send_external_refund_webhook(payment_request.name, 25, "Processed")

		payment_request.reload()
		self.assertEqual(flt(payment_request.refund_amount), 25)

	def test_a_refused_split_refund_raises(self):
		payment_request = self.make_split_payment()
		testing.pay(payment_request.name)
		testing.set_next_refund_status("Failed")

		with self.assertRaises(frappe.ValidationError):
			refund(payment_request.name, 500)


class TestSiteSettingsRestore(IntegrationTestCase):
	def test_the_site_payu_settings_are_restored_on_exit(self):
		settings = "PayU Gateway Settings"
		original = frappe.db.get_single_value(settings, "merchant_key")
		rows = testing.get_settings_rows(settings)
		frappe.db.set_single_value(settings, "merchant_key", "changed_by_a_test")
		# The restore runs on its own connection, which must see the change and not wait on its row lock.
		frappe.db.commit()  # nosemgrep: frappe-manual-commit

		# On its own thread, as at exit: it opens and closes its own site connection.
		restore = Thread(target=testing.restore_site_settings, args=(frappe.local.site, settings, rows))
		restore.start()
		restore.join()

		frappe.db.rollback()
		self.assertEqual(frappe.db.get_single_value(settings, "merchant_key"), original)
