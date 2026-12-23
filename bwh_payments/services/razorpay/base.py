from abc import ABC, abstractmethod
from typing import Any

from pydantic import Field

from bwh_payments.services import GatewayModel


class RazorpayPayment(GatewayModel):
	payment_id: str
	status: str | None = None


class RazorpayPaymentLink(GatewayModel):
	id: str
	status: str | None = None
	short_url: str | None = None
	payments: list[RazorpayPayment] | None = None


class RazorpayOrder(GatewayModel):
	id: str
	status: str | None = None
	# Minor units.
	amount: int | None = None
	currency: str | None = None


class RazorpayCard(GatewayModel):
	type: str | None = None


class RazorpayPaymentDetails(GatewayModel):
	"""A payment as GET /payments/{id} returns it."""

	id: str
	method: str | None = None
	card: RazorpayCard | None = None
	order_id: str | None = None


class RazorpayRefund(GatewayModel):
	id: str | None = None
	status: str | None = None
	# Minor units, as Razorpay echoes it.
	amount: int | None = None


class RazorpayTransfer(GatewayModel):
	"""A Route transfer: the share of an order that goes to a linked account."""

	id: str
	status: str | None = None
	# The linked account.
	recipient: str
	on_hold: bool | None = None
	settlement_status: str | None = None
	# Minor units.
	amount_reversed: int = 0


class RazorpayEntity(GatewayModel):
	id: str


class RazorpayProduct(GatewayModel):
	"""A linked account's Route product, which carries its KYC state."""

	id: str
	activation_status: str | None = None
	requirements: list[dict] | None = Field(default_factory=list)
	# Holds the bank account, and is a list when empty. Any: a parse error would repeat the account number.
	active_configuration: Any = Field(default=None, repr=False)


class RazorpayAccount(GatewayModel):
	"""A linked account's own details, as GET /accounts/{id} returns them."""

	id: str
	legal_business_name: str | None = None
	contact_name: str | None = None
	email: str | None = None
	phone: str | None = None


class BaseRazorpayClient(ABC):
	"""Razorpay's Payment Links, Orders, Refunds and Route APIs.

	A rejected call raises `GatewayRefusedError`, and one Razorpay did not answer `GatewayUnavailableError`.
	"""

	@abstractmethod
	def create_payment_link(self, payload: dict) -> RazorpayPaymentLink: ...

	@abstractmethod
	def get_payment_link(self, link_id: str) -> RazorpayPaymentLink: ...

	@abstractmethod
	def cancel_payment_link(self, link_id: str) -> RazorpayPaymentLink: ...

	@abstractmethod
	def create_order(self, payload: dict) -> RazorpayOrder: ...

	@abstractmethod
	def get_order(self, order_id: str) -> RazorpayOrder: ...

	@abstractmethod
	def get_order_payments(self, order_id: str) -> list[RazorpayPayment]: ...

	@abstractmethod
	def get_payment(self, payment_id: str) -> RazorpayPaymentDetails: ...

	@abstractmethod
	def create_refund(
		self, payment_id: str, amount: int, idempotency_key: str | None = None
	) -> RazorpayRefund:
		"""Refund `amount` minor units of a captured payment. Resent with its key, Razorpay refunds once."""

	@abstractmethod
	def get_refund(self, refund_id: str) -> RazorpayRefund: ...

	@abstractmethod
	def get_order_transfers(self, order_id: str) -> list[RazorpayTransfer]: ...

	@abstractmethod
	def release_transfer(self, transfer_id: str) -> RazorpayTransfer:
		"""End the hold, so Razorpay settles the transfer to the linked account."""

	@abstractmethod
	def reverse_transfer(self, transfer_id: str, amount: int) -> None:
		"""Take `amount` minor units back from the linked account. Sent twice, it reverses twice."""

	# Onboarding payloads carry the payee's PAN and bank details, so no log or error may repeat them.

	@abstractmethod
	def create_account(self, payload: dict) -> RazorpayEntity: ...

	@abstractmethod
	def update_account(self, account_id: str, payload: dict) -> None: ...

	@abstractmethod
	def get_account(self, account_id: str) -> RazorpayAccount: ...

	@abstractmethod
	def create_stakeholder(self, account_id: str, payload: dict) -> RazorpayEntity: ...

	@abstractmethod
	def update_stakeholder(self, account_id: str, stakeholder_id: str, payload: dict) -> None: ...

	@abstractmethod
	def request_route_product(self, account_id: str) -> RazorpayProduct:
		"""Accept Route's terms for the linked account. Only a payee who accepted them may be sent."""

	@abstractmethod
	def update_route_product(self, account_id: str, product_id: str, settlements: dict) -> None:
		"""Give the linked account its bank account."""

	@abstractmethod
	def get_route_product(self, account_id: str, product_id: str) -> RazorpayProduct: ...
