import re
from contextlib import contextmanager
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import frappe
from frappe import _
from frappe.model.base_document import get_controller
from frappe.utils.caching import redis_cache

from bwh_payments.base_class import PaymentGatewayBase

LANGUAGE_SEGMENT = re.compile(r"^[a-z]{2}(-[A-Za-z]{2})?$")


@redis_cache(ttl=60 * 60)
def get_available_payment_modes() -> list[str]:
	return frappe.get_all("Payment Gateway Profile", filters={"enabled": 1}, pluck="name")


def resolve_payment_mode(payment_mode: str) -> str | None:
	requested = (payment_mode or "").strip().casefold()
	if not requested:
		return None
	for gateway in get_available_payment_modes():
		if gateway.casefold() == requested:
			return gateway
	return None


def get_localised_url(url: str) -> str:
	language = frappe.local.lang
	if not (url and language):
		return url

	parts = urlsplit(url)
	segments = parts.path.split("/")
	if len(segments) < 2 or not LANGUAGE_SEGMENT.match(segments[1]) or segments[1] == language:
		return url

	segments[1] = language
	return urlunsplit((parts.scheme, parts.netloc, "/".join(segments), parts.query, parts.fragment))


def add_reference_id(url: str, reference: str | None) -> str:
	"""Localise a return URL and append `reference_id`, which storefronts read to find the request."""
	parts = urlsplit(get_localised_url(url))
	query = [*parse_qsl(parts.query), ("reference_id", reference or "")]
	return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def get_gateway_settings(gateway: str):
	"""The `<Gateway> Gateway Settings` Single behind a Payment Gateway Profile."""
	return frappe.get_cached_doc(
		frappe.get_cached_value("Payment Gateway Profile", gateway, "gateway_settings")
	)


def supports_splits(gateway: str, currency: str, amount: float | None = None) -> bool:
	"""With `amount`, also whether the gateway accepts a split that small."""
	if gateway not in get_available_payment_modes():
		return False
	settings = get_gateway_settings(gateway)
	return currency.strip().upper() in settings.split_currencies() and (
		amount is None or amount >= settings.minimum_split_amount
	)


def get_split_gateways() -> list[str]:
	"""Enabled gateways that can split a payment, in at least one currency."""
	return [
		gateway
		for gateway in get_available_payment_modes()
		if get_gateway_settings(gateway).split_currencies()
	]


def get_gateway_settings_doctypes() -> list[str]:
	"""Every `<Gateway> Gateway Settings` Single on the site, including another app's gateways."""
	doctypes = frappe.get_all(
		"DocType", filters={"issingle": 1, "name": ("like", "% Gateway Settings")}, pluck="name"
	)
	return [doctype for doctype in doctypes if is_gateway_settings(doctype)]


def is_gateway_settings(doctype: str) -> bool:
	try:
		controller = get_controller(doctype)
	except ImportError:
		# A DocType whose app was removed, or whose code is on another branch, must not break every
		# screen that lists gateways. Logged to the file log: this runs on every checkout.
		frappe.logger("bwh_payments").warning(f"Skipped {doctype}: its controller could not be imported")
		return False
	return issubclass(controller, PaymentGatewayBase)


def supports_currency(settings, currency: str) -> bool:
	supported = settings.supported_currencies()
	return supported is None or currency.strip().upper() in supported


@contextmanager
def run_as_administrator():
	"""Settling an order downstream needs a real user. Restored after, so a worker does not stay Administrator.

	`set_user` overwrites the session's sid and data, and a web request saves that session back when it
	ends, so the whole session is restored in place. Otherwise a signed-in shopper is logged out.
	"""
	session = frappe._dict(frappe.local.session)
	try:
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser
		yield
	finally:
		frappe.set_user(session.user)  # nosemgrep: frappe-setuser
		frappe.local.session.update(session)


@contextmanager
def without_commits():
	"""Turn commits into no-ops, such as the one `create_request_log` makes after every gateway call.

	Rollback is a no-op inside it too, except to a savepoint.
	"""
	frappe.db._disable_transaction_control += 1
	try:
		yield
	finally:
		frappe.db._disable_transaction_control -= 1


def reload_for_update(doc):
	"""Lock the row and load what is committed now.

	A plain read keeps the transaction's first snapshot under REPEATABLE READ, so values another worker
	committed since would stay hidden. A locking read is a current read.
	"""
	for_update = doc.flags.for_update
	doc.flags.for_update = True
	try:
		doc.reload()
	finally:
		doc.flags.for_update = for_update


def is_local_path(url: str | None) -> bool:
	"""A path on this site. Browsers read `//host` and `/\\host` as another site."""
	if not url or not url.startswith("/") or url.startswith(("//", "/\\")):
		return False
	parts = urlsplit(url)
	return not (parts.scheme or parts.netloc)


def acquire_named_lock(name: str, timeout: int):
	"""A MariaDB named lock: unlike a row lock it survives the commits `create_request_log` makes."""
	if not frappe.db.sql("SELECT GET_LOCK(%s, %s)", (name, timeout))[0][0]:
		frappe.throw(_("Another payment attempt for this order is in progress. Please wait and retry."))


def release_named_lock(name: str):
	frappe.db.sql("SELECT RELEASE_LOCK(%s)", (name,))


@contextmanager
def named_lock(name: str, timeout: int = 30):
	acquire_named_lock(name, timeout)
	try:
		yield
	finally:
		release_named_lock(name)


@contextmanager
def fresh_named_lock(name: str, timeout: int = 30):
	"""A named lock whose reads see everything committed before it was taken.

	At REPEATABLE READ a transaction keeps the snapshot of its first read, which can predate another
	session's work under the same lock. The commit on entry starts a fresh one; the commit on success keeps
	the work done under the lock before it is released.
	"""
	with named_lock(name, timeout):
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		yield
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
