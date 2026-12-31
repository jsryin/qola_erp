# Copyright (c) 2026, jvx and contributors
# For license information, please see license.txt

"""Qola 智能助手对外白名单接口。"""

from __future__ import annotations

import json
from collections.abc import Iterator

import frappe
from frappe import _
from werkzeug.wrappers import Response

from qola_erp.ai.client import QolaAIError, get_validated_ai_settings, run_chat, stream_chat
from qola_erp.ai.stream import build_sse_response, safe_log_error
from qola_erp.qola_erp.doctype.qola_ai_settings.qola_ai_settings import get_client_boot_config

MAX_MESSAGE_LENGTH = 3000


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


def _ensure_authenticated() -> None:
	"""限制智能助手接口仅允许已登录后台用户访问。"""
	if frappe.session.user == "Guest":
		frappe.throw(_("请先登录后再使用智能助手。"), frappe.PermissionError)


def _prepare_chat_inputs(
	message: str,
	history: str | list | None,
	page_context: str | dict | None,
) -> tuple[str | None, list, dict, str | None]:
	"""统一校验并解析对话入参，返回 (text, history, page_context, error_msg)。"""
	text = (message or "").strip()
	if not text:
		return None, [], {}, _("请输入你想咨询或操作的内容。")
	if len(text) > MAX_MESSAGE_LENGTH:
		return None, [], {}, _("单次输入内容过长，请精简至 3000 字以内。")

	return text, _parse_json_arg(history, []), _parse_json_arg(page_context, {}), None


@frappe.whitelist()
def get_config() -> dict:
	"""返回当前用户可用的轻量 AI 配置状态（走 Redis 缓存，绝不包含 API Key）。"""
	_ensure_authenticated()
	return get_client_boot_config()


@frappe.whitelist()
def chat(
	message: str,
	history: str | list | None = None,
	page_context: str | dict | None = None,
	request_id: str | None = None,
) -> dict:
	"""智能助手同步对话接口（保留向后兼容，仅限已登录后台用户）。"""
	_ensure_authenticated()

	text, parsed_history, parsed_context, err_msg = _prepare_chat_inputs(
		message=message,
		history=history,
		page_context=page_context,
	)
	if err_msg or not text:
		return {"ok": False, "error": err_msg or _("请输入你想咨询或操作的内容。")}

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


@frappe.whitelist(methods=["POST"])
def chat_stream(
	message: str,
	history: str | list | None = None,
	page_context: str | dict | None = None,
) -> Response:
	"""智能助手流式对话接口（SSE 实时推送进度状态、正文增量与最终页面动作）。"""
	_ensure_authenticated()

	text, parsed_history, parsed_context, err_msg = _prepare_chat_inputs(
		message=message,
		history=history,
		page_context=page_context,
	)
	if err_msg or not text:
		return build_sse_response([{"type": "error", "error": err_msg or _("请输入你想咨询或操作的内容。")}])

	try:
		settings = get_validated_ai_settings()
	except QolaAIError as exc:
		return build_sse_response([{"type": "error", "error": str(exc)}])

	def _events() -> Iterator[dict]:
		try:
			yield from stream_chat(
				message=text,
				history=parsed_history,
				page_context=parsed_context,
				settings=settings,
			)
		except QolaAIError as exc:
			yield {"type": "error", "error": str(exc)}
		except Exception:
			safe_log_error(title="Qola AI 流式对话未预期异常", message=frappe.get_traceback())
			yield {"type": "error", "error": _("智能助手处理请求时发生异常，请稍后重试。")}

	return build_sse_response(_events())
