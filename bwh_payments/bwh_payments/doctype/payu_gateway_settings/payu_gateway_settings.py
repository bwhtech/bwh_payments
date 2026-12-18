# Copyright (c) 2026, Build With Hussain and contributors
# For license information, please see license.txt

import hmac
import json
from html import escape
from urllib.parse import parse_qsl

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.rate_limiter import rate_limit
from frappe.utils import get_url
from frappe.utils.data import flt
from werkzeug.wrappers import Response

from bwh_payments.base_class import (
	BusinessType,
	CheckoutSession,
	LinkedAccountDetails,
	LinkedAccountState,
	PaymentGatewayBase,
	RefundResult,
	SplitTransfer,
	WebhookEvent,
)
from bwh_payments.bwh_payments.utils import add_reference_id, supports_currency
from bwh_payments.currency import (
	from_minor_units,
	get_minor_unit_exponent,
	to_minor_units,
	validate_transaction_currency,
)
from bwh_payments.services import GatewayRefusedError
from bwh_payments.services.payu.base import BasePayUClient, PayURefund, payu_hash
from bwh_payments.services.payu.live import LivePayUClient
from bwh_payments.services.payu.stub import StubPayUClient
from bwh_payments.splits import SplitRefund

SETTINGS_DOCTYPE = "PayU Gateway Settings"
ENDPOINT = "/api/method/bwh_payments.bwh_payments.doctype.payu_gateway_settings.payu_gateway_settings"
PAYU_TEST_CHECKOUT_URL = "https://test.payu.in/_payment"
PAYU_LIVE_CHECKOUT_URL = "https://secure.payu.in/_payment"
PAYU_SUPPORTED_CURRENCIES = ("INR",)
PAYU_CAPTURED_STATUS = "captured"

# Keyed on `unmappedstatus`. Everything else stays Pending: failed, bounced and dropped included, because
# the shopper can retry on the same txnid and a request that left Pending ignores the later capture.
PAYU_STATUS_MAP = {
	"captured": "Paid",
	"usercancelled": "Cancelled",
	"autorefund": "Not Paid",
}
PAYU_BUSINESS_ENTITY_IDS = {
	BusinessType.INDIVIDUAL: 14,
	BusinessType.PROPRIETORSHIP: 2,
	BusinessType.PARTNERSHIP: 3,
	BusinessType.PRIVATE_LIMITED: 4,
	BusinessType.PUBLIC_LIMITED: 5,
	BusinessType.LLP: 6,
	BusinessType.TRUST: 7,
	BusinessType.SOCIETY: 8,
	BusinessType.EDUCATION: 13,
	BusinessType.NGO: 15,
}
# `get_split_info`'s `splitStatus`; anything else leaves the splits Pending.
PAYU_SPLIT_STATUS_MAP = {"success": "Held", "failed": "Failed"}
# To `gateway_refund.REFUND_STATUS_MAP` values; anything else is pending.
PAYU_REFUND_STATUS_MAP = {"success": "processed", "failure": "failed", "failed": "failed"}

CHECKOUT_FORM = """<!doctype html>
<html><head><meta charset="utf-8"><title>{title}</title></head>
<body onload="document.forms[0].submit()">
<form method="post" action="{action}">{inputs}<button type="submit">{button}</button></form>
</body></html>"""


