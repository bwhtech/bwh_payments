# Copyright (c) 2026, Build With Hussain and contributors
# For license information, please see license.txt

import json
from collections import defaultdict
from contextlib import nullcontext

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils.data import add_to_date, cstr, flt, get_datetime, now_datetime

from bwh_payments.base_class import CheckoutSession, EmbeddedCheckout, RefundResult, SplitTransfer
from bwh_payments.bwh_payments.checkout import get_return_url
from bwh_payments.bwh_payments.utils import (
	fresh_named_lock,
	is_local_path,
	named_lock,
	reload_for_update,
	run_as_administrator,
	without_commits,
)
from bwh_payments.currency import get_minor_unit_exponent, to_minor_units
from bwh_payments.services import GatewayRefusedError
from bwh_payments.splits import SplitRefund, allocate_refund

REFUNDABLE_STATUSES = ("Paid", "Partially Refunded")
WEBHOOK_WRITABLE_STATUSES = ("Paid", "Not Paid", "Cancelled", "Expired")
# A split the gateway still does not list this long after the payment needs a person to look at it.
SPLIT_CONFIRMATION_HOURS = 24
UNCONFIRMED_SPLIT_STATUS = "not_confirmed"
# A refund took more from the payment than the platform's share, so the payee holds money that is not theirs.
REFUND_EXCEEDS_PLATFORM_STATUS = "refund_exceeds_platform"
# The payee's linked account is not Active, so the split waits until it is.
ACCOUNT_NOT_ACTIVE_STATUS = "account_not_active"


class SplitAlreadySettledError(frappe.ValidationError):
	"""A split was paid out to its payee, so the gateway can no longer take a refund back from it."""


