import re
from collections.abc import Iterator
from typing import NoReturn

import frappe
from frappe import _
from frappe.integrations.utils import (
	create_request_log,
	make_get_request,
	make_patch_request,
	make_post_request,
)
from frappe.utils import get_request_session
from requests import RequestException

from bwh_payments.services import GatewayModel, GatewayRefusedError, GatewayUnavailableError
from bwh_payments.services.razorpay.base import (
	BaseRazorpayClient,
	RazorpayAccount,
	RazorpayEntity,
	RazorpayOrder,
	RazorpayPayment,
	RazorpayPaymentDetails,
	RazorpayPaymentLink,
	RazorpayProduct,
	RazorpayRefund,
	RazorpayTransfer,
)

RAZORPAY_BASE_URL = "https://api.razorpay.com/v1"
RAZORPAY_ACCOUNTS_URL = "https://api.razorpay.com/v2/accounts"
RAZORPAY_HEADERS = {"accept": "application/json", "Content-Type": "application/json"}
SETTINGS_DOCTYPE = "Razorpay Gateway Settings"
TIMEOUT_SECONDS = 30
REFUND_IDEMPOTENCY_HEADER = "X-Refund-Idempotency"
# 408: the request timed out, Razorpay may still make the refund.
# 409: a request with the same idempotency key is still in progress.
TRANSIENT_STATUS_CODES = (408, 409, 429)
# Shorter values, such as a country code, identify nobody and would blank out half of an error message.
SECRET_LENGTH = 4


class LiveRazorpayClient(BaseRazorpayClient):
	def __init__(self, key_id: str, key_secret: str):
		self.auth = (key_id, key_secret)

	def create_payment_link(self, payload: dict) -> RazorpayPaymentLink:
		return RazorpayPaymentLink.model_validate(self.post("/payment_links", payload))

	def get_payment_link(self, link_id: str) -> RazorpayPaymentLink:
		return RazorpayPaymentLink.model_validate(self.get(f"/payment_links/{link_id}"))

	def cancel_payment_link(self, link_id: str) -> RazorpayPaymentLink:
		return RazorpayPaymentLink.model_validate(self.post(f"/payment_links/{link_id}/cancel", {}))

	def create_order(self, payload: dict) -> RazorpayOrder:
		return RazorpayOrder.model_validate(self.post("/orders", payload))

	def get_order(self, order_id: str) -> RazorpayOrder:
		return RazorpayOrder.model_validate(self.get(f"/orders/{order_id}"))

	def get_order_payments(self, order_id: str) -> list[RazorpayPayment]:
		items = self.get(f"/orders/{order_id}/payments").get("items") or []
		return [RazorpayPayment(payment_id=item["id"], status=item.get("status")) for item in items]

	def get_payment(self, payment_id: str) -> RazorpayPaymentDetails:
		return RazorpayPaymentDetails.model_validate(self.get(f"/payments/{payment_id}"))

	def create_refund(
		self, payment_id: str, amount: int, idempotency_key: str | None = None
	) -> RazorpayRefund:
		headers = {REFUND_IDEMPOTENCY_HEADER: idempotency_key} if idempotency_key else {}
		return RazorpayRefund.model_validate(
			self.post(f"/payments/{payment_id}/refund", {"amount": amount}, headers)
		)

	def get_refund(self, refund_id: str) -> RazorpayRefund:
		return RazorpayRefund.model_validate(self.get(f"/refunds/{refund_id}"))

	def get_order_transfers(self, order_id: str) -> list[RazorpayTransfer]:
		order = self.get(f"/orders/{order_id}?expand[]=transfers")
		items = (order.get("transfers") or {}).get("items") or []
		return [RazorpayTransfer.model_validate(item) for item in items]

	def release_transfer(self, transfer_id: str) -> RazorpayTransfer:
		return RazorpayTransfer.model_validate(
			self.send(make_patch_request, f"/transfers/{transfer_id}", {"on_hold": False})
		)

	def reverse_transfer(self, transfer_id: str, amount: int) -> None:
		self.post(f"/transfers/{transfer_id}/reversals", {"amount": amount})

	def create_account(self, payload: dict) -> RazorpayEntity:
		return read_onboarding_answer(RazorpayEntity, self.onboard("POST", "", payload))

	def update_account(self, account_id: str, payload: dict) -> None:
		self.onboard("PATCH", f"/{account_id}", payload)

	def get_account(self, account_id: str) -> RazorpayAccount:
		return read_onboarding_answer(RazorpayAccount, self.onboard("GET", f"/{account_id}"))

	def create_stakeholder(self, account_id: str, payload: dict) -> RazorpayEntity:
		return read_onboarding_answer(
			RazorpayEntity, self.onboard("POST", f"/{account_id}/stakeholders", payload)
		)

	def update_stakeholder(self, account_id: str, stakeholder_id: str, payload: dict) -> None:
		self.onboard("PATCH", f"/{account_id}/stakeholders/{stakeholder_id}", payload)

	def request_route_product(self, account_id: str) -> RazorpayProduct:
		payload = {"product_name": "route", "tnc_accepted": True}
		return read_onboarding_answer(
			RazorpayProduct, self.onboard("POST", f"/{account_id}/products", payload)
		)

	def update_route_product(self, account_id: str, product_id: str, settlements: dict) -> None:
		payload = {"settlements": settlements, "tnc_accepted": True}
		self.onboard("PATCH", f"/{account_id}/products/{product_id}/", payload)

	def get_route_product(self, account_id: str, product_id: str) -> RazorpayProduct:
		return read_onboarding_answer(
			RazorpayProduct, self.onboard("GET", f"/{account_id}/products/{product_id}/")
		)

	def onboard(self, method: str, path: str, payload: dict | None = None) -> dict:
		"""An accounts call. Not make_request: on a failure it logs a traceback whose variables hold the
		payee's PAN and bank details."""
		url = f"{RAZORPAY_ACCOUNTS_URL}{path}"
		body = failure = None
		try:
			response = get_request_session().request(
				method, url, auth=self.auth, json=payload, headers=RAZORPAY_HEADERS, timeout=TIMEOUT_SECONDS
			)
			response.raise_for_status()
			body = response.json()
		except Exception as exception:
			failure = (blank_out(read_razorpay_error(exception), payload), get_error_class(exception))
		# Raised outside the except, so the error carries no exception that holds the request.
		if failure:
			reason, error_class = failure
			log_request(url, error=reason or _("unknown error"))
			frappe.throw(
				_("Razorpay rejected the request: {0}").format(reason or _("unknown error")), exc=error_class
			)
		log_request(url, output=summarise_razorpay_entity(body))
		return body

	def post(self, endpoint: str, payload: dict, headers: dict | None = None) -> dict:
		return self.send(make_post_request, endpoint, payload, headers)

	def send(self, make_request, endpoint: str, payload: dict, headers: dict | None = None) -> dict:
		url = f"{RAZORPAY_BASE_URL}{endpoint}"
		try:
			response = make_request(
				url,
				auth=self.auth,
				json=payload,
				headers={**RAZORPAY_HEADERS, **(headers or {})},
				timeout=TIMEOUT_SECONDS,
			)
		except Exception as exception:
			throw_request_error(url, exception)
		return read_response(url, response)

	def get(self, endpoint: str) -> dict:
		url = f"{RAZORPAY_BASE_URL}{endpoint}"
		try:
			response = make_get_request(
				url, auth=self.auth, headers=RAZORPAY_HEADERS, timeout=TIMEOUT_SECONDS
			)
		except Exception as exception:
			throw_request_error(url, exception)
		return read_response(url, response)


