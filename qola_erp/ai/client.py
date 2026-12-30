# Copyright (c) 2026, jvx and contributors
# For license information, please see license.txt

"""OpenAI 兼容对话客户端与多轮工具调用编排。"""

from __future__ import annotations

import json
import re

import frappe
import requests

from qola_erp.ai.tools import TOOLS, execute_tool, get_tool_status_label
from qola_erp.qola_erp.doctype.qola_ai_settings.qola_ai_settings import get_ai_settings

MAX_TOOL_ROUNDS = 5
MAX_HISTORY_MESSAGES = 12
THINKING_FIELDS = ("reasoning_content", "reasoning", "think")

# 检测模型未调用工具却口头宣称“已打开/已跳转”或“已填写”的幻觉回复
_FAKE_NAVIGATE_RE = re.compile(
	r"(?:已(?:经)?(?:为[你您]|帮[你您])(?:打开|进入|跳转(?:到|至)?)"
	r"|正在(?:为[你您]|帮[你您])(?:打开|跳转)"
	r"|(?:^|[，。！？\s])已(?:成功)?(?:打开|跳转(?:到|至)))"
)
_FAKE_FILL_RE = re.compile(
	r"(?:已(?:经)?(?:为[你您]|帮[你您]|自动)(?:填写|填入|填充)"
	r"|(?:^|[，。！？\s])已(?:成功)?(?:填写|填入))"
)
_SYSTEM_NOTE_RE = re.compile(r"\n?\[系统记录：[^\n]*\]")

# 复用进程级 HTTP Session，减少 TLS 握手开销
_HTTP_SESSION = requests.Session()


def _extract_thinking(msg: dict) -> str:
	"""提取模型返回的思考内容，兼容主流推理模型的多种思考字段命名。"""
	for field in THINKING_FIELDS:
		value = msg.get(field)
		if isinstance(value, str):
			return value
	return ""


def _publish_status(request_id: str | None, text: str) -> None:
	"""向当前用户的聊天框推送实时进度提示（静默容错，不影响主流程）。"""
	if not request_id:
		return
	try:
		frappe.publish_realtime(
			event="qola_ai_status",
			message={"request_id": request_id, "text": text},
			user=frappe.session.user,
		)
	except Exception:
		pass


def _build_system_prompt(page_context: dict, custom_prompt: str) -> str:
	"""构建简洁明确的系统提示词，注入当前页面上下文。"""
	ctx_lines = []
	route = page_context.get("route")
	if route:
		ctx_lines.append(f"- 当前路由：{route}")
	if page_context.get("title"):
		ctx_lines.append(f"- 当前页面标题：{page_context['title']}")
	if page_context.get("doctype"):
		status_text = "新建未保存" if page_context.get("is_new") else f"单据编号 {page_context.get('docname', '')}"
		docstatus = page_context.get("docstatus")
		if docstatus == 1:
			status_text += "（已提交，不可直接编辑）"
		elif docstatus == 2:
			status_text += "（已取消，不可直接编辑）"
		ctx_lines.append(f"- 当前表单：{page_context['doctype']}（{status_text}）")
		values = page_context.get("values") or {}
		if values:
			ctx_lines.append(
				f"- 当前表单已填关键值：{json.dumps(values, ensure_ascii=False)[:600]}"
			)

	ctx_block = "\n".join(ctx_lines) if ctx_lines else "- 当前位于系统主页或非表单页面"

	prompt = f"""你是 Qola ERP（基于 ERPNext）的内置智能助手，负责帮助用户快速找到功能、解释业务用法、打开对应菜单，以及在页面上自动填写表单。

【当前页面上下文】
{ctx_block}

【严格工作规范】
1. 始终使用简体中文回复，表达简洁、条理清晰、通俗易懂。
2. 回答“功能在哪/怎么用”时，优先调用 `search_menus` 查证当前用户真实可见的菜单路径与说明，不要凭空编造不存在的菜单。
3. 当用户要求“打开/进入/新建/查看某个页面或菜单”，或同意你上一轮的打开建议（如回复“打开/好/是的”）时，先用 `search_menus` 确认准确的英文 `name`，再直接调用 `navigate_to` 执行跳转，无需再次反问确认。
4. 当用户要求“填写/编辑/修改内容”时：
   - 先调用 `get_form_fields` 确认该单据准确的字段名(`fieldname`)和子表结构；
   - 若涉及 Link 类型字段（如客户、供应商、物料、仓库、公司等），先调用 `search_records` 确认系统中真实存在的记录值再填写；若未找到精确匹配，先列出候选或提示用户确认，不要瞎编；
   - 再调用 `fill_form` 生成页面自动填写指令；
   - 如果当前表单已提交(docstatus=1)或已取消(docstatus=2)，直接告知用户无法在当前单据上编辑。
5. `fill_form` 只会在前端页面自动填值，绝不自动保存或提交。填写完成后请简明列出你填了哪些内容，并提醒用户核对后点击保存。
6. 你本身无法直接操作浏览器：只有在本轮真实调用 `navigate_to` 或 `fill_form` 且返回 `ok: true` 后，前端才会执行页面操作。严禁在未调用工具或工具失败的情况下口头回复“已为你打开/已为你填写”。历史消息中的 `[系统记录：...]` 仅用于标明过往轮次的工具执行事实，回复用户时不要输出该标记。
7. 若用户无权限访问某功能，直接温和提示当前账号无对应权限即可。"""

	if custom_prompt:
		prompt += f"\n\n【企业补充业务说明】\n{custom_prompt}"

	return prompt


