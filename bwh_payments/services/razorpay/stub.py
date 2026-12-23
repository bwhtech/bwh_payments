import hashlib
import hmac
import json
from typing import ClassVar

import frappe
from frappe import _

from bwh_payments.services import GatewayRefusedError, GatewayUnavailableError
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


class StubRazorpayClient(BaseRazorpayClient):
	"""In-memory Razorpay for tests. Call reset() in setUp."""

	links: ClassVar[dict[str, RazorpayPaymentLink]] = {}
	orders: ClassVar[dict[str, RazorpayOrder]] = {}
	order_payments: ClassVar[dict[str, list[RazorpayPayment]]] = {}
	# GET /payments/{id} responses, by payment id.
	payments: ClassVar[dict[str, dict]] = {}
	# Minor units, by payment link or order.
	session_amounts: ClassVar[dict[str, int]] = {}
	created_links: ClassVar[list[dict]] = []
	created_orders: ClassVar[list[dict]] = []
	created_refunds: ClassVar[list[dict]] = []
	refunds: ClassVar[dict[str, RazorpayRefund]] = {}
	refund_keys: ClassVar[dict[str, str]] = {}
	next_refund_status: ClassVar[str] = "processed"
	# Razorpay makes the next refund, but its answer never arrives.
	lose_next_refund_answer: ClassVar[bool] = False
	# The order behind a payment link.
	link_orders: ClassVar[dict[str, str]] = {}
	# By order id.
	transfers: ClassVar[dict[str, list[RazorpayTransfer]]] = {}
	next_transfer_status: ClassVar[str] = "processed"
	created_reversals: ClassVar[list[dict]] = []
	released_transfers: ClassVar[list[str]] = []
	# Onboarding calls in order, as (step, payload).
	onboarding_calls: ClassVar[list[tuple[str, dict]]] = []
	products: ClassVar[dict[str, RazorpayProduct]] = {}
	# The next call to one of these methods fails with this error.
	failures: ClassVar[dict[str, Exception]] = {}

	@classmethod
	def reset(cls):
		cls.links = {}
		cls.orders = {}
		cls.order_payments = {}
		cls.payments = {}
		cls.session_amounts = {}
		cls.created_links = []
		cls.created_orders = []
		cls.created_refunds = []
		cls.refunds = {}
		cls.refund_keys = {}
		cls.next_refund_status = "processed"
		cls.lose_next_refund_answer = False
		cls.link_orders = {}
		cls.transfers = {}
		cls.next_transfer_status = "processed"
		cls.created_reversals = []
		cls.released_transfers = []
		cls.onboarding_calls = []
		cls.products = {}
		cls.failures = {}

	@classmethod
	def refuse_next(cls, method: str, reason: str = "Something is wrong"):
		"""Razorpay answers no to the next call of this client method, and does nothing."""
		cls.failures[method] = GatewayRefusedError(f"Razorpay rejected the request: {reason}")

	@classmethod
	def drop_next(cls, method: str):
		"""The next call of this client method never reaches Razorpay."""
		cls.failures[method] = GatewayUnavailableError("Razorpay could not be reached")

	@classmethod
	def raise_failure(cls, method: str):
		if failure := cls.failures.pop(method, None):
			raise failure

	@classmethod
	def set_activation(cls, product_id: str, status: str, requirements: list[dict] | None = None):
		cls.products[product_id] = RazorpayProduct(
			id=product_id, activation_status=status, requirements=requirements
		)

	@classmethod
	def add_transfers(cls, order_id: str, transfers: list[dict]):
		cls.transfers[order_id] = [
			RazorpayTransfer(
				id=f"trf_{frappe.generate_hash(length=12)}",
				status="created",
				recipient=transfer["account"],
				on_hold=transfer.get("on_hold"),
			)
			for transfer in transfers
		]

	@classmethod
	def get_transfer(cls, transfer_id: str) -> RazorpayTransfer:
		for transfers in cls.transfers.values():
			for transfer in transfers:
				if transfer.id == transfer_id:
					return transfer
		raise GatewayRefusedError("Razorpay rejected the request: transfer_id is not a valid id")

	@classmethod
	def set_refund_status(cls, refund_id: str, status: str):
		cls.refunds[refund_id].status = status

	@classmethod
	def add_link(cls, status: str = "created") -> str:
		# Unique per call: the doctype enforces a unique order_ref and rows outlive a single test.
		link_id = f"plink_{frappe.generate_hash(length=12)}"
		cls.links[link_id] = RazorpayPaymentLink(
			id=link_id, status=status, short_url=f"https://rzp.io/i/{link_id}", payments=[]
		)
		return link_id

	@classmethod
	def add_order(cls, amount: int, currency: str) -> str:
		order_id = f"order_{frappe.generate_hash(length=12)}"
		cls.orders[order_id] = RazorpayOrder(id=order_id, status="created", amount=amount, currency=currency)
		cls.order_payments[order_id] = []
		cls.session_amounts[order_id] = amount
		return order_id

	@classmethod
	def set_status(cls, session_id: str, status: str):
		"""`session_id` is a payment link or an order."""
		(cls.orders.get(session_id) or cls.links[session_id]).status = status

	@classmethod
	def add_payment(cls, session_id: str, status: str, response: dict | None = None) -> str:
		"""`response` is what GET /payments/{id} answers, for example one recorded from Razorpay."""
		payment_id = f"pay_{frappe.generate_hash(length=12)}"
		payments = cls.order_payments.get(session_id)
		if payments is None:
			payments = cls.links[session_id].payments
		payments.append(RazorpayPayment(payment_id=payment_id, status=status))
		cls.payments[payment_id] = {
			"method": "upi",
			**(response or {}),
			"id": payment_id,
			"status": status,
			"amount": cls.session_amounts.get(session_id),
			"order_id": cls.link_orders.get(session_id, session_id),
		}
		return payment_id

	@classmethod
	def set_payment_status(cls, payment_id: str, status: str):
		cls.payments[payment_id]["status"] = status
		for payments in [*cls.order_payments.values(), *(link.payments or [] for link in cls.links.values())]:
			for payment in payments:
				if payment.payment_id == payment_id:
					payment.status = status

	@classmethod
	def mark_refunded_when_nothing_is_left(cls, payment_id: str):
		"""As Razorpay does, a payment refunded in full reads `refunded` instead of `captured`."""
		amount = (cls.payments.get(payment_id) or {}).get("amount")
		refunded = sum(
			refund["amount"] for refund in cls.created_refunds if refund["payment_id"] == payment_id
		)
		if amount and refunded >= amount:
			cls.set_payment_status(payment_id, "refunded")

	@classmethod
	def pay(cls, session_id: str, response: dict | None = None) -> str:
		"""Capture a payment and close the link or order. Its transfers are then made."""
		cls.set_status(session_id, "paid")
		for transfer in cls.transfers.get(cls.link_orders.get(session_id, session_id), []):
			transfer.status = cls.next_transfer_status
		return cls.add_payment(session_id, "captured", response)

	def create_payment_link(self, payload: dict) -> RazorpayPaymentLink:
		self.created_links.append(payload)
		link_id = self.add_link()
		self.session_amounts[link_id] = payload.get("amount")
		self.link_orders[link_id] = f"order_{frappe.generate_hash(length=12)}"
		order = (payload.get("options") or {}).get("order") or {}
		self.add_transfers(self.link_orders[link_id], order.get("transfers") or [])
		return self.get_payment_link(link_id)

	def get_payment_link(self, link_id: str) -> RazorpayPaymentLink:
		if link_id not in self.links:
			frappe.throw(_("Razorpay rejected the request: {0}").format("payment link not found"))
		return self.links[link_id].model_copy(deep=True)

	def cancel_payment_link(self, link_id: str) -> RazorpayPaymentLink:
		link = self.get_payment_link(link_id)
		if link.status != "created":
			frappe.throw(
				_("Razorpay rejected the request: {0}").format(
					f"payment link is not cancellable in state {link.status}"
				)
			)
		self.set_status(link_id, "cancelled")
		return self.get_payment_link(link_id)

	def create_order(self, payload: dict) -> RazorpayOrder:
		self.created_orders.append(payload)
		order_id = self.add_order(payload["amount"], payload["currency"])
		self.add_transfers(order_id, payload.get("transfers") or [])
		return self.get_order(order_id)

	def get_order(self, order_id: str) -> RazorpayOrder:
		if order_id not in self.orders:
			frappe.throw(_("Razorpay rejected the request: {0}").format("order not found"))
		return self.orders[order_id].model_copy()

	def get_order_payments(self, order_id: str) -> list[RazorpayPayment]:
		self.get_order(order_id)
		return [payment.model_copy() for payment in self.order_payments[order_id]]

	def get_payment(self, payment_id: str) -> RazorpayPaymentDetails:
		if payment_id not in self.payments:
			frappe.throw(_("Razorpay rejected the request: {0}").format("payment not found"))
		return RazorpayPaymentDetails.model_validate(self.payments[payment_id])

	def create_refund(
		self, payment_id: str, amount: int, idempotency_key: str | None = None
	) -> RazorpayRefund:
		"""A key Razorpay has seen returns the refund it made then."""
		self.raise_failure("create_refund")
		if idempotency_key in self.refund_keys:
			return self.get_refund(self.refund_keys[idempotency_key])

		self.created_refunds.append({"payment_id": payment_id, "amount": amount})
		refund = RazorpayRefund(
			id=f"rfnd_{frappe.generate_hash(length=12)}", status=self.next_refund_status, amount=amount
		)
		self.refunds[refund.id] = refund
		self.mark_refunded_when_nothing_is_left(payment_id)
		if idempotency_key:
			self.refund_keys[idempotency_key] = refund.id
		if self.lose_next_refund_answer:
			type(self).lose_next_refund_answer = False
			frappe.throw(_("Razorpay could not be reached"), exc=GatewayUnavailableError)
		return refund.model_copy()

	def get_refund(self, refund_id: str) -> RazorpayRefund:
		if refund_id not in self.refunds:
			frappe.throw(_("Razorpay rejected the request: {0}").format("refund not found"))
		return self.refunds[refund_id].model_copy()

	def get_order_transfers(self, order_id: str) -> list[RazorpayTransfer]:
		return [transfer.model_copy() for transfer in self.transfers.get(order_id, [])]

	def release_transfer(self, transfer_id: str) -> RazorpayTransfer:
		self.raise_failure("release_transfer")
		transfer = self.get_transfer(transfer_id)
		transfer.on_hold = False
		transfer.settlement_status = "pending"
		self.released_transfers.append(transfer_id)
		return transfer.model_copy()

	def reverse_transfer(self, transfer_id: str, amount: int) -> None:
		self.raise_failure("reverse_transfer")
		if amount < 100:
			raise GatewayRefusedError("Razorpay rejected the request: The amount must be at least INR 1.00")
		transfer = self.get_transfer(transfer_id)
		transfer.amount_reversed += amount
		transfer.status = "partially_reversed"
		self.created_reversals.append({"transfer_id": transfer_id, "amount": amount})

	def onboard(self, step: str, payload: dict):
		self.raise_failure(step)
		self.onboarding_calls.append((step, payload))

	def create_account(self, payload: dict) -> RazorpayEntity:
		self.onboard("create_account", payload)
		return RazorpayEntity(id=f"acc_{frappe.generate_hash(length=12)}")

	def update_account(self, account_id: str, payload: dict) -> None:
		self.onboard("update_account", payload)

	def get_account(self, account_id: str) -> RazorpayAccount:
		return RazorpayAccount(id=account_id)

	def create_stakeholder(self, account_id: str, payload: dict) -> RazorpayEntity:
		self.onboard("create_stakeholder", payload)
		return RazorpayEntity(id=f"sth_{frappe.generate_hash(length=12)}")

	def update_stakeholder(self, account_id: str, stakeholder_id: str, payload: dict) -> None:
		self.onboard("update_stakeholder", payload)

	def request_route_product(self, account_id: str) -> RazorpayProduct:
		self.onboard("request_route_product", {})
		product_id = f"acc_prd_{frappe.generate_hash(length=12)}"
		self.set_activation(product_id, "requested")
		return self.products[product_id]

	def update_route_product(self, account_id: str, product_id: str, settlements: dict) -> None:
		self.onboard("update_route_product", settlements)

	def get_route_product(self, account_id: str, product_id: str) -> RazorpayProduct:
		return self.products[product_id].model_copy()


