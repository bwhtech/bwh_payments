"""Test helpers for apps that take payments through bwh_payments.

They drive an in-memory gateway, so a consumer's tests exercise the real payment request, refund and
webhook code without naming a provider or touching the network. Refunds and webhook logs commit:
wrap the test class in `without_commits()`, or call `remove_test_gateway()` after the class rollback.
"""

import atexit
import json
from contextlib import contextmanager
from functools import cache

import frappe
from frappe.query_builder import Field
from frappe.utils.data import flt
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from bwh_payments.bwh_payments import webhook
from bwh_payments.bwh_payments.utils import run_as_administrator
from bwh_payments.currency import to_minor_units
from bwh_payments.services.payu import stub as payu_stub
from bwh_payments.services.payu.stub import StubPayUClient
from bwh_payments.services.razorpay.stub import (  # nosemgrep: frappe-monkey-patching-not-allowed
	StubRazorpayClient,
	build_refund_event,
	sign_payload,
)

TEST_GATEWAY = "Test Gateway"
SETTINGS = "Razorpay Gateway Settings"
SPLIT_TEST_GATEWAY = "Test Split Gateway"
SPLIT_SETTINGS = "PayU Gateway Settings"
PAYU_REFUND_STATUSES = {"Processed": "SUCCESS", "Failed": "failure"}
WEBHOOK_SECRET = "bwh_payments_test_webhook_secret"
REFUND_STATUSES = {"Pending": "pending", "Processed": "processed", "Failed": "failed"}


@contextmanager
def without_commits():
	"""Turn commits into no-ops, so the test's own rollback also undoes refunds and webhook logs.

	Leave it before the class rollback runs: inside it, rollback is a no-op too.
	"""
	frappe.db._disable_transaction_control += 1
	try:
		yield
	finally:
		frappe.db._disable_transaction_control -= 1


def reset():
	"""Forget every payment and refund the in-memory gateway holds. Call in `setUp`."""
	StubRazorpayClient.reset()
	StubPayUClient.reset()


def configure_test_gateway(name: str = TEST_GATEWAY) -> str:
	"""An enabled Payment Gateway Profile on the in-memory gateway. Returns its name.

	The site's own Razorpay settings come back when the test process exits.
	"""
	return configure_gateway(
		name,
		SETTINGS,
		{
			"key_id": "rzp_test_bwh_payments",
			"key_secret": "rzp_test_bwh_payments_secret",
			"webhook_secret": WEBHOOK_SECRET,
			"currency": "INR",
			"success_url": "/",
		},
	)


def configure_split_test_gateway(name: str = SPLIT_TEST_GATEWAY) -> str:
	"""An enabled Payment Gateway Profile on an in-memory gateway that splits INR payments.

	The site's own PayU settings come back when the test process exits.
	"""
	return configure_gateway(
		name,
		SPLIT_SETTINGS,
		{
			"enabled": 1,
			"test_mode": 1,
			"enable_splits": 1,
			"merchant_key": "bwh_payments_test_key",
			"merchant_salt": "bwh_payments_test_salt",
			"success_url": "/",
			"failure_url": "/",
		},
	)


def configure_gateway(name: str, settings_doctype: str, values: dict) -> str:
	keep_site_settings(settings_doctype)
	settings = frappe.get_single(settings_doctype)
	settings.update(values)
	settings.save(ignore_permissions=True)
	if not frappe.db.exists("Payment Gateway Profile", name):
		frappe.get_doc(
			{
				"doctype": "Payment Gateway Profile",
				"name": name,
				"gateway_settings": settings_doctype,
				"enabled": 1,
			}
		).insert(ignore_permissions=True)
	return name


def create_test_linked_account(
	ref_doctype: str, ref_docname: str, gateway: str = SPLIT_TEST_GATEWAY, status: str = "Active"
) -> str:
	"""A payee account on the split gateway, as if onboarded and linked. Returns its name."""
	account = frappe.get_doc(
		{
			"doctype": "Gateway Linked Account",
			"gateway": gateway,
			"ref_doctype": ref_doctype,
			"ref_docname": ref_docname,
			"status": status,
			"account_id": f"child_{frappe.generate_hash(length=10)}",
			"gateway_reference": {"mid": frappe.generate_hash(length=8)},
		}
	)
	account.flags.ignore_permissions = True
	return account.insert().name


@cache
def keep_site_settings(settings_doctype: str):
	atexit.register(
		restore_site_settings, frappe.local.site, settings_doctype, get_settings_rows(settings_doctype)
	)


def get_settings_rows(settings_doctype: str) -> dict:
	return {
		name: frappe.qb.from_(name).select("*").where(Field("doctype") == settings_doctype).run(as_dict=True)
		for name in ("Singles", "__Auth")
	}


def restore_site_settings(site: str, settings_doctype: str, rows: dict):
	frappe.init(site)
	frappe.connect()
	try:
		for name, table_rows in rows.items():
			frappe.qb.from_(name).delete().where(Field("doctype") == settings_doctype).run()
			if table_rows:
				frappe.qb.into(name).columns(*table_rows[0]).insert(
					*(tuple(row.values()) for row in table_rows)
				).run()
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		frappe.clear_document_cache(settings_doctype)
	finally:
		frappe.destroy()


