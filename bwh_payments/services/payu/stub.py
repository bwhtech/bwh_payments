import hashlib
import json
import random
from typing import ClassVar
from urllib.parse import urlencode

import frappe
from frappe import _

from bwh_payments.services.payu.base import (
	BasePayUClient,
	PayUChildMerchant,
	PayUCommandResult,
	PayURefund,
	PayUSplitInfo,
	PayUSubAccount,
	PayUTransaction,
)


class StubPayUClient(BasePayUClient):
	"""In-memory PayU for tests. Call reset() in setUp."""

	transactions: ClassVar[dict[str, PayUTransaction]] = {}
	refunds: ClassVar[dict[str, PayURefund]] = {}
	# PayU's own shape: var1 = mihpayid, var2 = token, var3 = amount, and var8 (split refunds) when set.
	created_refunds: ClassVar[list[dict]] = []
	refund_error: ClassVar[str | None] = None
	# The splits PayU holds, by mihpayid, in `get_split_info`'s shape.
	splits: ClassVar[dict[str, list[dict]]] = {}
	# Accepted releases: var1 = mihpayid, var2 = child mid.
	released: ClassVar[list[dict]] = []
	release_error: ClassVar[str | None] = None
	released_already: ClassVar[set[str]] = set()
	# Onboarding requests as sent: the child merchant payloads, and {"uuid", "bank"} per bank update.
	created_children: ClassVar[list[dict]] = []
	bank_updates: ClassVar[list[dict]] = []
	sub_accounts: ClassVar[dict[str, PayUSubAccount]] = {}
	failing_onboarding_step: ClassVar[str | None] = None

	@classmethod
	def reset(cls):
		cls.transactions = {}
		cls.refunds = {}
		cls.created_refunds = []
		cls.refund_error = None
		cls.splits = {}
		cls.released = []
		cls.release_error = None
		cls.released_already = set()
		cls.created_children = []
		cls.bank_updates = []
		cls.sub_accounts = {}
		cls.failing_onboarding_step = None

	@classmethod
	def set_status(cls, txnid: str, unmappedstatus: str) -> str:
		transaction = cls.transactions.setdefault(
			txnid, PayUTransaction(mihpayid=frappe.generate_hash(length=12))
		)
		transaction.unmappedstatus = unmappedstatus
		transaction.status = "success" if unmappedstatus == "captured" else unmappedstatus
		return transaction.mihpayid

	@classmethod
	def pay(cls, txnid: str, split_request: dict | None = None) -> str:
		"""Capture the payment and return its mihpayid. PayU also logs the capture as an action.

		With `split_request` (the checkout's `splitRequest`), PayU holds each payee's share.
		"""
		mihpayid = cls.set_status(txnid, "captured")
		if split_request:
			cls.splits[mihpayid] = [
				{
					"merchantKey": merchant_key,
					"aggregatorSubTxnId": split.get("aggregatorSubTxnId"),
					"amount": split.get("aggregatorSubAmt"),
					"splitType": "absolute",
				}
				for merchant_key, split in split_request["splitInfo"].items()
			]
		capture = PayURefund(
			request_id=new_request_id(), status="SUCCESS", mihpayid=mihpayid, action="capture"
		)
		cls.refunds[capture.request_id] = capture
		return mihpayid

	@classmethod
	def add_refund(cls, request_id: str, status: str, mihpayid: str, amt: str | None = None):
		"""A refund raised outside this app, e.g. from the PayU dashboard."""
		cls.refunds[request_id] = PayURefund(
			request_id=request_id, status=status, amt=amt, mihpayid=mihpayid, action="refund"
		)

	@classmethod
	def set_refund_status(cls, request_id: str, status: str):
		cls.refunds[request_id].status = status

	@classmethod
	def refuse_next_refund(cls, message: str = "Refund amount exceeds the captured amount"):
		cls.refund_error = message

	@classmethod
	def fail_next_release(cls, message: str):
		cls.release_error = message

	@classmethod
	def release_accepted_already(cls, mihpayid: str):
		"""PayU released the payment's splits before we asked, e.g. on a retry whose answer was lost."""
		cls.released_already.add(mihpayid)

	@classmethod
	def drop_split_info(cls, mihpayid: str):
		"""PayU does not list the payment's splits yet."""
		cls.splits.pop(mihpayid, None)

	@classmethod
	def fail_next_onboarding_call(cls, step: str):
		"""Refuse the next "child" (create) or "bank" (update) onboarding call."""
		cls.failing_onboarding_step = step

	@classmethod
	def set_sub_account(
		cls, mid: str, onboarding_completed: bool, pg_key: str | None, rejection_reasons: list[dict]
	):
		cls.sub_accounts[mid] = PayUSubAccount(
			onboarding_completed=onboarding_completed,
			pg_key=pg_key,
			status="completed" if onboarding_completed else "pending",
			rejection_reasons=rejection_reasons,
		)

	def refuse_onboarding_call(self, step: str):
		if self.failing_onboarding_step == step:
			type(self).failing_onboarding_step = None
			frappe.throw(_("PayU rejected the request: {0}").format("service unavailable"))

	def create_child_merchant(self, payload: dict) -> PayUChildMerchant:
		self.refuse_onboarding_call("child")
		self.created_children.append(payload)
		return PayUChildMerchant(
			uuid=frappe.generate_hash(length=16), mid=str(random.randrange(10**6, 10**7))
		)

	def update_child_bank(self, uuid: str, bank: dict) -> None:
		self.refuse_onboarding_call("bank")
		self.bank_updates.append({"uuid": uuid, "bank": bank})

	def get_sub_account(self, parent_mid: str, mid: str) -> PayUSubAccount:
		return self.sub_accounts.get(mid, PayUSubAccount(status="pending")).model_copy()

	def get_split_info(self, mihpayid: str) -> PayUSplitInfo:
		splits = self.splits.get(mihpayid)
		if not splits:
			return PayUSplitInfo(status="0", splits=[])
		return PayUSplitInfo.model_validate({"status": "1", "splitStatus": "success", "splits": splits})

	def release_settlement(self, mihpayid: str, child_mid: str) -> PayUCommandResult:
		if message := self.release_error:
			type(self).release_error = None
			return PayUCommandResult(status="0", msg=message)
		if mihpayid in self.released_already:
			return PayUCommandResult(status="0", msg="Release request is already accepted")
		self.released.append({"var1": mihpayid, "var2": child_mid})
		return PayUCommandResult(status="1", msg="Release request accepted")

	def verify_payment(self, txnid: str) -> PayUTransaction:
		if txnid not in self.transactions:
			return PayUTransaction(mihpayid="Not Found", status="Not Found")
		return self.transactions[txnid].model_copy()

	def refund(self, mihpayid: str, token: str, amount: str, split_refunds: dict | None = None) -> PayURefund:
		var8 = {"var8": split_refunds} if split_refunds else {}
		self.created_refunds.append({"var1": mihpayid, "var2": token, "var3": amount, **var8})
		if message := self.refund_error:
			type(self).refund_error = None
			frappe.throw(_("PayU rejected the request: {0}").format(message))
		if not any(transaction.mihpayid == mihpayid for transaction in self.transactions.values()):
			frappe.throw(_("PayU rejected the request: {0}").format("invalid mihpayid"))

		refund = PayURefund(
			request_id=new_request_id(), status="queued", amt=amount, mihpayid=mihpayid, action="refund"
		)
		self.refunds[refund.request_id] = refund
		return refund.model_copy()

	def get_refund(self, request_id: str) -> PayURefund:
		if request_id not in self.refunds:
			frappe.throw(_("PayU rejected the request: {0}").format("No action status found"))
		return self.refunds[request_id].model_copy()

	def list_refunds(self, mihpayid: str) -> list[PayURefund]:
		if not any(transaction.mihpayid == mihpayid for transaction in self.transactions.values()):
			frappe.throw(_("PayU rejected the request: {0}").format("transaction does not exists"))
		return [refund.model_copy() for refund in self.refunds.values() if refund.mihpayid == mihpayid]


