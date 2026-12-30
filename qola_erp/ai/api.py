# Copyright (c) 2026, jvx and contributors
# For license information, please see license.txt

"""Qola 智能助手对外白名单接口。"""

from __future__ import annotations

import json

import frappe
from frappe import _

from qola_erp.ai.client import QolaAIError, run_chat
from qola_erp.qola_erp.doctype.qola_ai_settings.qola_ai_settings import get_client_boot_config


def _parse_json_arg(raw, default):
	"""安全解析前端传入的 JSON 字符串或原生对象。"""
	if raw is None:
		return default
	if isinstance(raw, (dict, list)):
		return raw
	if isinstance(raw, str) and raw.strip():
		try:
			parsed = json.loads(raw)
			if isinstance(parsed, type(default)):
				return parsed
		except ValueError:
			return default
	return default


@frappe.whitelist()
def get_config() -> dict:
	"""返回当前用户可用的轻量 AI 配置状态（走 Redis 缓存，绝不包含 API Key）。"""
	if frappe.session.user == "Guest":
		frappe.throw(_("请先登录后再使用智能助手。"), frappe.PermissionError)
	return get_client_boot_config()


@frappe.whitelist()
def chat(
	message: str,
	history: str | list | None = None,
	page_context: str | dict | None = None,
	request_id: str | None = None,
) -> dict:
	"""智能助手主对话接口（仅限已登录后台用户）。"""
	if frappe.session.user == "Guest":
		frappe.throw(_("请先登录后再使用智能助手。"), frappe.PermissionError)

	text = (message or "").strip()
	if not text:
		return {"ok": False, "error": _("请输入你想咨询或操作的内容。")}
	if len(text) > 3000:
		return {"ok": False, "error": _("单次输入内容过长，请精简至 3000 字以内。")}

	parsed_history = _parse_json_arg(history, [])
	parsed_context = _parse_json_arg(page_context, {})

	try:
		result = run_chat(
			message=text,
			history=parsed_history,
			page_context=parsed_context,
			request_id=(request_id or "").strip() or None,
		)
		return {"ok": True, **result}
	except QolaAIError as exc:
		return {"ok": False, "error": str(exc)}
