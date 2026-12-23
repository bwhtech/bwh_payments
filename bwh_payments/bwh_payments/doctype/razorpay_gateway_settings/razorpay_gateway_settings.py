# Copyright (c) 2026, Build With Hussain and contributors
# For license information, please see license.txt

import hashlib
import hmac

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import validate_email_address
from frappe.utils.data import add_to_date, flt, get_datetime, now_datetime

from bwh_payments.base_class import (
	CheckoutSession,
	EmbeddedCheckout,
	LinkedAccountDetails,
	LinkedAccountState,
	LinkedAccountSummary,
	PaymentGatewayBase,
	RefundResult,
	SplitTransfer,
	WebhookEvent,
)
from bwh_payments.bwh_payments.utils import add_reference_id, get_localised_url
from bwh_payments.currency import from_minor_units, to_minor_units, validate_transaction_currency
from bwh_payments.services import GatewayRefusedError
from bwh_payments.services.razorpay.base import (
	BaseRazorpayClient,
	RazorpayPayment,
	RazorpayPaymentDetails,
	RazorpayProduct,
	RazorpayRefund,
	RazorpayTransfer,
)
from bwh_payments.services.razorpay.live import LiveRazorpayClient
from bwh_payments.services.razorpay.stub import StubRazorpayClient
from bwh_payments.splits import SplitRefund

# Unmapped states stay Pending.
RAZORPAY_LINK_STATUS_MAP = {
	"paid": "Paid",
	"created": "Pending",
	"partially_paid": "Pending",
	"expired": "Expired",
	"cancelled": "Cancelled",
}

# Razorpay `method` names that callers price by another name. Cards split by `card.type` instead.
RAZORPAY_PAYMENT_METHOD_MAP = {"cardless_emi": "emi"}
RAZORPAY_CARD_TYPES = ("credit", "debit")

RAZORPAY_AUTHORISED_STATUS = "authorized"
RAZORPAY_CANCELLED_STATUS = "cancelled"
RAZORPAY_CAPTURED_STATUS = "captured"
# A payment refunded in full reads `refunded`, and a refund resent with its key must still find it.
RAZORPAY_REFUNDABLE_PAYMENT_STATUSES = (RAZORPAY_CAPTURED_STATUS, "refunded")
RAZORPAY_PAID_EVENT = "payment_link.paid"
RAZORPAY_ORDER_EVENTS = ("order.paid", "payment.captured")
RAZORPAY_PAID_ORDER_STATUS = "paid"
RAZORPAY_REFUND_EVENTS = ("refund.created", "refund.processed", "refund.failed")
# Payments taken before Payment Links (e.g. imported from frappe/payments) are keyed on the payment id.
RAZORPAY_PAYMENT_ID_PREFIX = "pay_"
# Embedded checkouts are keyed on a Razorpay order, and pay through Standard Checkout's script.
RAZORPAY_ORDER_ID_PREFIX = "order_"
RAZORPAY_CHECKOUT_SCRIPT = "https://checkout.razorpay.com/v1/checkout.js"
RAZORPAY_ACCEPTED_REFUND_STATUSES = ("processed", "pending")
RAZORPAY_FAILED_REFUND_STATUS = "failed"

ROUTE_CURRENCIES = ("INR",)
# Razorpay refuses a transfer or a reversal under 1 INR.
ROUTE_MINIMUM_AMOUNT = 1
ROUTE_MINIMUM_PAISE = 100
# The linked account has the money. A `failed` transfer is left out: Razorpay tries it again for days.
ROUTE_TRANSFERRED_STATUSES = ("processed", "partially_reversed", "reversed")
# Every other activation status is Pending.
ROUTE_ACTIVATION_STATUS_MAP = {
	"activated": "Active",
	"needs_clarification": "Needs Clarification",
	"suspended": "Suspended",
}
# Razorpay takes no transfers to a linked account this soon after it was made.
ROUTE_COOLING_HOURS = 24
ROUTE_COOLING_STATUS = "cooling_period"
# The 4th character of a PAN names its holder's type. Razorpay takes a person's PAN on the stakeholder only.
PERSONAL_PAN_TYPE = "P"