class GatewayPaymentRequest(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from bwh_payments.bwh_payments.doctype.gateway_payment_split.gateway_payment_split import (
			GatewayPaymentSplit,
		)

		amount: DF.Currency
		cancel_url: DF.Data | None
		checkout: DF.Literal["Redirect", "Embedded"]
		checkout_options: DF.JSON | None
		company: DF.Link | None
		currency_code: DF.Link
		customer_address: DF.Link | None
		customer_email: DF.Data | None
		customer_forenames: DF.Data | None
		customer_phone: DF.Data | None
		customer_ref: DF.Link | None
		customer_surname: DF.Data | None
		description: DF.SmallText | None
		erpnext_payment_request: DF.Link | None
		failure_url: DF.Data | None
		gateway: DF.Link
		gateway_transaction_ref: DF.Data | None
		last_webhook_event_id: DF.Data | None
		order_ref: DF.Data | None
		order_url: DF.SmallText | None
		payment_method: DF.Data | None
		redirect_to: DF.Data | None
		ref_docname: DF.DynamicLink
		ref_doctype: DF.Link
		refund_amount: DF.Currency
		refund_id: DF.SmallText | None
		refund_payment_entries: DF.SmallText | None
		splits: DF.Table[GatewayPaymentSplit]
		status: DF.Literal[
			"Pending", "Paid", "Not Paid", "Cancelled", "Expired", "Partially Refunded", "Refunded"
		]
		success_url: DF.Data | None
	# end: auto-generated types

	def validate(self):
		self.validate_new_checkout_is_pending()
		self.validate_redirect_to()
		self.validate_amount_precision()
		self.validate_splits()

	def validate_redirect_to(self):
		if self.redirect_to and not is_local_path(self.redirect_to):
			frappe.throw(_("Redirect To must be a path on this site, such as /orders/1"))

	def validate_new_checkout_is_pending(self):
		# A request without order_ref opens a real checkout, so it cannot already be settled.
		if self.is_new() and not self.order_ref and self.status != "Pending":
			frappe.throw(_("A new checkout must start as Pending"))

	def validate_amount_precision(self):
		"""Without `use_number_format_from_currency`, a default site rounds KWD to 2 decimals."""
		exponent = get_minor_unit_exponent(self.currency_code)
		if flt(self.amount, self.precision("amount")) == flt(self.amount, exponent):
			return

		frappe.throw(
			_(
				"{0} amounts carry {1} decimals but this site stores currency to {2}. Enable"
				" <b>Use Number Format From Currency</b> in System Settings before taking {0} payments."
			).format(frappe.bold(self.currency_code), exponent, self.precision("amount")),
			title=_("Currency Precision Too Low"),
		)

	def validate_splits(self):
		if not self.splits or not self.is_new():
			return

		settings = self.get_gateway_settings()
		if self.currency_code.upper() not in settings.split_currencies():
			frappe.throw(
				_("{0} cannot split payments in {1}").format(frappe.bold(self.gateway), self.currency_code)
			)
		accounts = [split.linked_account for split in self.splits]
		if len(set(accounts)) != len(accounts):
			frappe.throw(_("Each linked account can take only one split of a payment"))
		for split in self.splits:
			amount = to_minor_units(split.amount, self.currency_code)
			if amount <= 0:
				frappe.throw(_("Split amount must be greater than zero"))
			if amount < to_minor_units(settings.minimum_split_amount, self.currency_code):
				frappe.throw(
					_("{0} takes no split under {1}").format(
						frappe.bold(self.gateway), settings.minimum_split_amount
					)
				)
			account = frappe.db.get_value(
				"Gateway Linked Account", split.linked_account, ["gateway", "status"]
			)
			if account != (self.gateway, "Active"):
				frappe.throw(
					_("{0} is not an Active linked account on {1}").format(
						frappe.bold(split.linked_account), frappe.bold(self.gateway)
					)
				)
		total = sum(to_minor_units(split.amount, self.currency_code) for split in self.splits)
		if total > to_minor_units(self.amount, self.currency_code):
			frappe.throw(_("Splits add up to more than the payment"))

	def before_save(self):
		if not self.order_ref:
			self.create_session()
			for split in self.splits:
				split.transfer_id = f"{self.order_ref}-{split.idx}"
		elif not self.is_new() and self.has_value_changed("status") and self.status == "Paid":
			self.gateway_transaction_ref = self.gateway_transaction_ref or self.fetch_transaction_ref()
			self.payment_method = self.payment_method or self.fetch_payment_method()
			for split in self.splits:
				split.db_set("hold_until", add_to_date(now_datetime(), days=split.hold_days))

	def update_child_table(self, fieldname: str, df=None):
		# Split rows change only through db_set, so a save from a copy loaded before a release cannot undo it.
		if fieldname != "splits":
			super().update_child_table(fieldname, df)

	def on_update(self):
		# frappe/payments convention, so apps written for it settle orders unchanged.
		# An insert that is already Paid is an import of a payment settled elsewhere.
		if not self.flags.in_insert and self.has_value_changed("status") and self.status == "Paid":
			frappe.get_doc(self.ref_doctype, self.ref_docname).run_method(
				"on_payment_authorized", "Completed"
			)
			# After the commit: the gateway calls log through `create_request_log`, which commits, and that
			# must not commit half of this save. It never blocks the payment either.
			if self.splits:
				frappe.enqueue_doc(self.doctype, self.name, "update_splits", enqueue_after_commit=True)

	def get_gateway_settings(self):
		gateway_settings = frappe.get_cached_value(
			"Payment Gateway Profile", self.gateway, "gateway_settings"
		)
		if not gateway_settings:
			frappe.throw(
				_("{0} is kept for history only and cannot be used").format(frappe.bold(self.gateway))
			)
		return frappe.get_single(gateway_settings)

	def create_session(self):
		settings = self.get_gateway_settings()
		if self.checkout == "Embedded" and settings.supports_embedded_checkout:
			return self.create_embedded_session(settings)

		self.checkout = "Redirect"
		session = CheckoutSession.model_validate(
			settings.create_session(
				flt(self.amount),
				self.currency_code,
				reference=self.name,
				customer=self.get_customer_details(),
				**self.get_optional_session_arguments(),
			)
		)
		self.order_ref = session.session_id
		self.order_url = session.redirect_url
		self.success_url = session.success_url
		self.cancel_url = session.cancel_url
		self.failure_url = session.failure_url

	def create_embedded_session(self, settings):
		session = EmbeddedCheckout.model_validate(
			settings.create_embedded_session(
				flt(self.amount),
				self.currency_code,
				reference=self.name,
				customer=self.get_customer_details(),
				description=self.description,
				**self.get_split_arguments(),
			)
		)
		self.order_ref = session.session_id
		self.checkout_options = frappe.as_json(session.model_dump(exclude={"session_id"}))

	def get_embedded_checkout(self) -> EmbeddedCheckout:
		self.validate_embedded_checkout()
		return EmbeddedCheckout(session_id=self.order_ref, **frappe.parse_json(self.checkout_options))

	def confirm_embedded_payment(self, payload: dict) -> str:
		"""Apply what the embedded checkout handed the page, once the gateway vouches for it."""
		self.validate_embedded_checkout()
		if self.status == "Pending":
			status = self.get_gateway_settings().verify_embedded_payment(self.order_ref, payload)
			# The pay page is often a guest's, and settling the order downstream needs a real user.
			with run_as_administrator():
				self.apply_webhook_status(status)
		return self.status

	def validate_embedded_checkout(self):
		if self.checkout != "Embedded":
			frappe.throw(_("Payment {0} is not an embedded checkout").format(self.name))

	def get_optional_session_arguments(self) -> dict:
		# Passed only when set, so gateways written before these arguments keep working.
		arguments = {"return_url": get_return_url(self.name)} if self.redirect_to else {}
		if self.description:
			arguments["description"] = self.description
		return {**arguments, **self.get_split_arguments()}

	def get_split_arguments(self) -> dict:
		return {"splits": self.splits} if self.splits else {}

	def fetch_transaction_ref(self) -> str | None:
		return self.fetch_from_gateway(
			lambda settings: settings.get_transaction_ref(self.order_ref),
			_("Could not read the settled transaction for {0}").format(self.name),
		)

	def fetch_payment_method(self) -> str | None:
		return self.fetch_from_gateway(
			lambda settings: settings.get_payment_method(
				self.order_ref, transaction_ref=self.gateway_transaction_ref
			),
			_("Could not read the payment method for {0}").format(self.name),
		)

	def fetch_from_gateway(self, read, error_title: str):
		"""Only refunds and payouts need what is read here, so a failed lookup must not block the payment."""
		try:
			# Live clients log each call, and that commit would drop the settlement lock mid-save.
			with without_commits():
				return read(self.get_gateway_settings())
		except Exception:
			frappe.clear_last_message()
			frappe.log_error(title=error_title)
			return None

	def get_customer_details(self) -> dict:
		address = None
		if self.customer_address:
			address_doc = frappe.get_cached_doc("Address", self.customer_address)
			address = {
				"line1": address_doc.address_line1,
				"city": address_doc.city,
				"country": address_doc.country,
			}
		return {
			"ref": self.customer_ref or "",
			"email": self.customer_email or "",
			"phone": self.customer_phone or "",
			"name": {
				"forenames": self.customer_forenames or "",
				"surname": self.customer_surname or "",
			},
			"address": address,
		}

	@frappe.whitelist()
	def sync_status(self):
		# Asking the gateway may capture, so a request that is no longer Pending never asks.
		status = None
		if self.status == "Pending":
			status = self.get_gateway_settings().get_payment_status(self.order_ref)

		# Locked after the slow gateway call, so a webhook committed meanwhile cannot cause a
		# TimestampMismatchError.
		self.lock_row()

		if flt(self.refund_amount) > 0:
			status = self.resolve_refund_status()
		elif self.status != "Pending" or status not in WEBHOOK_WRITABLE_STATUSES:
			return

		self.status = status
		self.save(ignore_permissions=True)

	def release_if_unpaid(self) -> bool:
		self.sync_status()
		if self.status != "Pending":
			return self.status in ("Cancelled", "Expired", "Not Paid")

		if not self.get_gateway_settings().cancel_session(self.order_ref):
			self.sync_status()
			return False

		self.lock_row()
		# A recorded transaction means the shopper was charged, even if the request is not Paid yet.
		if self.status != "Pending" or self.gateway_transaction_ref:
			return False

		self.status = "Cancelled"
		self.save(ignore_permissions=True)
		return True

	def update_splits(self):
		"""Mark the splits the gateway now holds, fail the ones it never confirmed, and release the due ones."""
		with fresh_named_lock(get_split_lock_name(self.name)):
			self.reload()
			settings = self.get_gateway_settings()
			# A split failed as never confirmed is asked about again, so one the gateway lists late recovers.
			if unconfirmed := [
				split
				for split in self.splits
				if split.status == "Pending" or split.gateway_status == UNCONFIRMED_SPLIT_STATUS
			]:
				# A gateway that will not list the splits yet must not keep them from failing after a day.
				self.apply_split_transfers(
					_("Could not read the splits of {0}").format(self.name),
					lambda: settings.get_split_transfers(self),
					unconfirmed,
				)
				self.fail_unconfirmed_splits()

			self.release_due_splits(settings)

	def release_due_splits(self, settings):
		# A Pending refund may still take from any split, and a split refunded in full has nothing to pay out.
		if frappe.db.exists("Gateway Refund", {"payment_request": self.name, "status": "Pending"}):
			return
		taken = self.get_split_taken()
		# PayU releases a split whole, so no split is released while a refund reaches into one.
		if self.get_unallocated_refund(taken) > self.get_platform_share():
			self.hold_splits_for_refund()
			return
		now = now_datetime()
		for split in self.splits:
			if (
				split.status != "Held"
				or get_datetime(split.hold_until) > now
				or taken[split.name] >= to_minor_units(split.amount, self.currency_code)
			):
				continue
			if not self.is_payee_active(split):
				continue
			# The next sync retries a failed release; the other splits must not wait for it.
			self.apply_split_transfers(
				_("Could not release split {0}").format(split.name),
				lambda split=split: [settings.release_split(self, split)],
				[split],
			)
			# PayU has no un-release, so a later failure must not roll back the Settled status.
			frappe.db.commit()  # nosemgrep: frappe-manual-commit

	def is_payee_active(self, split) -> bool:
		"""A split goes only to an Active payee. The first time one is not, the System Managers hear of it."""
		if frappe.db.get_value("Gateway Linked Account", split.linked_account, "status") == "Active":
			return True
		if split.gateway_status != ACCOUNT_NOT_ACTIVE_STATUS:
			split.db_set("gateway_status", ACCOUNT_NOT_ACTIVE_STATUS)
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
			self.alert_system_managers(
				_("Split {0} waits for an Active payee").format(split.name),
				_(
					"Linked account {0} is not Active, so split {1} of payment request {2} is not released."
					" It is released once the account is Active again."
				).format(split.linked_account, split.name, self.name),
			)
		return False

	def get_platform_share(self) -> int:
		"""What the platform keeps of the payment, in minor units. A Failed split stays with the platform."""
		currency = self.currency_code
		return to_minor_units(self.amount, currency) - sum(
			to_minor_units(split.amount, currency) for split in self.splits if split.status != "Failed"
		)

	def get_unallocated_refund(self, taken: dict[str, int]) -> int:
		"""Refunded in minor units that no split gave back, e.g. a plain or external refund."""
		return to_minor_units(self.refund_amount, self.currency_code) - sum(taken.values())

	def hold_splits_for_refund(self):
		held = [
			split
			for split in self.splits
			if split.status == "Held" and split.gateway_status != REFUND_EXCEEDS_PLATFORM_STATUS
		]
		if not held:
			return
		for split in held:
			split.db_set("gateway_status", REFUND_EXCEEDS_PLATFORM_STATUS)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		self.alert_system_managers(
			_("Splits of {0} are held after a refund").format(self.name),
			_(
				"Refunds on payment request {0} took more than the platform's share, so splits {1} are not"
				" released. Recover the difference from the payee before releasing them on the gateway."
			).format(self.name, ", ".join(split.name for split in held)),
		)

	def alert_system_managers(self, subject: str, message: str):
		"""Email the System Managers. A mail that cannot be sent is logged and never raises."""
		try:
			frappe.sendmail(recipients=get_system_manager_emails(), subject=subject, message=message)
		except Exception:
			frappe.log_error(
				title=_("Could not send the alert: {0}").format(subject),
				reference_doctype=self.doctype,
				reference_name=self.name,
			)

	def apply_split_transfers(self, error_title: str, get_transfers, splits: list):
		"""Apply what the gateway reports to `splits` only, so a settled sibling is never moved back."""
		try:
			transfers: list[SplitTransfer] = get_transfers()
		except Exception:
			frappe.clear_last_message()
			frappe.log_error(title=error_title, reference_doctype=self.doctype, reference_name=self.name)
			return
		rows = {split.name: split for split in splits}
		failed = []
		for transfer in transfers:
			if split := rows.get(transfer.split):
				if transfer.status == "Failed" and split.status != "Failed":
					failed.append(split.name)
				split.db_set(
					{
						"status": transfer.status,
						"gateway_status": transfer.gateway_status,
						"transfer_id": transfer.transfer_id or split.transfer_id,
					}
				)
		if failed:
			self.report_failed_splits(failed)

	def report_failed_splits(self, failed: list[str]):
		# Committed first, so a log or mail that fails never rolls the failure back to be alerted again.
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		title = _("{0} failed splits {1} of {2}").format(self.gateway, ", ".join(failed), self.name)
		frappe.log_error(title=title, reference_doctype=self.doctype, reference_name=self.name)
		self.alert_system_managers(
			title,
			_(
				"{0} reports splits {1} of payment request {2} as failed, so the payees will not be paid"
				" through it. Check the payment on the gateway's dashboard."
			).format(self.gateway, ", ".join(failed), self.name),
		)

	def fail_unconfirmed_splits(self):
		now = now_datetime()
		failed = []
		for split in self.splits:
			if split.status != "Pending" or not split.hold_until:
				continue
			paid_at = add_to_date(get_datetime(split.hold_until), days=-split.hold_days)
			if add_to_date(paid_at, hours=SPLIT_CONFIRMATION_HOURS) < now:
				split.db_set({"status": "Failed", "gateway_status": UNCONFIRMED_SPLIT_STATUS})
				failed.append(split.name)
		if not failed:
			return

		# Committed first, so a mail that cannot be sent never rolls the failure back to be alerted again.
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		self.alert_system_managers(
			_("{0} never confirmed the splits of {1}").format(self.gateway, self.name),
			_(
				"{0} has not confirmed splits {1} of payment request {2} {3} hours after the payment. Check"
				" the payment on the gateway's dashboard."
			).format(self.gateway, ", ".join(failed), self.name, SPLIT_CONFIRMATION_HOURS),
		)

	def get_unrefunded_amount(self) -> float:
		precision = get_minor_unit_exponent(self.currency_code)
		return flt(flt(self.amount, precision) - flt(self.refund_amount, precision), precision)

	def get_pending_refund_amount(self) -> float:
		"""A locking read, so a refund another worker reserved after this transaction's snapshot counts."""
		pending = frappe.db.get_values(
			"Gateway Refund",
			{"payment_request": self.name, "status": "Pending"},
			"amount",
			for_update=True,
			pluck=True,
		)
		return sum(flt(amount) for amount in pending)

	def get_remaining_refundable_amount(self) -> float:
		precision = get_minor_unit_exponent(self.currency_code)
		return flt(self.get_unrefunded_amount() - self.get_pending_refund_amount(), precision)

	def resolve_refund_status(self) -> str:
		if self.get_unrefunded_amount() < 10 ** -get_minor_unit_exponent(self.currency_code):
			return "Refunded"
		return "Partially Refunded"

	def lock_row(self):
		"""Concurrent refunds and settlements wait here, then see what the other one committed."""
		reload_for_update(self)

	def lock_split_rows(self):
		"""Lock the split rows and read their current status, past the transaction's snapshot."""
		statuses = dict(
			frappe.qb.get_query(
				"Gateway Payment Split",
				fields=["name", "status"],
				filters={"parent": self.name, "parenttype": self.doctype},
				for_update=True,
			).run()
		)
		for split in self.splits:
			split.status = statuses[split.name]

	def refund(self, amount: float | None = None, payment_entry: str | None = None) -> dict:
		self.create_refund(amount, payment_entry=payment_entry)
		self.reload()
		return self.get_refund_summary()

	def create_refund(
		self, amount: float | None = None, reference: str | None = None, payment_entry: str | None = None
	):
		"""Refund `amount` (the whole remaining balance when None) and return the Gateway Refund."""
		if not self.splits:
			return self.refund_through_gateway(amount, reference, payment_entry)

		# The same lock as the release, so a split cannot be paid out while a refund takes from it. It runs
		# inside the caller's transaction, e.g. a Payment Entry submit, so nothing is committed before the
		# refund is validated; the reads under the lock are locking reads instead.
		with named_lock(get_split_lock_name(self.name)):
			refund = self.refund_through_gateway(amount, reference, payment_entry)
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
			return refund

	def refund_through_gateway(self, amount: float | None, reference: str | None, payment_entry: str | None):
		self.lock_row()

		if self.status not in REFUNDABLE_STATUSES:
			frappe.throw(
				_("Cannot refund a payment in status {0}").format(frappe.bold(_(self.status))),
				title=_("Refund Not Allowed"),
			)

		if payment_entry:
			payment_entry = get_original_payment_entry(payment_entry)
			if payment_entry in self.get_refunded_payment_entries():
				return None
			if existing := self.get_refund_for_payment_entry(payment_entry):
				return existing

		precision = get_minor_unit_exponent(self.currency_code)
		remaining = self.get_remaining_refundable_amount()
		# `is None`, not falsy: flt(0.004, 2) is 0 and must not mean "refund everything".
		amount = remaining if amount is None else flt(amount, precision)

		if amount <= 0:
			frappe.throw(_("Refund amount must be greater than zero"))
		if amount > remaining:
			frappe.throw(
				_("Refund amount ({0}) exceeds the remaining refundable amount ({1})").format(
					amount, remaining
				)
			)

		# Read first: past the commit below, an error leaves the refund reserved and Pending.
		settings = self.get_gateway_settings()
		split_refunds = self.allocate_split_refund(amount) if self.splits else None
		refund = frappe.get_doc(
			{
				"doctype": "Gateway Refund",
				"payment_request": self.name,
				"amount": amount,
				"reference": reference,
				"payment_entry": payment_entry,
				# None marks a plain refund, even on a split payment. Dumped, as version-16 refuses a list.
				"split_refunds": json.dumps([split_refund.as_row() for split_refund in split_refunds])
				if split_refunds
				else None,
			}
		).insert(ignore_permissions=True)
		# Committed before the slow gateway call, which releases the row lock: from here the Pending
		# refund holds its amount against any concurrent refund.
		frappe.db.commit()  # nosemgrep: frappe-manual-commit

		if refusal := self.dispatch_refund(settings, refund):
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
			raise refusal
		return refund

	def dispatch_refund(self, settings, refund, resend: bool = False) -> Exception | None:
		"""Send the refund and apply the answer. A refusal fails the refund and is returned, any other error
		is raised and keeps it Pending."""
		taken = None
		if refund.split_refunds:
			# Locked, as a webhook job's snapshot can predate the split lock. The commit frees the rows
			# before the slow gateway call.
			self.lock_row()
			taken = self.get_split_taken()
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
		try:
			result = self.send_refund(settings, refund, taken)
		except Exception as error:
			if not is_refusal(settings, error):
				raise
			start_answer_transaction()
			if resend and refund.split_refunds:
				self.hold_refused_resend(refund, error)
				return None
			return error if refund.mark_failed(str(error), getattr(error, "refund_id", None)) else None
		start_answer_transaction()
		refund.apply_gateway_result(result)
		return None

	def send_refund(self, settings, refund, taken: dict[str, int] | None = None) -> RefundResult:
		keywords = {}
		if settings.idempotent_refunds:
			keywords = {"idempotency_key": refund.name, "transaction_ref": self.gateway_transaction_ref}
		# Passed only with splits, so gateways without split support keep their signature.
		if split_refunds := frappe.parse_json(refund.split_refunds or "[]"):
			taken = taken or self.get_split_taken()
			keywords["split_refunds"] = [
				SplitRefund(**row, taken_minor=taken[row["split"]]) for row in split_refunds
			]
		result = settings.refund_payment(self.order_ref, flt(refund.amount), self.currency_code, **keywords)
		return RefundResult.model_validate(result or {})

	def allocate_split_refund(self, amount: float) -> list[SplitRefund] | None:
		self.lock_split_rows()
		if any(split.status == "Settled" for split in self.splits):
			raise SplitAlreadySettledError(
				_("This payment was already paid out, so it cannot be refunded through {0}").format(
					self.gateway
				)
			)

		# No split can give anything back, so the refund comes from the platform alone.
		if all(split.status == "Failed" for split in self.splits):
			return None

		currency = self.currency_code
		taken = self.get_split_taken()
		refunded_before = to_minor_units(self.refund_amount, currency) + to_minor_units(
			self.get_pending_refund_amount(), currency
		)
		takes = allocate_refund(
			to_minor_units(self.amount, currency),
			refunded_before,
			to_minor_units(amount, currency),
			# A Failed split may never have reached the payee, so it gives nothing back.
			[
				(0 if split.status == "Failed" else to_minor_units(split.amount, currency), taken[split.name])
				for split in self.splits
			],
		)
		# One row per split, zero takes included: the gateway may need the first payee's row for the
		# platform's part even when the payee gives nothing back.
		return [
			SplitRefund(split.name, split.account_id, take)
			for split, take in zip(self.splits, takes, strict=True)
		]

	def get_split_taken(self) -> dict[str, int]:
		"""Each split's share of every Processed and Pending refund, in minor units. Failed ones dropped out."""
		taken = defaultdict(int)
		for split_refunds in frappe.qb.get_query(
			"Gateway Refund",
			fields=["split_refunds"],
			filters={
				"payment_request": self.name,
				"status": ["!=", "Failed"],
				"split_refunds": ["is", "set"],
			},
			for_update=True,
		).run(pluck=True):
			for row in frappe.parse_json(split_refunds):
				taken[row["split"]] += row["amount_minor"]
		return taken

	@frappe.whitelist()
	def sync_refunds(self):
		# Not check_permission: it is skipped when an earlier save set flags.ignore_permissions.
		frappe.has_permission(self.doctype, "write", self, throw=True)
		self.update_pending_refunds()

	def update_pending_refunds(self):
		"""Ask the gateway about every Pending refund, for when a refund webhook never arrived."""
		settings = self.get_gateway_settings()
		self.settle_pending_refunds(settings)
		self.record_unknown_refunds(settings)

	def settle_pending_refunds(self, settings=None):
		settings = settings or self.get_gateway_settings()
		self.resend_unanswered_refunds(settings)
		for name in frappe.get_all(
			"Gateway Refund",
			filters={"payment_request": self.name, "status": "Pending", "refund_id": ["is", "set"]},
			pluck="name",
		):
			refund = frappe.get_doc("Gateway Refund", name)
			result = settings.get_refund_status(self.order_ref, refund.refund_id)
			if result:
				refund.apply_gateway_status(RefundResult.model_validate(result).status)

	def resend_unanswered_refunds(self, settings=None):
		"""The same key makes the gateway return the refund it already made, or make it now."""
		settings = settings or self.get_gateway_settings()
		if not settings.idempotent_refunds:
			return
		# A split payment resends under the lock a new refund takes, so a split cannot be released meanwhile.
		with fresh_named_lock(get_split_lock_name(self.name)) if self.splits else nullcontext():
			for name in frappe.get_all(
				"Gateway Refund",
				filters={
					"payment_request": self.name,
					"status": "Pending",
					"refund_id": ["is", "not set"],
					# Held after a refused resend: it waits for a person.
					"error": ["is", "not set"],
				},
				pluck="name",
			):
				if self.dispatch_refund(settings, frappe.get_doc("Gateway Refund", name), resend=True):
					frappe.clear_last_message()
				# PayU may refuse a resend of a refund it took, so a later error must not roll back this answer.
				if self.splits:
					frappe.db.commit()  # nosemgrep: frappe-manual-commit

	def hold_refused_resend(self, refund, error: Exception):
		"""The gateway may have taken the first send and refuse only the repeat, as PayU does with the same
		`var2`. Failing the refund would free its share for a second refund, so it stays Pending, is not sent
		again, and waits for a person."""
		frappe.clear_last_message()
		refund.db_set("error", str(error))
		# Committed first, so neither the log nor the alert can roll back the hold and send it again.
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		title = _("Split refund {0} was refused when sent again").format(refund.name)
		frappe.log_error(
			title=title, message=str(error), reference_doctype=refund.doctype, reference_name=refund.name
		)
		self.alert_system_managers(
			title,
			_(
				"{0} refused split refund {1} of payment request {2} when it was sent again: {3}. It stays"
				" Pending and is not sent again. Check the refund on the gateway's dashboard."
			).format(self.gateway, refund.name, self.name, error),
		)

	def record_unknown_refunds(self, settings):
		"""Record refunds raised outside this app whose webhook never arrived."""
		results = [
			RefundResult.model_validate(result) for result in settings.list_refunds(self.order_ref) or []
		]
		if not results:
			return
		# Under the lock, so a refund webhook recording the same refund meanwhile is seen here.
		self.lock_row()
		# One of our refunds still waiting for its id may be among them; recording it now would count it twice.
		if self.has_unanswered_refunds():
			return
		for result in results:
			if result.refund_id and not self.find_refund(result.refund_id):
				self.record_external_refund(result.refund_id, result.amount).apply_gateway_status(
					result.status
				)

	def find_refund(self, refund_id: str):
		"""Locking reads, so a refund another worker recorded after this transaction's snapshot is found."""
		name = frappe.db.get_value("Gateway Refund", {"refund_id": refund_id}, "name", for_update=True)
		return frappe.get_doc("Gateway Refund", name, for_update=True) if name else None

	def has_unanswered_refunds(self) -> bool:
		return bool(
			frappe.db.get_value(
				"Gateway Refund",
				{"payment_request": self.name, "refund_id": ["is", "not set"], "status": "Pending"},
				"name",
				for_update=True,
			)
		)

	def record_external_refund(self, refund_id: str, amount: float):
		"""Record a refund raised outside this app, e.g. from the gateway's dashboard."""
		return frappe.get_doc(
			{
				"doctype": "Gateway Refund",
				"payment_request": self.name,
				"refund_id": refund_id,
				"amount": amount,
			}
		).insert(ignore_permissions=True)

	def get_refund_for_payment_entry(self, payment_entry: str):
		name = frappe.db.get_value(
			"Gateway Refund",
			{"payment_entry": payment_entry, "status": ["!=", "Failed"]},
			"name",
			for_update=True,
		)
		return frappe.get_doc("Gateway Refund", name, for_update=True) if name else None

	def add_processed_refund(self, refund):
		self.lock_row()
		precision = get_minor_unit_exponent(self.currency_code)
		self.refund_amount = flt(flt(self.refund_amount, precision) + flt(refund.amount), precision)
		self.append_refund_id(refund.refund_id)
		self.status = self.resolve_refund_status()
		self.save(ignore_permissions=True)

	def get_refund_summary(self) -> dict:
		return {"refund_amount": self.refund_amount, "status": self.status, "refund_id": self.refund_id}

	def append_refund_id(self, refund_id: str | None):
		if not refund_id:
			return
		existing_ids = [entry for entry in (self.refund_id or "").split(",") if entry]
		existing_ids.append(refund_id)
		self.refund_id = ",".join(existing_ids)

	def get_refunded_payment_entries(self) -> list[str]:
		"""Payment Entries refunded before Gateway Refund kept the ledger."""
		return [entry for entry in (self.refund_payment_entries or "").split(",") if entry]

	def apply_webhook_status(
		self, status: str, event_id: str | None = None, transaction_ref: str | None = None
	) -> bool:
		self.lock_row()

		if event_id and self.last_webhook_event_id == event_id:
			return False
		# Kept even when a status sync settled the request first: some gateways (M-Pesa) name the
		# settled payment only in their webhook, and refunds need it.
		if status == "Paid" and transaction_ref and not self.gateway_transaction_ref:
			self.db_set("gateway_transaction_ref", transaction_ref)
		if self.status != "Pending":
			return False
		if status not in WEBHOOK_WRITABLE_STATUSES:
			return False

		self.status = status
		self.last_webhook_event_id = event_id
		self.save(ignore_permissions=True)
		return True


def get_split_lock_name(payment_request: str) -> str:
	return f"bwh_split_{payment_request}"


def sync_splits():
	"""Hourly: confirm Pending splits and release the Held ones that are due."""
	split = frappe.qb.DocType("Gateway Payment Split")
	request = frappe.qb.DocType("Gateway Payment Request")
	requests = (
		frappe.qb.from_(split)
		.join(request)
		.on(split.parent == request.name)
		.select(split.parent)
		.distinct()
		# A checkout that was never paid keeps Pending splits with no hold_until for good.
		.where(split.hold_until.isnotnull())
		.where(
			(split.status == "Pending")
			# A split the gateway failed for good, or one on a payment refunded in full, has nothing left.
			| ((split.status == "Failed") & (split.gateway_status == UNCONFIRMED_SPLIT_STATUS))
			| (
				(split.status == "Held")
				& (split.hold_until <= now_datetime())
				& (request.status != "Refunded")
			)
		)
		.run(pluck=True)
	)
	# First, so a refund that settles now no longer holds back a release: a split refund, or any refund on a
	# request with splits to release, such as one raised from the gateway's dashboard. Split refunds the
	# gateway did not answer for are sent again under their own name.
	run_on_requests(
		frappe.get_all(
			"Gateway Refund",
			filters={"status": "Pending"},
			or_filters={"split_refunds": ["is", "set"], "payment_request": ["in", requests]},
			pluck="payment_request",
			distinct=True,
		),
		"update_pending_refunds",
	)
	run_on_requests(requests, "update_splits")


def get_system_manager_emails() -> list[str]:
	users = frappe.get_all(
		"Has Role", filters={"role": "System Manager", "parenttype": "User"}, pluck="parent"
	)
	return frappe.get_all(
		"User",
		filters={"name": ["in", [*users, "Administrator"]], "enabled": 1, "email": ["is", "set"]},
		pluck="email",
	)


def run_on_requests(requests: list[str], method: str):
	"""One request's failure is logged and must not stop the others."""
	for name in requests:
		try:
			getattr(frappe.get_doc("Gateway Payment Request", name), method)()
		except Exception:
			frappe.log_error(
				title=_("Could not run {0} on {1}").format(method, name),
				reference_doctype="Gateway Payment Request",
				reference_name=name,
			)


def start_answer_transaction():
	"""The gateway's answer is applied in a transaction whose first read is its lock.

	Under MariaDB's snapshot isolation, a lock on a row another worker changed after an earlier read in
	the transaction fails it, and the refund the gateway just made would stay unrecorded. A no-op inside
	`without_commits()`, where such a failure retries the webhook job instead.
	"""
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


def is_refusal(settings, error: Exception) -> bool:
	"""A gateway without idempotency keys cannot be asked again, so any error fails its refund."""
	return not settings.idempotent_refunds or isinstance(error, GatewayRefusedError)


def get_original_payment_entry(payment_entry: str | int) -> str:
	"""Key the refund ledger on the first entry, so an amendment cannot refund twice.

	Returns `str`: an autoincrement `int` name would never match the comma-joined ledger.
	"""
	name = payment_entry
	while amended_from := frappe.db.get_value("Payment Entry", name, "amended_from"):
		name = amended_from
	return cstr(name)


def refund_on_payment_entry(doc, method=None):
	if doc.payment_type != "Pay" or not doc.reference_no:
		return

	request_name = frappe.db.get_value(
		"Gateway Payment Request",
		{"order_ref": doc.reference_no, "status": ["in", REFUNDABLE_STATUSES]},
		"name",
	)
	if not request_name:
		return

	payment_request = frappe.get_doc("Gateway Payment Request", request_name)
	# A supplier payment can share the reference_no by chance; the Mode of Payment must match too.
	if doc.mode_of_payment != payment_request.gateway:
		return

	payment_request.refund(flt(doc.paid_amount), payment_entry=doc.name)