def read_onboarding_answer[Model: GatewayModel](model: type[Model], answer: dict) -> Model:
	"""Only the fields we read: a parse error repeats its input, and the rest of the answer holds the PAN."""
	return model.model_validate({name: answer[name] for name in model.model_fields if name in answer})


def blank_out(message: str | None, payload: dict | None) -> str | None:
	"""Razorpay's reason helps the payee fix their details, but it may quote them."""
	secrets = sorted(set(get_text_values(payload)), key=len, reverse=True)
	for secret in secrets:
		message = message and re.sub(re.escape(secret), "***", message, flags=re.IGNORECASE)
	return message


def get_text_values(value) -> Iterator[str]:
	if isinstance(value, dict):
		for item in value.values():
			yield from get_text_values(item)
	elif isinstance(value, str) and len(value) >= SECRET_LENGTH:
		yield value


def throw_request_error(url: str, exception: Exception) -> NoReturn:
	description = read_razorpay_error(exception)
	log_request(url, error=description or exception)
	frappe.throw(
		_("Razorpay rejected the request: {0}").format(description or _("unknown error")),
		exc=get_error_class(exception),
	)


def get_error_class(exception: Exception) -> type[frappe.ValidationError]:
	"""Only a 4xx is Razorpay's own no. No answer, a server error, a rate limit, or the same refund still
	in progress is unavailable: a retry may work."""
	response = getattr(exception, "response", None)
	if response is None:
		return GatewayUnavailableError if isinstance(exception, RequestException) else frappe.ValidationError
	if 400 <= response.status_code < 500 and response.status_code not in TRANSIENT_STATUS_CODES:
		return GatewayRefusedError
	return GatewayUnavailableError


def read_response(url: str, response) -> dict:
	if not isinstance(response, dict):
		log_request(url, error="Razorpay returned a non-JSON body")
		frappe.throw(_("Razorpay returned an unreadable response"))

	if error := response.get("error"):
		log_request(url, error=error.get("description") or error.get("code"))
		frappe.throw(
			_("Razorpay rejected the request: {0}").format(error.get("description")), GatewayRefusedError
		)

	log_request(url, output=summarise_razorpay_entity(response))
	return response


def log_request(url: str, output=None, error=None):
	# The payload carries the API key and shopper details, so only the endpoint is logged.
	create_request_log(
		{"endpoint": url},
		service_name="Razorpay",
		is_remote_request=True,
		reference_doctype=SETTINGS_DOCTYPE,
		reference_docname=SETTINGS_DOCTYPE,
		output=output,
		error=error,
		status="Failed" if error else "Completed",
	)


def summarise_razorpay_entity(response: dict) -> dict:
	return {"id": response.get("id"), "status": response.get("status")}


def read_razorpay_error(exception: Exception) -> str | None:
	response = getattr(exception, "response", None)
	if response is None:
		return None
	try:
		body = response.json()
	except ValueError:
		return None
	return ((body or {}).get("error") or {}).get("description")