# Title case: `dict(frappe.request.headers)` drops werkzeug's case-insensitivity.
RAZORPAY_SIGNATURE_HEADER = "X-Razorpay-Signature"
RAZORPAY_EVENT_ID_HEADER = "X-Razorpay-Event-Id"


class RazorpayGatewaySettings(Document, PaymentGatewayBase):
	logo = "/assets/bwh_payments/images/gateways/razorpay.svg"
	logo_dark = "/assets/bwh_payments/images/gateways/razorpay-dark.svg"
	description = "Cards, UPI, netbanking and wallets. India."
	docs_url = "https://dashboard.razorpay.com/app/website-app-settings/webhooks"
	terms_url = "https://razorpay.com/terms/"
	privacy_url = "https://razorpay.com/privacy-policy/"
	supports_embedded_checkout = True
	idempotent_refunds = True
	minimum_split_amount = ROUTE_MINIMUM_AMOUNT

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		cancelled_url: DF.Data | None
		currency: DF.Link | None
		enable_splits: DF.Check
		enabled: DF.Check
		failure_url: DF.Data | None
		key_id: DF.Data
		key_secret: DF.Password
		send_razorpay_notifications: DF.Check
		success_url: DF.Data | None
		test_mode: DF.Check
		treat_authorised_as_paid: DF.Check
		webhook_secret: DF.Password | None
	# end: auto-generated types

	def get_gateway_name(self) -> str:
		return "Razorpay"

	def get_client(self) -> BaseRazorpayClient:
		if frappe.in_test:
			return StubRazorpayClient()

		return LiveRazorpayClient(self.key_id, self.get_password("key_secret"))

	def create_session(
		self,
		amount: float,
		currency: str,
		reference: str | None = None,
		customer: dict | None = None,
		return_url: str | None = None,
		description: str | None = None,
		splits: list | None = None,
	) -> CheckoutSession:
		currency = currency or self.currency
		validate_transaction_currency(currency)

		notify = bool(self.send_razorpay_notifications)
		payload = {
			"amount": to_minor_units(amount, currency),
			"currency": currency.upper(),
			"reference_id": reference,
			"description": description or _("Online order payment"),
			"callback_url": return_url or self.build_success_url(reference),
			"callback_method": "get",
			# Explicit, so the account's billable SMS/email defaults do not apply.
			"notify": {"sms": notify, "email": notify},
			"reminder_enable": notify,
			"notes": {"reference_id": reference or ""},
		}
		if customer_details := get_customer_details(customer or {}):
			payload["customer"] = customer_details
		if splits:
			payload["options"] = {"order": {"transfers": build_transfers(splits, currency, reference)}}

		link = self.get_client().create_payment_link(payload)
		# A Payment Link has one callback; cancel and failure URLs are only for the storefront.
		return CheckoutSession(
			session_id=link.id,
			redirect_url=link.short_url,
			success_url=payload["callback_url"],
			cancel_url=return_url or get_localised_url(self.cancelled_url),
			failure_url=return_url or get_localised_url(self.failure_url),
		)

	def create_embedded_session(
		self,
		amount: float,
		currency: str,
		reference: str | None = None,
		customer: dict | None = None,
		description: str | None = None,
		splits: list | None = None,
	) -> EmbeddedCheckout:
		currency = (currency or self.currency).upper()
		validate_transaction_currency(currency)
		payload = {
			"amount": to_minor_units(amount, currency),
			"currency": currency,
			"receipt": reference,
			"notes": {"reference_id": reference or ""},
		}
		if splits:
			payload["transfers"] = build_transfers(splits, currency, reference)
		order = self.get_client().create_order(payload)
		return EmbeddedCheckout(
			session_id=order.id,
			script_url=RAZORPAY_CHECKOUT_SCRIPT,
			options=self.build_checkout_options(order.id, payload, description, customer or {}),
		)

	def build_checkout_options(
		self, order_id: str, order: dict, description: str | None, customer: dict
	) -> dict:
		options = {
			"key": self.key_id,
			"order_id": order_id,
			"amount": order["amount"],
			"currency": order["currency"],
			"name": frappe.get_website_settings("app_name") or _("Payment"),
			"description": description or _("Online order payment"),
		}
		# Razorpay's prefill takes the same keys as a payment link's customer.
		if prefill := get_customer_details(customer):
			options["prefill"] = prefill
		return options

	def verify_embedded_payment(self, session_id: str, payload: dict) -> str:
		payment_id = payload.get("razorpay_payment_id")
		signature = payload.get("razorpay_signature")
		if not isinstance(payment_id, str) or not isinstance(signature, str):
			frappe.throw(_("Razorpay checkout did not return a payment"))

		# Signed over our own order id, never the one the browser sends back.
		message = f"{session_id}|{payment_id}".encode()
		expected = hmac.new(self.get_password("key_secret").encode(), message, hashlib.sha256).hexdigest()
		if not signature.isascii() or not hmac.compare_digest(expected, signature):
			frappe.throw(_("Razorpay checkout signature does not match"))

		return self.get_payment_status(session_id)

	def build_success_url(self, reference: str | None) -> str:
		"""Razorpay sends `razorpay_payment_link_reference_id`; the storefront reads `reference_id`."""
		if not self.success_url:
			frappe.throw(_("Please set the Success URL in Razorpay Gateway Settings"))
		return add_reference_id(self.success_url, reference)

	def get_payment_status(self, session_id: str) -> str:
		if is_order(session_id):
			return self.get_order_status(session_id)

		payment_link = self.get_client().get_payment_link(session_id)
		link_status = (payment_link.status or "").strip().casefold()
		status = RAZORPAY_LINK_STATUS_MAP.get(link_status, "Pending")
		if status != "Pending":
			return status

		# The link does not say whether the account auto-captures, hence the opt-in switch.
		# `partially_paid` also maps to Pending, so only an open link qualifies.
		if (
			link_status == "created"
			and self.treat_authorised_as_paid
			and has_authorised_payment(payment_link.payments)
		):
			return "Paid"

		return status

	def get_order_status(self, order_id: str) -> str:
		"""An order is paid once its payment is captured. It never expires or cancels."""
		client = self.get_client()
		if (client.get_order(order_id).status or "").strip().casefold() == RAZORPAY_PAID_ORDER_STATUS:
			return "Paid"
		if self.treat_authorised_as_paid and has_authorised_payment(client.get_order_payments(order_id)):
			return "Paid"
		return "Pending"

	def handle_webhook(self, payload: bytes, headers: dict) -> WebhookEvent | None:
		webhook_secret = self.get_password("webhook_secret")
		if not webhook_secret:
			frappe.throw(_("Webhook secret is not configured in Razorpay Gateway Settings"))

		signature = headers.get(RAZORPAY_SIGNATURE_HEADER)
		if not signature:
			frappe.throw(_("Missing {0} header").format(RAZORPAY_SIGNATURE_HEADER))

		# Replay protection rests on this header; the body has no event id.
		event_id = headers.get(RAZORPAY_EVENT_ID_HEADER)
		if not event_id:
			frappe.throw(_("Missing {0} header").format(RAZORPAY_EVENT_ID_HEADER))

		# Signed over the raw bytes with the webhook secret, not `key_secret`.
		expected_signature = hmac.new(webhook_secret.encode(), payload, hashlib.sha256).hexdigest()
		# compare_digest raises TypeError on a non-ASCII str.
		if not signature.isascii() or not hmac.compare_digest(expected_signature, signature):
			frappe.throw(_("Razorpay webhook signature does not match"))

		# parse_json passes bytes through untouched.
		event = frappe.parse_json(payload.decode())
		if event.get("event") in RAZORPAY_REFUND_EVENTS:
			return read_refund_event(event, event_id)
		if event.get("event") in RAZORPAY_ORDER_EVENTS:
			return read_order_event(event, event_id)
		if event.get("event") != RAZORPAY_PAID_EVENT:
			return None

		payment_link = ((event.get("payload") or {}).get("payment_link") or {}).get("entity") or {}
		session_id = payment_link.get("id")
		status = RAZORPAY_LINK_STATUS_MAP.get(
			(payment_link.get("status") or "").strip().casefold(), "Pending"
		)
		# This event means paid, so an unreadable entity must 400 and be retried, not 200 and lost.
		if not session_id or status != "Paid":
			frappe.throw(_("Unreadable payment link entity on a {0} event").format(RAZORPAY_PAID_EVENT))

		# The link id, not the payment id: `order_ref` holds the link id.
		return WebhookEvent(session_id=session_id, status=status, event_id=event_id)

	def cancel_session(self, session_id: str) -> bool:
		# Razorpay cannot cancel an order.
		if is_order(session_id):
			return False
		try:
			link = self.get_client().cancel_payment_link(session_id)
		except frappe.ValidationError:
			return False

		return (link.status or "").strip().casefold() == RAZORPAY_CANCELLED_STATUS

	def get_refund_status(self, session_id: str, refund_id: str) -> RefundResult:
		refund = self.get_client().get_refund(refund_id)
		return RefundResult(refund_id=refund.id, status=read_refund_status(refund))

	def get_transaction_ref(self, session_id: str) -> str | None:
		payments = self.get_session_payments(session_id)
		for wanted in (RAZORPAY_CAPTURED_STATUS, RAZORPAY_AUTHORISED_STATUS):
			for payment in payments:
				if (payment.status or "").strip().casefold() == wanted:
					return payment.payment_id
		return None

	def get_payment_method(self, session_id: str, transaction_ref: str | None = None) -> str | None:
		payment_id = transaction_ref or self.find_payment_id(session_id)
		if not payment_id:
			return None
		return read_payment_method(self.get_client().get_payment(payment_id))

	def get_session_payments(self, session_id: str) -> list[RazorpayPayment]:
		client = self.get_client()
		if is_order(session_id):
			return client.get_order_payments(session_id)
		return client.get_payment_link(session_id).payments or []

	def find_refundable_payment_id(self, session_id: str) -> str:
		if session_id.startswith(RAZORPAY_PAYMENT_ID_PREFIX):
			return session_id
		return get_refundable_payment_id(self.get_session_payments(session_id))

	def find_payment_id(self, session_id: str) -> str | None:
		if session_id.startswith(RAZORPAY_PAYMENT_ID_PREFIX):
			return session_id
		return self.get_transaction_ref(session_id)

	def refund_payment(
		self,
		session_id: str,
		amount: float,
		currency: str | None = None,
		idempotency_key: str | None = None,
		transaction_ref: str | None = None,
		split_refunds: list[SplitRefund] | None = None,
	) -> RefundResult:
		payment_id = transaction_ref or self.find_refundable_payment_id(session_id)
		if not split_refunds:
			return self.send_refund(payment_id, amount, currency, idempotency_key)

		# First the payees' shares, as Razorpay refunds from our balance and they hold most of the payment.
		took_back = False
		try:
			for transfer_id, paise in self.get_missing_reversals(session_id, payment_id, split_refunds):
				self.get_client().reverse_transfer(transfer_id, paise)
				took_back = True
			return self.send_refund(payment_id, amount, currency, idempotency_key)
		except GatewayRefusedError as error:
			if not took_back:
				raise
			reason = str(error)
		# Not a refusal: failing the refund would release the rest to a payee who gave a share back for
		# nothing. It stays Pending, is sent once more, and a second refusal waits for a person.
		frappe.throw(
			_("Razorpay took back the payee's share but has not made the refund yet: {0}").format(reason)
		)

	def get_missing_reversals(
		self, session_id: str, payment_id: str, split_refunds: list[SplitRefund]
	) -> list[tuple[str, int]]:
		"""The transfers to reverse, and by how much. Razorpay has no idempotency key for reversals, so this
		counts what it already reversed, and a refund sent again reverses only what is missing."""
		transfers = self.get_transfers_by_account(session_id, payment_id)
		reversals = []
		for split_refund in split_refunds:
			transfer = transfers.get(split_refund.account_id)
			missing = split_refund.taken_minor - (transfer.amount_reversed if transfer else 0)
			# The platform carries what is too small to reverse until a later refund adds to it.
			if missing < ROUTE_MINIMUM_PAISE:
				continue
			if not transfer or not is_transferred(transfer):
				raise GatewayRefusedError(
					_(
						"Razorpay has not paid this payment's share out yet, so it cannot be taken back. Try later"
					)
				)
			reversals.append((transfer.id, missing))
		return reversals

	def send_refund(
		self, payment_id: str, amount: float, currency: str | None, idempotency_key: str | None
	) -> RefundResult:
		currency = currency or self.currency
		refund = self.get_client().create_refund(
			payment_id, to_minor_units(amount, currency), idempotency_key=idempotency_key
		)
		status = read_refund_status(refund)
		if status == RAZORPAY_FAILED_REFUND_STATUS:
			try:
				frappe.throw(_("Refund failed with status: {0}").format(refund.status), GatewayRefusedError)
			except GatewayRefusedError as error:
				# Kept so its refund.failed webhook finds this refund instead of recording a second one.
				error.refund_id = refund.id
				raise

		if refund.amount is not None:
			amount = flt(from_minor_units(refund.amount, currency))
		return RefundResult(refund_id=refund.id, status=status, amount=amount)

	def split_currencies(self) -> tuple[str, ...]:
		return ROUTE_CURRENCIES if self.enable_splits else ()

	def get_transfers_by_account(
		self, session_id: str, payment_id: str | None
	) -> dict[str, RazorpayTransfer]:
		"""The transfers made with the payment's order. An account gets at most one of them."""
		client = self.get_client()
		order_id = session_id
		if not is_order(session_id):
			order_id = payment_id and client.get_payment(payment_id).order_id
		if not order_id:
			return {}
		return {transfer.recipient: transfer for transfer in client.get_order_transfers(order_id)}

	def get_split_transfers(self, request) -> list[SplitTransfer]:
		payment_id = request.gateway_transaction_ref or self.get_transaction_ref(request.order_ref)
		transfers = self.get_transfers_by_account(request.order_ref, payment_id)
		return [
			SplitTransfer(
				split=split.name,
				# Someone may have ended the hold on Razorpay's dashboard.
				status="Settled" if transfer.on_hold is False else "Held",
				gateway_status=transfer.status,
				transfer_id=transfer.id,
			)
			for split in request.splits
			if (transfer := transfers.get(split.account_id)) and is_transferred(transfer)
		]

	def release_split(self, request, split) -> SplitTransfer:
		transfer = self.get_client().release_transfer(split.transfer_id)
		# A refund that fails after Razorpay took it leaves the payee without the share it gave back. So does
		# a reversal made on Razorpay's dashboard, so a person decides.
		short = transfer.amount_reversed - request.get_split_taken()[split.name]
		if short > 0:
			request.alert_system_managers(
				_("Split {0} was paid out short").format(split.name),
				_(
					"Razorpay took {0} {1} more back from {2} for payment request {3} than its refunds here need."
					" If nobody reversed it on purpose on Razorpay's dashboard, send the payee the difference."
				).format(
					from_minor_units(short, request.currency_code),
					request.currency_code,
					split.linked_account,
					request.name,
				),
			)
		return SplitTransfer(split=split.name, status="Settled", gateway_status="released")

	def submit_linked_account(self, account, details: LinkedAccountDetails) -> None:
		"""Each step creates its part once and updates it on a resubmission, so corrected details reach
		Razorpay. It never changes a linked account's email or business type."""
		reference = frappe.parse_json(account.gateway_reference or "{}")
		# Linked by hand from Razorpay's dashboard: onboarding it again would create a second account.
		if "account_id" not in reference and account.account_id:
			frappe.throw(
				_("{0} was linked by hand on Razorpay and cannot be onboarded here").format(account.name)
			)
		if not (details.business_category and details.business_subcategory):
			frappe.throw(_("Razorpay needs a Business Category and a Business Subcategory"))
		client = self.get_client()
		profile = build_linked_account(details)
		if "account_id" not in reference:
			reference["account_id"] = client.create_account(
				{
					"type": "route",
					"email": details.email,
					"business_type": details.business_type.value,
					**profile,
				}
			).id
			# Not the row's creation: a refused first submit can leave the row days older than the account.
			reference["account_created_at"] = str(now_datetime())
			account.save_gateway_reference(reference)
		else:
			client.update_account(reference["account_id"], profile)

		account_id = reference["account_id"]
		stakeholder = build_stakeholder(details)
		if "stakeholder_id" not in reference:
			reference["stakeholder_id"] = client.create_stakeholder(account_id, stakeholder).id
			account.save_gateway_reference(reference)
		else:
			client.update_stakeholder(account_id, reference["stakeholder_id"], stakeholder)

		if "product_id" not in reference:
			reference["product_id"] = client.request_route_product(account_id).id
			account.save_gateway_reference(reference)
		client.update_route_product(
			account_id,
			reference["product_id"],
			{
				"account_number": details.bank_account_number,
				"ifsc_code": details.ifsc_code,
				"beneficiary_name": details.beneficiary_name,
			},
		)

	def get_linked_account_state(self, account) -> LinkedAccountState | None:
		reference = frappe.parse_json(account.gateway_reference or "{}")
		# Linked by hand, or an onboarding that stopped early: there is no product to ask about.
		if "product_id" not in reference:
			return None

		product = self.get_client().get_route_product(reference["account_id"], reference["product_id"])
		status = ROUTE_ACTIVATION_STATUS_MAP.get(
			(product.activation_status or "").strip().casefold(), "Pending"
		)
		gateway_status = product.activation_status
		# The hourly sync asks again. A checkout that names the account before then would fail.
		cooled_at = add_to_date(get_datetime(reference["account_created_at"]), hours=ROUTE_COOLING_HOURS)
		if status == "Active" and cooled_at > now_datetime():
			status, gateway_status = "Pending", ROUTE_COOLING_STATUS
		return LinkedAccountState(
			status=status,
			gateway_status=gateway_status,
			account_id=reference["account_id"],
			requirements=product.requirements or [],
		)

	def get_linked_account_summary(self, account) -> LinkedAccountSummary | None:
		reference = frappe.parse_json(account.gateway_reference or "{}")
		if "product_id" not in reference:
			return None
		client = self.get_client()
		payee = client.get_account(reference["account_id"])
		product = client.get_route_product(reference["account_id"], reference["product_id"])
		return LinkedAccountSummary(
			legal_name=payee.legal_business_name,
			contact_name=payee.contact_name,
			email=payee.email,
			phone=payee.phone,
			**summarise_bank_account(product),
		)


