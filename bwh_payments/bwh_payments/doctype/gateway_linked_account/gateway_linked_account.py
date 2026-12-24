# Copyright (c) 2026, Build With Hussain and contributors
# For license information, please see license.txt

import json

import frappe
from frappe import _
from frappe.model.document import Document

from bwh_payments.base_class import ONBOARDING_INCOMPLETE, LinkedAccountState
from bwh_payments.bwh_payments.utils import get_gateway_settings


class GatewayLinkedAccount(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		account_id: DF.Data | None
		bank_account_last4: DF.Data | None
		bank_name: DF.Data | None
		gateway: DF.Link
		gateway_reference: DF.JSON | None
		gateway_status: DF.Data | None
		ref_docname: DF.DynamicLink
		ref_doctype: DF.Link
		requirements: DF.JSON | None
		status: DF.Literal["Pending", "Active", "Needs Clarification", "Suspended"]
	# end: auto-generated types

	def validate(self):
		if self.is_new() and not get_gateway_settings(self.gateway).split_currencies():
			frappe.throw(_("{0} cannot split payments").format(frappe.bold(self.gateway)))
		if self.status == "Active" and not self.account_id:
			frappe.throw(_("An Active linked account needs the payee's Account ID on the gateway"))
		self.validate_one_active_account()

	def validate_one_active_account(self):
		if self.status != "Active":
			return
		if frappe.db.exists(
			"Gateway Linked Account",
			{
				"gateway": self.gateway,
				"ref_doctype": self.ref_doctype,
				"ref_docname": self.ref_docname,
				"status": "Active",
				"name": ("!=", self.name),
			},
		):
			frappe.throw(
				_("{0} already has an Active account on {1}").format(
					frappe.bold(self.ref_docname), frappe.bold(self.gateway)
				)
			)

	def save_gateway_reference(self, reference: dict):
		"""Committed at once: an id the gateway assigned must survive a later onboarding step that fails."""
		self.db_set("gateway_reference", json.dumps(reference))
		frappe.db.commit()  # nosemgrep: frappe-manual-commit

	def save_bank_account(self, bank_name: str | None, account_number: str):
		"""Enough for the payee to know the account by. Committed at once: the gateway already pays into
		it, so a status check that fails next must not bring the old one back."""
		self.db_set({"bank_name": bank_name, "bank_account_last4": account_number[-4:]})
		frappe.db.commit()  # nosemgrep: frappe-manual-commit

	def update_from_gateway(self):
		# The gateway may hold half of it, which reads as in review. Only a full submission clears the mark.
		if self.gateway_status == ONBOARDING_INCOMPLETE:
			return
		state = get_gateway_settings(self.gateway).get_linked_account_state(self)
		if state is None:
			return
		state = LinkedAccountState.model_validate(state)
		self.update(
			{
				"status": state.status,
				"gateway_status": state.gateway_status,
				# Dumped, as version-16 refuses a list.
				"requirements": json.dumps(state.requirements),
				"account_id": state.account_id or self.account_id,
			}
		)
		self.save(ignore_permissions=True)


def sync_linked_accounts():
	"""Hourly: follow payees through onboarding until the gateway activates them."""
	for name in frappe.get_all(
		"Gateway Linked Account", filters={"status": ["in", ("Pending", "Needs Clarification")]}, pluck="name"
	):
		try:
			frappe.get_doc("Gateway Linked Account", name).update_from_gateway()
		except Exception:
			frappe.log_error(
				title=_("Could not sync linked account {0}").format(name),
				reference_doctype="Gateway Linked Account",
				reference_name=name,
			)
