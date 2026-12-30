# Copyright (c) 2026, jvx and contributors
# For license information, please see license.txt

"""IFM (docs.ifm.ai) OpenAI 兼容对话客户端与多轮工具调用编排。"""

from __future__ import annotations

import json

import frappe
import requests

from qola_erp.ai.tools import TOOLS, execute_tool, get_tool_status_label
from qola_erp.qola_erp.doctype.qola_ai_settings.qola_ai_settings import get_ai_settings

MAX_TOOL_ROUNDS = 5
MAX_HISTORY_MESSAGES = 12
THINKING_FIELDS = ("reasoning_content", "reasoning", "think")

# 复用进程级 HTTP Session，减少 TLS 握手开销
_HTTP_SESSION = requests.Session()


def _extract_thinking(msg: dict) -> str:
	"""提取模型返回的思考内容，兼容 IFM / OpenAI 多种思考字段命名。"""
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
3. 当用户要求“打开/进入/新建某个页面或菜单”时，先用 `search_menus` 确认准确的英文 `name`，再调用 `navigate_to` 执行跳转。
4. 当用户要求“填写/编辑/修改内容”时：
   - 先调用 `get_form_fields` 确认该单据准确的字段名(`fieldname`)和子表结构；
   - 若涉及 Link 类型字段（如客户、供应商、物料、仓库、公司等），先调用 `search_records` 确认系统中真实存在的记录值再填写；若未找到精确匹配，先列出候选或提示用户确认，不要瞎编；
   - 再调用 `fill_form` 生成页面自动填写指令；
   - 如果当前表单已提交(docstatus=1)或已取消(docstatus=2)，直接告知用户无法在当前单据上编辑。
5. `fill_form` 只会在前端页面自动填值，绝不自动保存或提交。填写完成后请简明列出你填了哪些内容，并提醒用户核对后点击保存。
6. 若用户无权限访问某功能，直接温和提示当前账号无对应权限即可。"""

	if custom_prompt:
		prompt += f"\n\n【企业补充业务说明】\n{custom_prompt}"

	return prompt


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
		entry = {"role": role, "content": text[:2000]}
		if role == "assistant":
			# IFM 等推理模型要求多轮历史中的每条 assistant 消息都必须携带思考字段
			entry["reasoning_content"] = _extract_thinking(item)[:2000]
		cleaned.append(entry)
	return cleaned


class QolaAIError(Exception):
	"""面向用户的可预期业务提示异常（在聊天框内温和展示，不触发全局错误弹窗）。"""


def _call_ifm_completions(settings: dict, messages: list[dict]) -> dict:
	"""调用 IFM (docs.ifm.ai) OpenAI 兼容的 /chat/completions 接口。"""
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
		raise QolaAIError("无法连接到 AI 服务（api.ifm.ai），请检查网络连通性与 API 地址配置。")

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
	if not settings.get("api_key"):
		raise QolaAIError("尚未配置 IFM API Key，请联系系统管理员在「Qola AI Settings」中完成配置。")

	page_ctx = page_context if isinstance(page_context, dict) else {}
	messages: list[dict] = [
		{"role": "system", "content": _build_system_prompt(page_ctx, settings.get("system_prompt", ""))},
		*_sanitize_history(history),
		{"role": "user", "content": message.strip()},
	]

	pending_actions: list[dict] = []
	tool_traces: list[str] = []

	_publish_status(request_id, "正在理解你的需求…")

	for _round in range(MAX_TOOL_ROUNDS):
		data = _call_ifm_completions(settings, messages)
		choices = data.get("choices") or []
		if not choices:
			raise QolaAIError("AI 服务未返回有效回复，请稍后重试。")

		assistant_msg = choices[0].get("message") or {}
		tool_calls = assistant_msg.get("tool_calls") or []

		# 模型没有再发起工具调用，直接返回最终自然语言回复
		if not tool_calls:
			reply_text = (assistant_msg.get("content") or "").strip()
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