def build_transfers(splits: list, currency: str, reference: str | None) -> list[dict]:
	"""Held with no end date: we release each one, so a pending refund can keep it back."""
	return [
		{
			"account": split.account_id,
			"amount": to_minor_units(split.amount, currency),
			"currency": currency.upper(),
			"on_hold": True,
			"notes": {"reference_id": reference or ""},
		}
		for split in splits
	]


def is_transferred(transfer: RazorpayTransfer) -> bool:
	return (transfer.status or "").strip().casefold() in ROUTE_TRANSFERRED_STATUSES


def is_personal_pan(pan: str) -> bool:
	return pan[3:4].upper() == PERSONAL_PAN_TYPE


def build_linked_account(details: LinkedAccountDetails) -> dict:
	address = details.address
	registered = {
		"street1": address.line1,
		"city": address.city,
		"state": address.state,
		"postal_code": address.postal_code,
		"country": address.country,
	}
	if address.line2:
		registered["street2"] = address.line2
	legal_info = {} if is_personal_pan(details.pan) else {"pan": details.pan}
	if details.gstin:
		legal_info["gst"] = details.gstin
	linked_account = {
		"phone": details.phone,
		"legal_business_name": details.legal_name,
		"contact_name": details.contact_name,
		"profile": {
			"category": details.business_category,
			"subcategory": details.business_subcategory,
			"addresses": {"registered": registered},
		},
	}
	if legal_info:
		linked_account["legal_info"] = legal_info
	return linked_account