class PayUGatewaySettings(Document, PaymentGatewayBase):
	logo = "/assets/bwh_payments/images/gateways/payu.svg"
	logo_dark = "/assets/bwh_payments/images/gateways/payu-dark.svg"
	description = "Cards, UPI, netbanking and wallets. India, INR only."
	docs_url = "https://docs.payu.in/"
	# The Gateway Refund name goes as the refund token (var2), which PayU dedupes.
	idempotent_refunds = True

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		cancelled_url: DF.Data | None
		default_business_category_id: DF.Int
		default_business_sub_category_id: DF.Int
		enable_splits: DF.Check
		enabled: DF.Check
		failure_url: DF.Data | None
		hub_client_id: DF.Data | None
		hub_client_secret: DF.Password | None
		merchant_key: DF.Data
		merchant_salt: DF.Password
		parent_mid: DF.Data | None
		success_url: DF.Data | None
		test_mode: DF.Check
	# end: auto-generated types

	def get_gateway_name(self) -> str:
		return "PayU"

	def get_client(self) -> BasePayUClient:
		if frappe.in_test:
			return StubPayUClient()

		return LivePayUClient(
			self.merchant_key,
			self.get_password("merchant_salt"),
			bool(self.test_mode),
			hub_client_id=self.hub_client_id,
			hub_client_secret=self.get_password("hub_client_secret", raise_exception=False),
		)

	def supported_currencies(self) -> tuple[str, ...]:
		return PAYU_SUPPORTED_CURRENCIES

	def split_currencies(self) -> tuple[str, ...]:
		return PAYU_SUPPORTED_CURRENCIES if self.enable_splits else ()

	def create_session(
		self,
		amount: float,
		currency: str,
		reference: str | None = None,
		customer: dict | None = None,
		return_url: str | None = None,
		description: str | None = None,
	) -> CheckoutSession:
		"""PayU checkout is a form the browser posts, so no PayU call is made until `start_checkout`."""
		validate_transaction_currency(currency)
		if not supports_currency(self, currency):
			frappe.throw(_("PayU takes payments only in INR"))
		# PayU's page dead-ends without them, so refuse here rather than strand the shopper.
		customer = customer or {}
		if not (customer.get("email") and customer.get("phone")):
			frappe.throw(_("PayU needs the shopper's email and phone"))
		if not (return_url or (self.success_url and self.failure_url)):
			frappe.throw(_("Please set the Success URL and Failure URL in PayU Gateway Settings"))

		return CheckoutSession(
			session_id=frappe.generate_hash(length=20),
			redirect_url=get_url(f"{ENDPOINT}.start_checkout?request={reference}"),
			success_url=return_url or add_reference_id(self.success_url, reference),
			failure_url=return_url or add_reference_id(self.failure_url, reference),
			cancel_url=return_url or (self.cancelled_url and add_reference_id(self.cancelled_url, reference)),
		)

	def build_checkout_form(self, payment_request) -> tuple[str, dict]:
		"""The action URL and fields of the form that sends the shopper to PayU."""
		fields = {
			"key": self.merchant_key,
			"txnid": payment_request.order_ref,
			"amount": format_payu_amount(payment_request.amount, payment_request.currency_code),
			"productinfo": payment_request.name,
			"firstname": payment_request.customer_forenames or "Customer",
			"email": payment_request.customer_email or "",
			"phone": payment_request.customer_phone or "",
		}
		split_request = []
		if payment_request.splits:
			fields["api_version"] = "7"
			fields["splitRequest"] = build_split_request(payment_request)
			split_request = [fields["splitRequest"]]
		# sha512(key|txnid|amount|productinfo|firstname|email|udf1..udf5||||||salt[|splitRequest]), udfs
		# left empty.
		fields["hash"] = payu_hash(
			*(fields[name] for name in ("key", "txnid", "amount", "productinfo", "firstname", "email")),
			*[""] * 10,
			self.get_password("merchant_salt"),
			*split_request,
		)
		bounce = f"{ENDPOINT}.return_from_payu?request={payment_request.name}&outcome="
		fields["surl"] = get_url(f"{bounce}success")
		fields["furl"] = get_url(f"{bounce}failure")
		return (PAYU_TEST_CHECKOUT_URL if self.test_mode else PAYU_LIVE_CHECKOUT_URL), fields

	def get_split_transfers(self, request) -> list[SplitTransfer]:
		"""PayU holds a split until it is released, so a split PayU lists as a success is Held. Any other
		`splitStatus` leaves the splits Pending."""
		mihpayid = self.get_mihpayid(request)
		if not mihpayid:
			return []
		info = self.get_client().get_split_info(mihpayid)
		status = PAYU_SPLIT_STATUS_MAP.get(read_status(info.splitStatus))
		if not status:
			return []
		listed = {split.aggregatorSubTxnId for split in info.splits}
		return [
			SplitTransfer(split=row.name, status=status, gateway_status=info.splitStatus)
			for row in request.splits
			if row.transfer_id in listed
		]

	def get_mihpayid(self, request) -> str | None:
		return request.gateway_transaction_ref or self.get_transaction_ref(request.order_ref)

	def release_split(self, request, split) -> SplitTransfer:
		child_mid = frappe.parse_json(
			frappe.db.get_value("Gateway Linked Account", split.linked_account, "gateway_reference") or "{}"
		).get("mid")
		if not child_mid:
			frappe.throw(
				_("{0} has no PayU child MID to release split {1} to").format(
					split.linked_account, split.name
				)
			)
		mihpayid = self.get_mihpayid(request)
		if not mihpayid:
			frappe.throw(
				_("PayU has no captured payment for {0} to release split {1} from").format(
					request.name, split.name
				)
			)
		result = self.get_client().release_settlement(mihpayid, str(child_mid))
		# PayU has no un-release, so an accepted release is final.
		if str(result.status) != "1" and "already accepted" not in (result.msg or "").casefold():
			frappe.throw(_("PayU did not release split {0}: {1}").format(split.name, result.msg))
		return SplitTransfer(split=split.name, status="Settled", gateway_status="release_accepted")

	def submit_linked_account(self, account, details: LinkedAccountDetails) -> None:
		"""Create the child merchant once, then give it its bank account. The child's ids are committed at
		once, so a resubmission reuses the child. The bank step runs every time, so corrected details reach
		PayU after a failed penny drop."""
		reference = frappe.parse_json(account.gateway_reference or "{}")
		# Linked by hand from PayU's dashboard: onboarding it again would create a second child merchant.
		if "uuid" not in reference and account.account_id:
			frappe.throw(
				_("{0} was linked by hand on PayU and cannot be onboarded here").format(account.name)
			)
		client = self.get_client()
		if "uuid" not in reference:
			child = client.create_child_merchant(self.build_child_merchant(details))
			reference.update(uuid=child.uuid, mid=child.mid)
			save_gateway_reference(account, reference)
		client.update_child_bank(
			reference["uuid"],
			{
				"bank_account_number": details.bank_account_number,
				"ifsc_code": details.ifsc_code,
				"holder_name": details.beneficiary_name,
			},
		)

	def build_child_merchant(self, details: LinkedAccountDetails) -> dict:
		address = details.address
		child = {
			"product": "PayUBiz",
			"merchant_type": "aggregator",
			"aggregator_parent_mid": self.parent_mid,
			"name": details.contact_name,
			"email": details.email,
			"mobile": details.phone,
			"business_entity_id": PAYU_BUSINESS_ENTITY_IDS[details.business_type],
			"business_category_id": self.default_business_category_id,
			"business_sub_category_id": self.default_business_sub_category_id,
			"pancard_number": details.pan,
			"pancard_name": details.legal_name,
			"business_name": details.legal_name,
			"operating_address": {
				"address_line": ", ".join(line for line in (address.line1, address.line2) if line),
				"city": address.city,
				"state": address.state,
				"pincode": address.postal_code,
			},
		}
		if details.gstin:
			child["gst_number"] = details.gstin
		return child

	def get_linked_account_state(self, account) -> LinkedAccountState | None:
		reference = frappe.parse_json(account.gateway_reference or "{}")
		# Linked by hand from PayU's dashboard: PayU's onboarding API does not know it, so its status stays.
		if "uuid" not in reference:
			return None

		sub_account = self.get_client().get_sub_account(self.parent_mid, reference["mid"])
		# Missing from the listing tells nothing, so the status stays.
		if not sub_account:
			return None
		# Splits go to the pg_key, so an account without one cannot be Active.
		if sub_account.onboarding_completed and sub_account.pg_key:
			status = "Active"
		elif sub_account.rejection_reasons:
			status = "Needs Clarification"
		else:
			status = "Pending"
		return LinkedAccountState(
			status=status,
			account_id=sub_account.pg_key,
			requirements=sub_account.rejection_reasons,
		)

	def get_payment_status(self, session_id: str) -> str:
		transaction = self.get_client().verify_payment(session_id)
		return PAYU_STATUS_MAP.get(read_status(transaction.unmappedstatus), "Pending")

	def get_transaction_ref(self, session_id: str) -> str | None:
		transaction = self.get_client().verify_payment(session_id)
		if read_status(transaction.unmappedstatus) == PAYU_CAPTURED_STATUS:
			return transaction.mihpayid
		return None

	def handle_webhook(self, payload: bytes, headers: dict) -> WebhookEvent | None:
		data = read_body(payload)
		if data.get("request_id") and not data.get("hash"):
			return self.read_refund_event(str(data["request_id"]), read_refund_status(data.get("status")))
		if not (data.get("hash") or data.get("txnid")):
			return None

		txnid = data.get("txnid")
		signature = data.get("hash") or ""
		if not (txnid and signature):
			frappe.throw(_("PayU payment event without a txnid or hash"))

		# compare_digest raises TypeError on a non-ASCII str.
		if not signature.isascii() or not hmac.compare_digest(self.get_response_hash(data), signature):
			frappe.throw(_("PayU webhook hash does not match"))

		unmappedstatus = read_status(data.get("unmappedstatus"))
		return WebhookEvent(
			session_id=txnid,
			status=PAYU_STATUS_MAP.get(unmappedstatus, "Pending"),
			event_id=f"{txnid}:{data.get('mihpayid')}:{unmappedstatus}",
		)

	def get_response_hash(self, data: dict) -> str:
		"""sha512([additionalCharges|]salt|status[|splitInfo]||||||udf5..udf1|email|firstname|productinfo|amount|
		txnid|key).

		Our own key, not the posted one, so an event for another merchant fails the check.
		"""
		parts = [
			self.get_password("merchant_salt"),
			data.get("status") or "",
			*([data["splitInfo"]] if data.get("splitInfo") else []),
			*[""] * 5,
			*(data.get(f"udf{index}") or "" for index in range(5, 0, -1)),
			*(data.get(name) or "" for name in ("email", "firstname", "productinfo", "amount", "txnid")),
			self.merchant_key,
		]
		if data.get("additionalCharges"):
			parts.insert(0, data["additionalCharges"])
		return payu_hash(*parts)

	def read_refund_event(self, request_id: str, announced_status: str) -> WebhookEvent | None:
		# PayU does not sign refund webhooks, so the body only names the refund; PayU is asked for the rest.
		refund = self.get_client().get_refund(request_id)
		# Capture actions share the refund ids' sequence, so a guessed id must not read as a refund.
		if not is_refund(refund):
			return None
		status = read_refund_status(refund.status)
		# A 200 ends PayU's deliveries, so a settled refund its API does not show yet must be retried.
		if status == "pending" and announced_status != "pending":
			frappe.throw(_("PayU has not settled refund {0} yet").format(request_id))
		return WebhookEvent(
			refund_id=request_id,
			status=status,
			refund_amount=flt(refund.amt),
			transaction_ref=refund.mihpayid,
			event_id=f"{request_id}:{status}",
		)

	def list_refunds(self, session_id: str) -> list[RefundResult]:
		mihpayid = self.get_transaction_ref(session_id)
		if not mihpayid:
			return []
		return [
			RefundResult(
				refund_id=refund.request_id, status=read_refund_status(refund.status), amount=flt(refund.amt)
			)
			for refund in self.get_client().list_refunds(mihpayid)
			if is_refund(refund)
		]

	def get_refund_status(self, session_id: str, refund_id: str) -> RefundResult:
		refund = self.get_client().get_refund(refund_id)
		return RefundResult(refund_id=refund_id, status=read_refund_status(refund.status))

	def refund_payment(
		self,
		session_id: str,
		amount: float,
		currency: str | None = None,
		*,
		idempotency_key: str | None = None,
		transaction_ref: str | None = None,
		split_refunds: list[SplitRefund] | None = None,
	) -> RefundResult:
		mihpayid = transaction_ref or self.get_transaction_ref(session_id)
		if not mihpayid:
			raise GatewayRefusedError(_("PayU has no captured payment to refund"))

		currency = currency or "INR"
		# PayU dedupes refunds on the token (var2), at most 23 characters.
		refund = self.get_client().refund(
			mihpayid,
			idempotency_key or frappe.generate_hash(length=20),
			format_payu_amount(amount, currency),
			split_refunds and build_split_refund(amount, currency, split_refunds),
		)
		# Accepted means queued; the refund webhook or a sync settles it.
		return RefundResult(refund_id=refund.request_id, status="pending", amount=amount)


