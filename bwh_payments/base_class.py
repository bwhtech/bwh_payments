from abc import ABC, abstractmethod
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from bwh_payments.splits import SplitRefund

# `gateway_status` of an account whose first onboarding failed: the gateway has nothing to review yet.
ONBOARDING_INCOMPLETE = "onboarding_incomplete"
# `gateway_status` of an account the gateway approved but cannot pay yet, so its status is still Pending.
COOLING_PERIOD = "cooling_period"


class GatewayResult(BaseModel):
	# Rejecting a numeric refund id after money moved would leave the refund unrecorded.
	model_config = ConfigDict(coerce_numbers_to_str=True)


class CheckoutSession(GatewayResult):
	session_id: str
	redirect_url: str
	success_url: str | None = None
	cancel_url: str | None = None
	failure_url: str | None = None


class EmbeddedCheckout(GatewayResult):
	"""A checkout the shopper completes on the caller's own page, through the gateway's browser script."""

	session_id: str
	script_url: str
	# Handed to the script as they are.
	options: dict


class RefundResult(GatewayResult):
	# All optional: read after money moved, so a thin result must not fail.
	refund_id: str | None = None
	status: str | None = None
	amount: float | None = None


class WebhookEvent(GatewayResult):
	"""A payment event carries `session_id`; a refund event carries `refund_id` instead.

	With `sync_status`, the request asks the gateway instead of applying `status`. A gateway whose
	payment still needs a capture uses it, so money moves in our own status sync, never in a guest request.
	"""

	session_id: str | None = None
	status: str
	sync_status: bool = False
	event_id: str | None = None
	refund_id: str | None = None
	# Major units. Needed to record a refund raised outside this app.
	refund_amount: float | None = None
	# The settled payment's id. On a refund event it finds the request for a refund raised outside this
	# app; on a payment event it is kept for gateways that cannot be asked for it later.
	transaction_ref: str | None = None

	@model_validator(mode="after")
	def require_session_or_refund(self):
		if not (self.session_id or self.refund_id):
			raise ValueError("A webhook event needs a session_id or a refund_id")
		return self


class GatewayOption(BaseModel):
	"""A gateway as a storefront lists it. Logos are site-relative asset paths."""

	name: str
	title: str
	logo: str | None = None
	logo_dark: str | None = None
	terms_url: str | None = None
	privacy_url: str | None = None


class GatewayInfo(BaseModel):
	"""A gateway this app can take payments through, as a settings screen lists it, set up or not."""

	name: str
	settings_doctype: str
	description: str | None = None
	docs_url: str | None = None
	reusable_checkout: bool = False
	logo: str | None = None
	logo_dark: str | None = None


class SplitTransfer(GatewayResult):
	"""What the gateway reports for one split."""

	# Gateway Payment Split row name.
	split: str
	status: Literal["Pending", "Held", "Settled", "Failed"]
	gateway_status: str | None = None
	# The gateway's own id for the transfer, when it assigns one.
	transfer_id: str | None = None


class BusinessType(StrEnum):
	INDIVIDUAL = "individual"
	PROPRIETORSHIP = "proprietorship"
	PARTNERSHIP = "partnership"
	LLP = "llp"
	PRIVATE_LIMITED = "private_limited"
	PUBLIC_LIMITED = "public_limited"
	TRUST = "trust"
	SOCIETY = "society"
	NGO = "ngo"
	EDUCATION = "educational_institutes"


class Address(BaseModel):
	line1: str
	line2: str | None = None
	city: str
	state: str
	postal_code: str
	country: str = "IN"


class LinkedAccountDetails(BaseModel):
	"""Payee onboarding payload. Passed to the gateway and never logged. Only `bank_name` and the last four
	digits of the bank account are stored."""

	model_config = ConfigDict(extra="forbid")

	business_type: BusinessType
	# What the payee does, as the gateway names it. Only a gateway that asks the payee for it needs the pair.
	business_category: str | None = None
	business_subcategory: str | None = None
	legal_name: str
	contact_name: str
	email: str
	phone: str
	pan: str
	gstin: str | None = None
	address: Address
	bank_account_number: str
	ifsc_code: str
	beneficiary_name: str
	# For display only. No gateway is sent it.
	bank_name: str | None = None
	terms_accepted: Literal[True]


class LinkedAccountState(GatewayResult):
	status: Literal["Pending", "Active", "Needs Clarification", "Suspended"]
	gateway_status: str | None = None
	# The payee's id at the gateway, once it assigns one.
	account_id: str | None = None
	requirements: list[dict[str, Any]] = Field(default_factory=list)


class LinkedAccountSummary(GatewayResult):
	"""What the gateway holds about a payee, for the payee to check. Fields it does not return stay None."""

	legal_name: str | None = None
	contact_name: str | None = None
	email: str | None = None
	phone: str | None = None
	beneficiary_name: str | None = None
	ifsc_code: str | None = None
	# Never the whole number.
	bank_account_last4: str | None = None