def summarise_bank_account(product: RazorpayProduct) -> dict:
	"""Apart from the caller, so no traceback of its variables holds the whole account number."""
	configuration = product.active_configuration
	bank = (configuration.get("settlements") if isinstance(configuration, dict) else None) or {}
	return {
		"beneficiary_name": bank.get("beneficiary_name"),
		"ifsc_code": bank.get("ifsc_code"),
		"bank_account_last4": str(bank.get("account_number") or "")[-4:] or None,
	}


def build_stakeholder(details: LinkedAccountDetails) -> dict:
	stakeholder = {"name": details.contact_name, "email": details.email}
	if is_personal_pan(details.pan):
		stakeholder["kyc"] = {"pan": details.pan}
	return stakeholder


def read_refund_status(refund: RazorpayRefund) -> str:
	"""Only an explicit `failed` is a refusal. A missing or unknown status keeps the refund Pending."""
	status = (refund.status or "").strip().casefold()
	if status in RAZORPAY_ACCEPTED_REFUND_STATUSES or status == RAZORPAY_FAILED_REFUND_STATUS:
		return status
	return "pending"


def read_refund_event(event: dict, event_id: str) -> WebhookEvent:
	refund = ((event.get("payload") or {}).get("refund") or {}).get("entity") or {}
	currency = refund.get("currency") or "INR"
	return WebhookEvent(
		refund_id=refund.get("id"),
		status=refund.get("status") or "",
		refund_amount=from_minor_units(refund.get("amount") or 0, currency),
		transaction_ref=refund.get("payment_id"),
		event_id=event_id,
	)


