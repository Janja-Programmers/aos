"""Unified content translation API. Replaces Chat-specific translate_message."""
from __future__ import annotations
import frappe
from aos.api.shared.transport import execute_endpoint
from aos.services.translation.service import (
    translate_content_impl, translate_batch_impl,
    get_translation_status_impl, get_translation_languages_impl,
)

@frappe.whitelist(allow_guest=True, methods=["POST"])
def translate_content(**kwargs):
    return execute_endpoint(translate_content_impl, kwargs)

@frappe.whitelist(allow_guest=True, methods=["POST"])
def translate_batch(**kwargs):
    return execute_endpoint(translate_batch_impl, kwargs)

@frappe.whitelist(allow_guest=True, methods=["GET"])
def get_translation_status(**kwargs):
    return execute_endpoint(get_translation_status_impl, kwargs)

@frappe.whitelist(allow_guest=True, methods=["GET"])
def get_translation_languages(**kwargs):
    return execute_endpoint(get_translation_languages_impl, kwargs)