def save_gateway_reference(account, reference: dict):
	account.db_set("gateway_reference", json.dumps(reference))
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


def read_status(status: str | None) -> str:
	return (status or "").strip().casefold()


def is_refund(refund: PayURefund) -> bool:
	return read_status(refund.action) == "refund"


def read_refund_status(status: str | None) -> str:
	return PAYU_REFUND_STATUS_MAP.get(read_status(status), "pending")


def read_body(payload: bytes) -> dict:
	text = payload.decode()
	if text.lstrip().startswith("{"):
		data = json.loads(text)
		return data if isinstance(data, dict) else {}
	return dict(parse_qsl(text, keep_blank_values=True))


def build_split_request(payment_request) -> str:
	"""PayU's `splitRequest`. The platform's share (`aggregatorCharges`) goes on the first payee."""
	currency = payment_request.currency_code
	platform = to_minor_units(payment_request.amount, currency) - sum(
		to_minor_units(split.amount, currency) for split in payment_request.splits
	)
	split_info = {
		split.account_id: {
			"aggregatorSubTxnId": split.transfer_id,
			"aggregatorSubAmt": format_payu_amount(split.amount, currency),
			"aggregatorCharges": format_payu_amount(
				from_minor_units(platform if index == 0 else 0, currency), currency
			),
		}
		for index, split in enumerate(payment_request.splits)
	}
	return json.dumps({"type": "absolute", "splitInfo": split_info}, separators=(",", ":"))