def read_order_event(event: dict, event_id: str) -> WebhookEvent | None:
	"""A payment link makes its own order too, so only an order one of our requests holds is read."""
	payload = event.get("payload") or {}
	payment = (payload.get("payment") or {}).get("entity") or {}
	order_id = payment.get("order_id") or ((payload.get("order") or {}).get("entity") or {}).get("id")
	if not order_id or not frappe.db.exists("Gateway Payment Request", {"order_ref": order_id}):
		return None
	return WebhookEvent(
		session_id=order_id, status="Paid", event_id=event_id, transaction_ref=payment.get("id")
	)


def is_order(session_id: str) -> bool:
	return session_id.startswith(RAZORPAY_ORDER_ID_PREFIX)


def read_payment_method(payment: RazorpayPaymentDetails) -> str | None:
	method = (payment.method or "").strip().casefold()
	if method != "card":
		return RAZORPAY_PAYMENT_METHOD_MAP.get(method, method or None)

	card_type = ((payment.card and payment.card.type) or "").strip().casefold()
	return f"card_{card_type}" if card_type in RAZORPAY_CARD_TYPES else "card"


def get_customer_details(customer: dict) -> dict:
	"""Razorpay rejects a blank `contact` or `email`, so empty values are dropped."""
	details = {
		"name": get_customer_name(customer),
		"email": validate_email_address(customer.get("email") or "", throw=False),
		"contact": customer.get("phone"),
	}
	return {key: value for key, value in details.items() if value}


def get_customer_name(customer: dict) -> str:
	name = customer.get("name") or {}
	return " ".join(part for part in (name.get("forenames"), name.get("surname")) if part)


def has_authorised_payment(payments: list[RazorpayPayment] | None) -> bool:
	return any(
		(payment.status or "").strip().casefold() == RAZORPAY_AUTHORISED_STATUS for payment in payments or []
	)


def get_refundable_payment_id(payments: list[RazorpayPayment]) -> str:
	for payment in payments:
		if (payment.status or "").strip().casefold() in RAZORPAY_REFUNDABLE_PAYMENT_STATUSES:
			return payment.payment_id

	frappe.throw(
		_(
			"Razorpay has no captured payment for this checkout. An authorised but uncaptured payment has to be"
			" refunded from the Razorpay dashboard."
		),
		GatewayRefusedError,
	)