def remove_test_gateway(name: str = TEST_GATEWAY):
	requests = frappe.get_all("Gateway Payment Request", filters={"gateway": name}, pluck="name")
	if requests:
		frappe.db.delete("Gateway Refund", {"payment_request": ["in", requests]})
		frappe.db.delete("Gateway Payment Split", {"parent": ["in", requests]})
		frappe.db.delete("Gateway Payment Request", {"name": ["in", requests]})
	frappe.db.delete("Gateway Linked Account", {"gateway": name})
	frappe.db.delete("Integration Request", {"integration_request_service": f"{name} Webhook"})
	frappe.delete_doc(
		"Payment Gateway Profile", name, ignore_missing=True, ignore_permissions=True, force=True
	)


def pay(payment_request: str):
	"""The shopper pays, and the payment is confirmed as it would be on their return.

	On the split gateway its splits are then confirmed, as the job queued on payment would.
	"""
	doc = frappe.get_doc("Gateway Payment Request", payment_request)
	if is_split_gateway(doc.gateway):
		fields = doc.get_gateway_settings().build_checkout_form(doc)[1]
		StubPayUClient.pay(doc.order_ref, json.loads(fields.get("splitRequest") or "null"))
	else:
		StubRazorpayClient.pay(doc.order_ref)
	with run_as_administrator():
		doc.sync_status()
		if doc.splits:
			doc.update_splits()


def is_split_gateway(gateway: str) -> bool:
	return frappe.db.get_value("Payment Gateway Profile", gateway, "gateway_settings") == SPLIT_SETTINGS


def set_next_refund_status(status: str):
	"""How the gateway answers the next refund: "Pending", "Processed" or "Failed" (refused).

	The split gateway always answers Pending, so only "Failed" changes it.
	"""
	StubRazorpayClient.next_refund_status = REFUND_STATUSES[status]
	if status == "Failed":
		StubPayUClient.refuse_next_refund()


def set_refund_status(refund: str, status: str):
	"""The gateway now reports this refund as "Processed" or "Failed", for `api.sync_refunds` to read."""
	refund_id, payment_request = frappe.db.get_value(
		"Gateway Refund", refund, ["refund_id", "payment_request"]
	)
	if is_split_gateway(frappe.db.get_value("Gateway Payment Request", payment_request, "gateway")):
		StubPayUClient.set_refund_status(refund_id, PAYU_REFUND_STATUSES[status])
	else:
		StubRazorpayClient.set_refund_status(refund_id, REFUND_STATUSES[status])


def send_refund_webhook(refund: str, status: str):
	"""The gateway reports a refund raised through this app as "Processed" or "Failed"."""
	gateway_refund = frappe.get_doc("Gateway Refund", refund)
	payment_request = frappe.get_doc("Gateway Payment Request", gateway_refund.payment_request)
	if is_split_gateway(payment_request.gateway):
		StubPayUClient.set_refund_status(gateway_refund.refund_id, PAYU_REFUND_STATUSES[status])
		post_webhook(payment_request.gateway, payu_stub.build_refund_event(gateway_refund.refund_id), {})
		return
	post_refund_event(
		payment_request,
		gateway_refund.refund_id,
		REFUND_STATUSES[status],
		gateway_refund.amount,
	)


def send_external_refund_webhook(payment_request: str, amount: float, status: str = "Processed") -> str:
	"""The gateway reports a refund raised outside this app, e.g. from its dashboard. Returns its id."""
	doc = frappe.get_doc("Gateway Payment Request", payment_request)
	if is_split_gateway(doc.gateway):
		refund_id = payu_stub.new_request_id()
		StubPayUClient.add_refund(
			refund_id, PAYU_REFUND_STATUSES[status], doc.gateway_transaction_ref, f"{flt(amount):.2f}"
		)
		post_webhook(doc.gateway, payu_stub.build_refund_event(refund_id), {})
		return refund_id
	refund_id = f"rfnd_{frappe.generate_hash(length=12)}"
	post_refund_event(doc, refund_id, REFUND_STATUSES[status], amount)
	return refund_id


def post_refund_event(payment_request, refund_id: str, status: str, amount: float):
	payload = build_refund_event(
		refund_id,
		payment_request.gateway_transaction_ref,
		status,
		to_minor_units(amount, payment_request.currency_code),
		payment_request.currency_code,
	)
	post_webhook(
		payment_request.gateway,
		payload,
		{
			"X-Razorpay-Signature": sign_payload(payload, WEBHOOK_SECRET),
			"X-Razorpay-Event-Id": f"evt_{frappe.generate_hash(length=12)}",
		},
	)


def post_webhook(gateway: str, payload: bytes, headers: dict):
	original_request = getattr(frappe.local, "request", None)
	original_response = getattr(frappe.local, "response", None)
	builder = EnvironBuilder(
		method="POST", path="/api/method/bwh_payments.bwh_payments.webhook.handle", data=payload
	)
	builder.headers.extend({"Content-Type": "application/json", **headers})
	environ = builder.get_environ()
	environ["QUERY_STRING"] = f"gateway={gateway}"
	try:
		frappe.local.request = Request(environ)
		frappe.local.request_ip = "127.0.0.1"
		frappe.local.response = frappe._dict()
		webhook.handle()
		if frappe.local.response.get("http_status_code"):
			raise AssertionError(f"The test webhook was rejected: {frappe.local.response}")
	finally:
		frappe.local.request = original_request
		frappe.local.response = original_response
