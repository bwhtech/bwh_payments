import hashlib
from abc import ABC, abstractmethod

from pydantic import Field

from bwh_payments.services import GatewayModel


def payu_hash(*parts: str) -> str:
	"""PayU signs every message with sha512 over its fields joined by `|`."""
	return hashlib.sha512("|".join(parts).encode()).hexdigest()


class PayUTransaction(GatewayModel):
	"""One `transaction_details` entry of `verify_payment`."""

	mihpayid: str | None = None
	status: str | None = None
	unmappedstatus: str | None = None


class PayURefund(GatewayModel):
	# Read after money moved, so every field is optional.
	request_id: str | None = None
	status: str | None = None
	# Major units.
	amt: str | None = None
	mihpayid: str | None = None
	# PayU logs the capture as an action too: only `refund` is a refund.
	action: str | None = None


class PayUSplit(GatewayModel):
	"""One payee's share in `get_split_info`."""

	merchantKey: str | None = None
	aggregatorSubTxnId: str | None = None
	amount: str | None = None
	splitType: str | None = None


class PayUSplitInfo(GatewayModel):
	status: str | None = None
	splitStatus: str | None = None
	splits: list[PayUSplit] = Field(default_factory=list)


class PayUCommandResult(GatewayModel):
	status: str | None = None
	msg: str | None = None


class PayUChildMerchant(GatewayModel):
	uuid: str
	mid: str


class PayUSubAccount(GatewayModel):
	"""A child merchant as PayU's sub-account listing shows it."""

	onboarding_completed: bool = False
	pg_key: str | None = None
	status: str | None = None
	rejection_reasons: list[dict] = Field(default_factory=list)


class BasePayUClient(ABC):
	"""PayU's merchant postservice commands. A refused command raises `frappe.ValidationError`."""

	@abstractmethod
	def verify_payment(self, txnid: str) -> PayUTransaction:
		"""An unknown txnid comes back with status `Not Found`, not as an error."""

	@abstractmethod
	def refund(self, mihpayid: str, token: str, amount: str, split_refunds: dict | None = None) -> PayURefund:
		"""Refund `amount` (a major-unit decimal string) of a captured payment. `split_refunds` is `var8`."""

	@abstractmethod
	def get_refund(self, request_id: str) -> PayURefund: ...

	@abstractmethod
	def list_refunds(self, mihpayid: str) -> list[PayURefund]:
		"""Every action PayU holds for a payment, its capture included."""

	@abstractmethod
	def create_child_merchant(self, payload: dict) -> PayUChildMerchant:
		"""Onboard a payee as a child merchant under our aggregator account."""

	@abstractmethod
	def update_child_bank(self, uuid: str, bank: dict) -> None:
		"""Give a child merchant its payout bank account. PayU verifies it by penny drop."""

	@abstractmethod
	def get_sub_account(self, parent_mid: str, mid: str) -> PayUSubAccount: ...

	@abstractmethod
	def get_split_info(self, mihpayid: str) -> PayUSplitInfo:
		"""The splits PayU holds for a payment."""

	@abstractmethod
	def release_settlement(self, mihpayid: str, child_mid: str) -> PayUCommandResult:
		"""Pay out a held split. A refusal comes back as status 0 with its reason in `msg`, not as an error."""
