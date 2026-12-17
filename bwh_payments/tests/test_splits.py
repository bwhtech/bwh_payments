# Copyright (c) 2026, Build With Hussain and contributors
# See license.txt

import frappe
from frappe.tests import IntegrationTestCase

from bwh_payments.bwh_payments.utils import named_lock


def is_free(name: str) -> bool:
	return frappe.db.sql("SELECT IS_FREE_LOCK(%s)", (name,))[0][0] == 1


class TestNamedLock(IntegrationTestCase):
	def test_the_lock_is_held_inside_and_free_after(self):
		with named_lock("t"):
			self.assertFalse(is_free("t"))
		self.assertTrue(is_free("t"))

		with self.assertRaises(ValueError), named_lock("t"):
			raise ValueError
		self.assertTrue(is_free("t"))