def build_split_refund(amount: float, currency: str, split_refunds: list[SplitRefund]) -> dict:
	"""PayU's `var8`. Each `amount` is gross: the payee's part plus the platform's, so the amounts add up to
	the refund. The platform's part goes on the first payee, which carried `aggregatorCharges` at checkout,
	even when that payee gives nothing back."""
	platform = to_minor_units(amount, currency) - sum(
		split_refund.amount_minor for split_refund in split_refunds
	)
	var8 = {}
	for index, split_refund in enumerate(split_refunds):
		platform_part = platform if index == 0 else 0
		if not (split_refund.amount_minor or platform_part):
			continue
		var8[split_refund.account_id] = {
			"amount": format_payu_amount(
				from_minor_units(split_refund.amount_minor + platform_part, currency), currency
			),
			"aggregatorRefundAmount": format_payu_amount(from_minor_units(platform_part, currency), currency),
		}
	return var8


def format_payu_amount(amount: float, currency: str) -> str:
	exponent = get_minor_unit_exponent(currency)
	return f"{flt(amount, exponent):.{exponent}f}"


def get_payu_request(request: str):
	"""The request behind a guest link, refused as not found unless it is a PayU checkout."""
	gateway = frappe.db.get_value("Gateway Payment Request", request, "gateway")
	profile = gateway and frappe.db.get_value(
		"Payment Gateway Profile", gateway, ["gateway_settings", "enabled"], as_dict=True
	)
	if not (profile and profile.enabled and profile.gateway_settings == SETTINGS_DOCTYPE):
		raise frappe.DoesNotExistError(_("Payment not found"))
	return frappe.get_doc("Gateway Payment Request", request)


