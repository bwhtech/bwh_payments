# Copyright (c) 2026, Build With Hussain and contributors
# For license information, please see license.txt

# import frappe
from frappe.model.document import Document


class GatewayPaymentSplit(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		account_id: DF.Data | None
		amount: DF.Currency
		gateway_status: DF.Data | None
		hold_days: DF.Int
		hold_until: DF.Datetime | None
		linked_account: DF.Link
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		reversed_amount: DF.Currency
		status: DF.Literal["Pending", "Held", "Settled", "Reversed", "Failed"]
		transfer_id: DF.Data | None
	# end: auto-generated types