def new_request_id() -> str:
	# PayU's request ids are sequential numbers, which is why an unsigned webhook can guess them.
	return str(random.randrange(10**10, 10**11))


def build_payment_event(
	txnid: str,
	key: str,
	salt: str,
	unmappedstatus: str = "captured",
	additional_charges: str | None = None,
	amount: str = "100.00",
	split_info: str | None = None,
) -> bytes:
	"""The form PayU posts to surl, furl and the payment webhook, signed with the reverse hash."""
	transaction = StubPayUClient.transactions.get(txnid)
	fields = {
		"mihpayid": transaction.mihpayid if transaction else frappe.generate_hash(length=12),
		"key": key,
		"txnid": txnid,
		"amount": amount,
		"productinfo": "GPR-TEST",
		"firstname": "Asha",
		"email": "asha@example.com",
		"phone": "9876543210",
		"status": "success" if unmappedstatus == "captured" else "failure",
		"unmappedstatus": unmappedstatus,
		**{f"udf{index}": "" for index in range(1, 6)},
	}
	# Written out apart from the controller, so a wrong formula there fails the tests.
	status = fields["status"]
	if split_info:
		fields["splitInfo"] = split_info
		status = f"{status}|{split_info}"
	reverse = (
		f"{salt}|{status}|||||||||||{fields['email']}|{fields['firstname']}"
		f"|{fields['productinfo']}|{amount}|{txnid}|{key}"
	)
	if additional_charges:
		fields["additionalCharges"] = additional_charges
		reverse = f"{additional_charges}|{reverse}"
	fields["hash"] = hashlib.sha512(reverse.encode()).hexdigest()
	return urlencode(fields).encode()


def build_refund_event(request_id: str, **fields) -> bytes:
	"""PayU's unsigned refund webhook. `fields` overrides what the stub knows, to forge a body."""
	refund = StubPayUClient.refunds.get(request_id) or PayURefund(request_id=request_id)
	return json.dumps({**refund.model_dump(), "action": "refund", **fields}).encode()