class PaymentGatewayBase(ABC):
	"""Contract for every `<Gateway> Gateway Settings` Single. Amounts are in major units (12.34)."""

	logo: str | None = None
	logo_dark: str | None = None
	# One line for a merchant choosing a gateway, and where they find its credentials.
	description: str | None = None
	docs_url: str | None = None
	# What a payee accepts when they onboard on the gateway.
	terms_url: str | None = None
	privacy_url: str | None = None
	# The checkout link stays payable after the shopper leaves it, so a caller can send them back to it.
	reusable_checkout: bool = False
	# The gateway can check out inside the caller's page: see `create_embedded_session`.
	supports_embedded_checkout: bool = False
	# `refund_payment` takes `idempotency_key` (the same key always names the same refund) and `transaction_ref`
	# (the settled payment's id, when known). Only `GatewayRefusedError` fails such a refund:
	# any other error may come after the gateway made it, so the refund stays Pending and is sent again.
	idempotent_refunds: bool = False
	# The smallest split the gateway accepts, in major units.
	minimum_split_amount: float = 0

	@abstractmethod
	def create_session(
		self,
		amount: float,
		currency: str,
		reference: str | None = None,
		customer: dict | None = None,
		return_url: str | None = None,
		description: str | None = None,
	) -> CheckoutSession:
		"""With `return_url`, every way back from the checkout (paid, failed, cancelled) goes there.

		Every gateway accepts `description`, and shows it at the checkout if it can. The request's Gateway
		Payment Split rows come as a `splits` keyword, passed only for a request with splits, so only a
		gateway with split support must accept it.
		"""

	@abstractmethod
	def get_payment_status(self, session_id: str) -> str:
		"""Return a Gateway Payment Request `status` value."""

	@abstractmethod
	def refund_payment(
		self,
		session_id: str,
		amount: float,
		currency: str | None = None,
		*,
		split_refunds: list[SplitRefund] | None = None,
	) -> RefundResult:
		"""`split_refunds` is passed only for a request with splits, so only a gateway with split support
		must accept it. See `idempotent_refunds` for the other keywords.
		"""

	@abstractmethod
	def handle_webhook(self, payload: bytes, headers: dict) -> WebhookEvent | None:
		"""Verify the signature, then return the event, or None to ignore the delivery."""

	def create_embedded_session(
		self,
		amount: float,
		currency: str,
		reference: str | None = None,
		customer: dict | None = None,
		description: str | None = None,
	) -> EmbeddedCheckout:
		"""Only called when `supports_embedded_checkout` is set. Gets `splits` as `create_session` does."""
		raise NotImplementedError

	def verify_embedded_payment(self, session_id: str, payload: dict) -> str:
		"""Check what the browser script handed the page, then return a Gateway Payment Request `status`.

		Raise `frappe.ValidationError` when the payload is not the gateway's own.
		"""
		raise NotImplementedError

	def cancel_session(self, session_id: str) -> bool:
		return False

	def supported_currencies(self) -> tuple[str, ...] | None:
		"""ISO codes this gateway can charge in, or None for any currency the site has."""
		return None

	def get_refund_status(self, session_id: str, refund_id: str) -> RefundResult | None:
		"""What the gateway now says about a refund, or None when it cannot be asked."""
		return None

	def list_refunds(self, session_id: str) -> list[RefundResult] | None:
		"""Every refund the gateway holds for the payment, or None when it cannot list them."""
		return None

	def get_transaction_ref(self, session_id: str) -> str | None:
		"""The gateway's id for the settled payment, or None when it cannot say."""
		return None

	def get_payment_method(self, session_id: str, transaction_ref: str | None = None) -> str | None:
		"""How the settled payment was made, such as `upi` or `card_credit`, or None when it cannot say.

		`transaction_ref` is the settled payment's id when it is already known.
		"""
		return None

	def split_currencies(self) -> tuple[str, ...]:
		"""Currencies this gateway can split a payment in. Empty means no split support."""
		return ()

	def get_split_transfers(self, request) -> list[SplitTransfer]:
		"""The gateway's view of the request's splits."""
		return []

	def release_split(self, request, split) -> SplitTransfer:
		"""Pay out a Held split once its hold ends."""
		raise NotImplementedError

	def submit_linked_account(self, account, details: LinkedAccountDetails) -> None:
		"""Create or update the payee at the gateway, committing each id it returns at once."""
		raise NotImplementedError

	def get_linked_account_state(self, account) -> LinkedAccountState | None:
		"""The payee's onboarding state, or None when the gateway cannot say, so the status stays."""
		return None

	def get_linked_account_summary(self, account) -> LinkedAccountSummary | None:
		"""The payee's details read back from the gateway, or None when it does not return them."""
		return None

	def get_gateway_name(self) -> str:
		return self.__class__.__name__