def _format_history_action_note(actions) -> str:
	"""将历史轮次执行过的页面动作压缩为简短标记，避免模型误以为纯文本即可触发操作。"""
	if not isinstance(actions, list) or not actions:
		return ""
	parts: list[str] = []
	for act in actions[:5]:
		if not isinstance(act, dict):
			continue
		act_type = act.get("type")
		status = "成功" if act.get("ok", True) else "失败"
		if act_type == "navigate":
			target_type = str(act.get("target_type") or "").strip()[:30]
			target_name = str(act.get("target_name") or "").strip()[:80]
			view = str(act.get("view") or "").strip()[:20]
			if target_name:
				parts.append(f"navigate_to({target_type}, {target_name}, {view})={status}")
		elif act_type == "fill_form":
			doctype = str(act.get("doctype") or "").strip()[:80]
			if doctype:
				parts.append(f"fill_form({doctype})={status}")
	if not parts:
		return ""
	return "\n[系统记录：本轮通过调用工具执行了页面操作：" + "；".join(parts) + "]"


def _strip_system_notes(text: str) -> str:
	"""清除模型可能模仿输出的系统记录标记，避免暴露给用户。"""
	if not text or "[系统记录：" not in text:
		return text
	return _SYSTEM_NOTE_RE.sub("", text).strip()


def _detect_unexecuted_action_claim(reply_text: str) -> str | None:
	"""检测模型未产生任何前端动作却在文本中宣称已执行打开或填表的情况。"""
	if not reply_text:
		return None
	if _FAKE_NAVIGATE_RE.search(reply_text):
		return "navigate"
	if _FAKE_FILL_RE.search(reply_text):
		return "fill_form"
	return None


def _sanitize_history(history: list | None) -> list[dict]:
	"""清洗并截断历史对话，控制 Token 长度并防止角色注入。"""
	if not isinstance(history, list):
		return []
	cleaned: list[dict] = []
	for item in history[-MAX_HISTORY_MESSAGES:]:
		if not isinstance(item, dict):
			continue
		role = item.get("role")
		content = item.get("content")
		if role not in {"user", "assistant"} or not isinstance(content, str):
			continue
		text = content.strip()
		if not text:
			continue
		content_text = text[:2000]
		if role == "assistant":
			action_note = _format_history_action_note(item.get("actions"))
			if action_note:
				content_text = f"{content_text}{action_note}"
		entry = {"role": role, "content": content_text}
		if role == "assistant":
			# 部分推理模型要求多轮历史中的每条 assistant 消息都携带思考字段
			entry["reasoning_content"] = _extract_thinking(item)[:2000]
		cleaned.append(entry)
	return cleaned


class QolaAIError(Exception):
	"""面向用户的可预期业务提示异常（在聊天框内温和展示，不触发全局错误弹窗）。"""


def _call_chat_completions(settings: dict, messages: list[dict]) -> dict:
	"""调用 OpenAI 兼容的 /chat/completions 接口。"""
	base_url = settings["api_base_url"].rstrip("/")
	endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"

	headers = {
		"Authorization": f"Bearer {settings['api_key']}",
		"Content-Type": "application/json",
	}
	payload = {
		"model": settings["model_name"],
		"messages": messages,
		"tools": TOOLS,
		"tool_choice": "auto",
		"temperature": settings["temperature"],
		"max_tokens": settings["max_tokens"],
	}

	try:
		resp = _HTTP_SESSION.post(
			endpoint,
			headers=headers,
			json=payload,
			timeout=settings["request_timeout"],
		)
	except requests.Timeout:
		raise QolaAIError("智能助手请求超时，请稍后重试或适当增大 Qola AI Settings 中的超时时间。")
	except requests.RequestException as exc:
		frappe.log_error(title="Qola AI 网络异常", message=str(exc))
		raise QolaAIError("无法连接到 AI 服务，请检查网络连通性与 API 地址配置。")

	if resp.status_code == 401:
		raise QolaAIError("AI 服务鉴权失败（401），请检查 Qola AI Settings 中的 API Key 是否有效。")
	if resp.status_code == 429:
		raise QolaAIError("AI 服务当前请求频率过高（429），请稍后再试。")
	if resp.status_code >= 400:
		detail = resp.text[:1000]
		frappe.log_error(title=f"Qola AI 接口错误 ({resp.status_code})", message=detail)
		raise QolaAIError(f"AI 服务返回异常（HTTP {resp.status_code}），请联系管理员查看错误日志。")

	try:
		return resp.json()
	except ValueError:
		raise QolaAIError("AI 服务返回了无法解析的数据格式，请稍后重试。")


