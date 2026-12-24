"""Entry points for other apps. Nothing here checks permissions, so never whitelist these."""

import frappe
import pydantic
from frappe import _

from bwh_payments.base_class import (
	COOLING_PERIOD,
	ONBOARDING_INCOMPLETE,
	GatewayInfo,
	GatewayOption,
	LinkedAccountDetails,
	LinkedAccountSummary,
)
from bwh_payments.bwh_payments.doctype.gateway_payment_request.gateway_payment_request import (
	GatewayPaymentRequest,
	SplitAlreadySettledError,
)
from bwh_payments.bwh_payments.doctype.gateway_refund.gateway_refund import normalise_refund_status
from bwh_payments.bwh_payments.utils import (
	fresh_named_lock,
	get_available_payment_modes,
	get_gateway_settings,
	get_gateway_settings_doctypes,
	get_split_gateways,
	resolve_payment_mode,
	supports_currency,
	supports_splits,
)
from bwh_payments.currency import from_minor_units, to_minor_units, validate_transaction_currency

__all__ = [
	"COOLING_PERIOD",
	"ONBOARDING_INCOMPLETE",
	"GatewayInfo",
	"GatewayOption",
	"SplitAlreadySettledError",
	"confirm_embedded_payment",
	"create_payment",
	"from_minor_units",
	"get_gateway_options",
	"get_gateways",
	"get_linked_account",
	"get_linked_account_summary",
	"get_payment_gateways",
	"get_split_gateways",
	"record_external_payment",
	"record_external_refund",
	"refund",
	"resolve_payment_mode",
	"submit_linked_account",
	"supports_splits",
	"sync_linked_account",
	"sync_refunds",
	"to_minor_units",
	"validate_currency",
]

get_payment_gateways = get_available_payment_modes


CHECKOUT_MODES = {"redirect": "Redirect", "embedded": "Embedded"}


def create_payment(
	ref_doctype: str,
	ref_docname: str,
	amount: float,
	currency: str,
	gateway: str,
	checkout: str = "redirect",
	splits: list[dict] | None = None,
	**fields,
) -> GatewayPaymentRequest:
	"""Send the shopper to the returned request's `order_url`. The referenced document's
	`on_payment_authorized(status)` runs once the payment is Paid.

	With `redirect_to` (a path on this site), the gateway returns the shopper through
	`checkout.return_from_gateway`, which confirms the payment before redirecting there.
	A `description` is shown at the checkout by gateways that support one.

	With `checkout="embedded"`, a gateway that can check out inside the caller's page does so: the
	request's `checkout` is then "Embedded", `get_embedded_checkout()` gives the page its script and
	options, and `confirm_embedded_payment` takes what the script hands back. Any other gateway
	falls back to a redirect.

	`splits` pays shares to Active Gateway Linked Accounts: `{"linked_account", "amount", "hold_days"}`,
	amounts in major units, held for `hold_days` after the payment.
	"""
	if checkout not in CHECKOUT_MODES:
		frappe.throw(_("Checkout must be one of {0}").format(", ".join(CHECKOUT_MODES)))
	# The insert skips permissions, so user input must not reach status or the ledger.
	allowed = ("company", "redirect_to", "description")
	if blocked := [field for field in fields if field not in allowed and not field.startswith("customer_")]:
		frappe.throw(_("create_payment cannot set {0}").format(", ".join(sorted(blocked))))

	return frappe.get_doc(
		{
			"doctype": "Gateway Payment Request",
			"ref_doctype": ref_doctype,
			"ref_docname": ref_docname,
			"amount": amount,
			"currency_code": currency,
			"gateway": gateway,
			"checkout": CHECKOUT_MODES[checkout],
			# Only these keys, so a caller cannot set a split's status or ledger.
			"splits": [
				{
					"linked_account": split["linked_account"],
					"amount": split["amount"],
					"hold_days": split.get("hold_days", 0),
				}
				for split in splits or []
			],
			**fields,
		}
	).insert(ignore_permissions=True)


def confirm_embedded_payment(payment_request: str, payload: dict) -> str:
	"""Verify what the embedded checkout handed the page, and return the request's status."""
	return frappe.get_doc("Gateway Payment Request", payment_request).confirm_embedded_payment(payload)


def get_gateway_options(currency: str | None = None) -> list[GatewayOption]:
	"""Enabled gateways, with logos, that can take `currency` (every enabled one when None)."""
	options = []
	for gateway in get_available_payment_modes():
		settings = get_gateway_settings(gateway)
		if currency and not supports_currency(settings, currency):
			continue
		options.append(
			GatewayOption(
				name=gateway,
				title=gateway,
				logo=settings.logo,
				logo_dark=settings.logo_dark or settings.logo,
				terms_url=settings.terms_url,
				privacy_url=settings.privacy_url,
			)
		)
	return options


def get_gateways() -> list[GatewayInfo]:
	"""Every gateway installed on the site, enabled or not, described for a settings screen."""
	gateways = []
	for doctype in get_gateway_settings_doctypes():
		settings = frappe.get_cached_doc(doctype)
		gateways.append(
			GatewayInfo(
				name=settings.get_gateway_name(),
				settings_doctype=doctype,
				description=settings.description,
				docs_url=settings.docs_url,
				reusable_checkout=settings.reusable_checkout,
				logo=settings.logo,
				logo_dark=settings.logo_dark or settings.logo,
			)
		)
	return sorted(gateways, key=lambda gateway: gateway.name.casefold())