def sign_payload(payload: bytes, secret: str) -> str:
	return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def build_payment_link_event(link_id: str, status: str = "paid", event: str = "payment_link.paid") -> bytes:
	return json.dumps(
		{
			"entity": "event",
			"event": event,
			"payload": {"payment_link": {"entity": {"id": link_id, "status": status}}},
		}
	).encode()


def sign_checkout_payment(order_id: str, payment_id: str, key_secret: str) -> str:
	"""What Razorpay's checkout script hands the page as `razorpay_signature`."""
	return sign_payload(f"{order_id}|{payment_id}".encode(), key_secret)


def build_order_paid_event(order_id: str, payment_id: str, event: str = "order.paid") -> bytes:
	payment = {"id": payment_id, "order_id": order_id, "status": "captured"}
	payload = {"payment": {"entity": payment}}
	if event == "order.paid":
		payload["order"] = {"entity": {"id": order_id, "status": "paid"}}
	return json.dumps({"entity": "event", "event": event, "payload": payload}).encode()


def build_refund_event(
	refund_id: str, payment_id: str, status: str, amount: int, currency: str = "INR"
) -> bytes:
	return json.dumps(
		{
			"entity": "event",
			# Razorpay announces a refund that is still pending as refund.created.
			"event": "refund.created" if status == "pending" else f"refund.{status}",
			"payload": {
				"refund": {
					"entity": {
						"id": refund_id,
						"payment_id": payment_id,
						"status": status,
						"amount": amount,
						"currency": currency,
					}
				}
			},
		}
	).encode()