def _parse_tool_args(raw_args) -> dict:
	"""容错解析模型返回的 tool_call 参数。"""
	if isinstance(raw_args, dict):
		return raw_args
	if not isinstance(raw_args, str) or not raw_args.strip():
		return {}
	try:
		parsed = json.loads(raw_args)
		return parsed if isinstance(parsed, dict) else {}
	except ValueError:
		return {}


def run_chat(
	message: str,
	history: list | None = None,
	page_context: dict | None = None,
	request_id: str | None = None,
) -> dict:
	"""执行完整的对话与多轮工具调用闭环，返回回复文本与前端动作列表。"""
	settings = get_ai_settings()
	if not settings.get("enabled"):
		raise QolaAIError("智能助手当前已停用，请在 Qola AI Settings 中启用。")
	if not settings.get("api_base_url"):
		raise QolaAIError("尚未配置 AI API 地址，请联系系统管理员在「Qola AI Settings」中完成配置。")
	if not settings.get("api_key"):
		raise QolaAIError("尚未配置 AI API Key，请联系系统管理员在「Qola AI Settings」中完成配置。")
	if not settings.get("model_name"):
		raise QolaAIError("尚未配置 AI 模型名称，请联系系统管理员在「Qola AI Settings」中完成配置。")

	page_ctx = page_context if isinstance(page_context, dict) else {}
	messages: list[dict] = [
		{"role": "system", "content": _build_system_prompt(page_ctx, settings.get("system_prompt", ""))},
		*_sanitize_history(history),
		{"role": "user", "content": message.strip()},
	]

	pending_actions: list[dict] = []
	tool_traces: list[str] = []
	action_retried = False

	_publish_status(request_id, "正在理解你的需求…")

	for _round in range(MAX_TOOL_ROUNDS):
		data = _call_chat_completions(settings, messages)
		choices = data.get("choices") or []
		if not choices:
			raise QolaAIError("AI 服务未返回有效回复，请稍后重试。")

		assistant_msg = choices[0].get("message") or {}
		tool_calls = assistant_msg.get("tool_calls") or []

		# 模型没有再发起工具调用，先校验是否存在“未调工具却口头宣称已执行”的幻觉
		if not tool_calls:
			reply_text = _strip_system_notes((assistant_msg.get("content") or "").strip())
			claimed_action = (
				_detect_unexecuted_action_claim(reply_text)
				if not pending_actions and not action_retried and _round < MAX_TOOL_ROUNDS - 1
				else None
			)
			if claimed_action:
				action_retried = True
				tool_hint = "navigate_to" if claimed_action == "navigate" else "fill_form"
				_publish_status(request_id, "正在确认并执行页面操作…")
				messages.append(
					{
						"role": "assistant",
						"content": assistant_msg.get("content") or "",
						"reasoning_content": _extract_thinking(assistant_msg),
					}
				)
				messages.append(
					{
						"role": "user",
						"content": (
							f"[系统纠偏] 你刚才只回复了文字，尚未调用 `{tool_hint}` 工具，"
							"前端不会执行任何页面操作。如果确实需要执行，请现在立即调用对应工具"
							"（如需确认英文名称或字段名，先查证再调用）；如果无法执行，请如实告知用户，不要说已完成。"
						),
					}
				)
				continue

			if not reply_text and pending_actions:
				reply_text = "已为你准备好页面操作，请查看页面变化。"
			return {
				"reply": reply_text or "已完成处理。",
				"actions": pending_actions,
				"traces": tool_traces,
			}

		# 把本轮 assistant 的 tool_calls 与思考内容放回上下文，满足推理模型多轮校验
		messages.append(
			{
				"role": "assistant",
				"content": assistant_msg.get("content") or "",
				"reasoning_content": _extract_thinking(assistant_msg),
				"tool_calls": tool_calls,
			}
		)

		# 逐个执行本轮工具调用并回填 role="tool" 结果
		for tc in tool_calls:
			fn = tc.get("function") or {}
			tool_name = fn.get("name") or ""
			tool_args = _parse_tool_args(fn.get("arguments"))

			status_label = get_tool_status_label(tool_name, tool_args)
			tool_traces.append(status_label)
			_publish_status(request_id, status_label)

			result = execute_tool(
				tool_name=tool_name,
				args=tool_args,
				page_context=page_ctx,
				pending_actions=pending_actions,
			)
			messages.append(
				{
					"role": "tool",
					"tool_call_id": tc.get("id") or f"call_{_round}_{tool_name}",
					"name": tool_name,
					"content": json.dumps(result, ensure_ascii=False),
				}
			)

	# 达到最大工具轮次保护，给出清晰收尾
	return {
		"reply": "我已完成前几步查询与操作准备，请查看当前页面结果；如需继续补充，请直接告诉我。",
		"actions": pending_actions,
		"traces": tool_traces,
	}