def validate_currency(gateway: str, currency: str):
	"""Throw unless `gateway` can charge in `currency`, before any checkout is opened."""
	validate_transaction_currency(currency)
	if not supports_currency(get_gateway_settings(gateway), currency):
		frappe.throw(_("{0} cannot take payments in {1}").format(frappe.bold(gateway), frappe.bold(currency)))


def refund(payment_request: str, amount: float | None = None, reference: str | None = None):
	"""Refund `amount` (the whole remaining balance when None) and return the Gateway Refund.

	`reference` is the caller's own id for the refund; `on_refund_update(refund)` on the referenced
	document hears each status change, so it can find its record by `refund.reference`.
	"""
	return frappe.get_doc("Gateway Payment Request", payment_request).create_refund(
		amount, reference=reference
	)


def sync_refunds(payment_request: str):
	frappe.get_doc("Gateway Payment Request", payment_request).update_pending_refunds()


def record_external_payment(
	ref_doctype: str,
	ref_docname: str,
	amount: float,
	currency: str,
	gateway: str,
	status: str,
	order_ref: str,
	transaction_ref: str | None = None,
) -> GatewayPaymentRequest:
	"""Record a payment taken outside this app, e.g. when importing from another payments app.

	No checkout is opened and the referenced document is not settled again. Idempotent on `order_ref`.
	"""
	if name := frappe.db.get_value("Gateway Payment Request", {"order_ref": order_ref}, "name"):
		return frappe.get_doc("Gateway Payment Request", name)

	return frappe.get_doc(
		{
			"doctype": "Gateway Payment Request",
			"ref_doctype": ref_doctype,
			"ref_docname": ref_docname,
			"amount": amount,
			"currency_code": currency,
			"gateway": gateway,
			"status": status,
			"order_ref": order_ref,
			"gateway_transaction_ref": transaction_ref,
		}
	).insert(ignore_permissions=True)


def record_external_refund(
	payment_request: str, refund_id: str, status: str, amount: float, reference: str | None = None
):
	"""Record a refund settled outside this app. Idempotent on `refund_id`; no callback runs."""
	if name := frappe.db.get_value("Gateway Refund", {"refund_id": refund_id}, "name"):
		return frappe.get_doc("Gateway Refund", name)

	gateway_refund = frappe.get_doc(
		{
			"doctype": "Gateway Refund",
			"payment_request": payment_request,
			"refund_id": refund_id,
			"status": normalise_refund_status(status),
			"amount": amount,
			"reference": reference,
		}
	)
	gateway_refund.flags.imported = True
	return gateway_refund.insert(ignore_permissions=True)


def get_linked_account(gateway: str, ref_doctype: str, ref_docname: str) -> str | None:
	"""The payee's Active account on `gateway`, else its newest one that is not Suspended. Only an Active one
	receives money."""
	accounts = frappe.get_all(
		"Gateway Linked Account",
		filters={
			"gateway": gateway,
			"ref_doctype": ref_doctype,
			"ref_docname": ref_docname,
			"status": ["!=", "Suspended"],
		},
		fields=["name", "status"],
		order_by="creation desc",
	)
	for account in accounts:
		if account.status == "Active":
			return account.name
	return accounts[0].name if accounts else None


def submit_linked_account(gateway: str, ref_doctype: str, ref_docname: str, details: dict):
	"""Onboard the payee on `gateway`, or resume an onboarding that stopped, and return its account.

	`details` (`LinkedAccountDetails`) go to the gateway. The account keeps the bank's name and the last
	four digits of its number; nothing else is stored, and nothing is logged.
	"""
	invalid = []
	try:
		details = LinkedAccountDetails.model_validate(details)
	except pydantic.ValidationError as error:
		invalid = sorted({".".join(str(part) for part in item["loc"]) for item in error.errors()})
	# Thrown outside the except block: pydantic's message repeats the values, PAN and bank details included.
	if invalid:
		frappe.throw(_("Invalid payee details: {0}").format(", ".join(invalid)))

	# Two submits at once would each create a child merchant.
	with fresh_named_lock(f"bwh_linked_account:{gateway}:{ref_doctype}:{ref_docname}"):
		if name := get_linked_account(gateway, ref_doctype, ref_docname):
			account = frappe.get_doc("Gateway Linked Account", name)
			onboarded = account.gateway_status != ONBOARDING_INCOMPLETE
		else:
			onboarded = False
			account = frappe.get_doc(
				{
					"doctype": "Gateway Linked Account",
					"gateway": gateway,
					"ref_doctype": ref_doctype,
					"ref_docname": ref_docname,
				}
			).insert(ignore_permissions=True)
			# Committed before the gateway call, so the ids each onboarding step returns have a row to land on.
			frappe.db.commit()  # nosemgrep: frappe-manual-commit

		try:
			get_gateway_settings(gateway).submit_linked_account(account, details)
		except Exception:
			# An account that onboarded before keeps its status: only this change to it failed.
			if not onboarded:
				account.db_set("gateway_status", ONBOARDING_INCOMPLETE)
				frappe.db.commit()  # nosemgrep: frappe-manual-commit
			raise
		if not onboarded:
			# A gateway with no status text of its own would leave the mark in place.
			account.db_set("gateway_status", None)
		account.save_bank_account(details.bank_name, details.bank_account_number)
	account.reload()
	account.update_from_gateway()
	return account


def sync_linked_account(linked_account: str):
	account = frappe.get_doc("Gateway Linked Account", linked_account)
	account.update_from_gateway()
	return account


def get_linked_account_summary(linked_account: str) -> LinkedAccountSummary | None:
	"""What the gateway holds about the payee. Read each time, never stored here."""
	account = frappe.get_doc("Gateway Linked Account", linked_account)
	return get_gateway_settings(account.gateway).get_linked_account_summary(account)
