import json

import frappe
from frappe import _
from frappe.integrations.utils import create_request_log, make_post_request
from frappe.utils import get_request_session

from bwh_payments.services import GatewayRefusedError, GatewayUnavailableError
from bwh_payments.services.payu.base import (
	BasePayUClient,
	PayUChildMerchant,
	PayUCommandResult,
	PayURefund,
	PayUSplitInfo,
	PayUSubAccount,
	PayUTransaction,
	payu_hash,
)

PAYU_TEST_URL = "https://test.payu.in/merchant/postservice.php?form=2"
PAYU_LIVE_URL = "https://info.payu.in/merchant/postservice.php?form=2"
PAYU_HUB_TEST_URL = "https://uat-accounts.payu.in"
PAYU_HUB_LIVE_URL = "https://accounts.payu.in"
PAYU_ONBOARDING_TEST_URL = "https://uat-onepayuonboarding.payu.in"
PAYU_ONBOARDING_LIVE_URL = "https://onboarding.payu.in"
PAYU_TIMEOUT = 30
SETTINGS_DOCTYPE = "PayU Gateway Settings"


class LivePayUClient(BasePayUClient):
	def __init__(
		self,
		key: str,
		salt: str,
		test_mode: bool,
		hub_client_id: str | None = None,
		hub_client_secret: str | None = None,
	):
		self.key = key
		self.salt = salt
		self.url = PAYU_TEST_URL if test_mode else PAYU_LIVE_URL
		self.hub_url = PAYU_HUB_TEST_URL if test_mode else PAYU_HUB_LIVE_URL
		self.onboarding_url = PAYU_ONBOARDING_TEST_URL if test_mode else PAYU_ONBOARDING_LIVE_URL
		self.hub_client_id = hub_client_id
		self.hub_client_secret = hub_client_secret

	def verify_payment(self, txnid: str) -> PayUTransaction:
		response = self.post_command("verify_payment", txnid)
		return PayUTransaction.model_validate(get_details(response, txnid))

	def refund(self, mihpayid: str, token: str, amount: str, split_refunds: dict | None = None) -> PayURefund:
		var8 = {"var8": json.dumps(split_refunds, separators=(",", ":"))} if split_refunds else {}
		response = self.post_command("cancel_refund_transaction", mihpayid, token, amount, **var8)
		return PayURefund.model_validate({"mihpayid": mihpayid, "amt": amount, **response})

	def get_refund(self, request_id: str) -> PayURefund:
		response = self.post_command("check_action_status", request_id)
		# The refund sits under its request id twice.
		return PayURefund.model_validate(get_details(response, request_id).get(request_id) or {})

	def list_refunds(self, mihpayid: str) -> list[PayURefund]:
		response = self.post_command("check_action_status", mihpayid, "payuid")
		actions = get_details(response, mihpayid)
		# PayU puts a reason string here when it holds no actions for the payment.
		return (
			[PayURefund.model_validate(action) for action in actions.values()]
			if isinstance(actions, dict)
			else []
		)

	def get_split_info(self, mihpayid: str) -> PayUSplitInfo:
		return PayUSplitInfo.model_validate(self.post_command("get_split_info", mihpayid))

	def release_settlement(self, mihpayid: str, child_mid: str) -> PayUCommandResult:
		return PayUCommandResult.model_validate(self.post_command("release_settlement", mihpayid, child_mid))

	def create_child_merchant(self, payload: dict) -> PayUChildMerchant:
		response = self.send(
			"POST",
			self.onboarding_url,
			"/api/v3/product_accounts",
			scope="refer_child_merchant",
			json={"product_account": payload},
		)
		return read_hub_answer(
			lambda: PayUChildMerchant.model_validate(response.get("product_account") or response)
		)

	def update_child_bank(self, uuid: str, bank: dict) -> None:
		self.send(
			"PUT",
			self.onboarding_url,
			f"/api/v3/product_accounts/{uuid}",
			scope="refer_child_merchant",
			json={"product_account": {"bank_detail": bank}},
		)

	def get_sub_account(self, parent_mid: str, mid: str) -> PayUSubAccount | None:
		response = self.send(
			"GET",
			self.onboarding_url,
			f"/api/v3/product_accounts/{parent_mid}/sub_accounts",
			scope="fetch_child_merchants",
			params={"search_term": "identifier", "search_text": mid},
		)
		for account in (response.get("child_merchants") or {}).get("product_accounts") or []:
			if str(account.get("mid")) == mid:
				pg_key = (account.get("product_account_detail") or {}).get("pg_key")
				return read_hub_answer(lambda: PayUSubAccount.model_validate({**account, "pg_key": pg_key}))
		return None

	def get_hub_token(self, scope: str) -> str:
		cache_key = f"bwh_payments:payu_hub_token:{self.hub_url}:{self.hub_client_id}:{scope}"
		if token := frappe.cache.get_value(cache_key):
			return token

		response = self.send(
			"POST",
			self.hub_url,
			"/oauth/token",
			data={
				"grant_type": "client_credentials",
				"client_id": self.hub_client_id,
				"client_secret": self.hub_client_secret,
				"scope": scope,
			},
		)
		token, expires_in = read_hub_answer(lambda: (response["access_token"], int(response["expires_in"])))
		frappe.cache.set_value(cache_key, token, expires_in_sec=max(expires_in - 60, 1))
		return token

	def send(self, method: str, base_url: str, path: str, scope: str | None = None, **kwargs) -> dict:
		"""A Hub call, with a token for `scope`.

		Not make_request: on a failure it logs a traceback whose variables hold the payee's PAN and bank
		details. Only the path and the HTTP status are logged here.
		"""
		if scope:
			kwargs["headers"] = {"Authorization": f"Bearer {self.get_hub_token(scope)}"}
		response = failure = None
		try:
			response = get_request_session().request(
				method, f"{base_url}{path}", timeout=PAYU_TIMEOUT, **kwargs
			)
			response.raise_for_status()
			body = response.json() if response.content else {}
		except Exception as exception:
			failure = response.status_code if response is not None else type(exception).__name__
		# Raised outside the except, so the error carries no exception that holds the request.
		if failure is not None:
			log_request(None, endpoint=path, error=f"HTTP {failure}")
			frappe.throw(_("PayU rejected the request"))
		log_request(None, endpoint=path, output={"status": response.status_code})
		return body if isinstance(body, dict) else {}

	def post_command(self, command: str, *variables: str, **named_variables: str) -> dict:
		# Only var1 is hashed: sha512(key|command|var1|salt).
		data = {
			"key": self.key,
			"command": command,
			"hash": payu_hash(self.key, command, variables[0], self.salt),
		}
		data.update({f"var{index}": value for index, value in enumerate(variables, start=1)})
		data.update(named_variables)

		failure = None
		try:
			response = make_post_request(self.url, data=data, timeout=PAYU_TIMEOUT)
		except Exception as exception:
			failure = str(exception)
		# Raised outside the except, so the error carries no exception that holds the request.
		if failure is not None:
			log_request(command, error=failure)
			# Unanswered is not refused: a refund sent again under the same token is deduped by PayU.
			raise GatewayUnavailableError(_("PayU did not answer"))

		# PayU sends its JSON without a JSON content type, so it arrives as text.
		if isinstance(response, str):
			try:
				response = json.loads(response)
			except ValueError:
				pass
		if not isinstance(response, dict):
			log_request(command, error="PayU returned a non-JSON body")
			frappe.throw(_("PayU returned an unreadable response"))

		# verify_payment answers status 0 for an unknown txnid, which only means not paid yet. A refused
		# release_settlement can mean it was released already, which the controller reads from `msg`.
		if str(response.get("status")) == "0" and command not in ("verify_payment", "release_settlement"):
			# check_action_status puts the real reason ("No action status found") in place of the details.
			details = list((response.get("transaction_details") or {}).values())
			reason = details[0] if details and isinstance(details[0], str) else response.get("msg")
			log_request(command, error=reason)
			raise GatewayRefusedError(_("PayU rejected the request: {0}").format(reason))

		log_request(command, output={"status": response.get("status"), "msg": response.get("msg")})
		return response


def read_hub_answer(read):
	"""Run `read` on a Hub answer. A failure raises an error that holds none of the answer, which can carry
	the payee's PAN and bank details."""
	try:
		return read()
	except Exception:
		pass
	# Raised outside the except, so the error carries no exception that holds the answer.
	raise frappe.ValidationError(_("PayU returned an unreadable response"))


def get_details(response: dict, key: str) -> dict:
	return (response.get("transaction_details") or {}).get(key) or {}


def log_request(command: str | None, output=None, error=None, endpoint: str = "postservice.php"):
	# Requests carry the merchant key, hashes and payee details, so only the endpoint and command are logged.
	create_request_log(
		{"endpoint": endpoint, "command": command},
		service_name="PayU",
		is_remote_request=True,
		reference_doctype=SETTINGS_DOCTYPE,
		reference_docname=SETTINGS_DOCTYPE,
		output=output,
		error=error,
		status="Failed" if error else "Completed",
	)