# nosemgrep: guest-whitelisted-method  # the shopper's browser opens it; it only renders the stored checkout
@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=60, seconds=60, ip_based=True)
def start_checkout(request: str) -> Response:
	payment_request = get_payu_request(request)
	if payment_request.status != "Pending":
		raise frappe.DoesNotExistError(_("Payment not found"))

	action, fields = frappe.get_single(SETTINGS_DOCTYPE).build_checkout_form(payment_request)
	inputs = "".join(
		f'<input type="hidden" name="{escape(name)}" value="{escape(str(value))}">'
		for name, value in fields.items()
	)
	html = CHECKOUT_FORM.format(
		title=escape(_("Redirecting to PayU")),
		action=escape(action),
		inputs=inputs,
		button=escape(_("Continue to PayU")),
	)
	# The page holds the shopper's email and phone.
	return Response(html, content_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})


# nosemgrep: guest-whitelisted-method  # PayU posts the shopper back here; it ignores the body and only redirects
@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
@rate_limit(limit=60, seconds=60, ip_based=True)
def return_from_payu(request: str, outcome: str):
	"""Send the shopper on to the stored return URL. The status is confirmed there, never from this POST."""
	payment_request = get_payu_request(request)
	location = payment_request.success_url if outcome == "success" else payment_request.failure_url
	if not location:
		raise frappe.DoesNotExistError(_("Payment not found"))

	# PayU's cross-site POST carries no Lax cookies, so Frappe saw a Guest and queued sid=Guest cookies
	# that would sign the shopper out. Dropping them keeps the shopper's own session.
	frappe.local.cookie_manager.cookies = {}
	frappe.local.response["type"] = "redirect"
	frappe.local.response["location"] = location
