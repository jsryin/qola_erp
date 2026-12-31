# Copyright (c) 2026, jvx and contributors
# For license information, please see license.txt

"""OpenAI 兼容流式请求解析与标准 SSE 响应工具。"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator

import frappe
import requests
from werkzeug.wrappers import Response

THINKING_FIELDS = ("reasoning_content", "reasoning", "think")

SSE_HEADERS = {
	"Cache-Control": "no-cache, no-transform",
	"X-Accel-Buffering": "no",
}

# 复用进程级 HTTP Session，减少 TLS 握手开销
_HTTP_SESSION = requests.Session()


class QolaAIError(Exception):
	"""面向用户的可预期业务提示异常（在聊天框内温和展示，不触发全局错误弹窗）。"""


def extract_thinking(msg: dict) -> str:
	"""提取模型返回的思考内容，兼容主流推理模型的多种思考字段命名。"""
	for field in THINKING_FIELDS:
		value = msg.get(field)
		if isinstance(value, str) and value:
			return value
	return ""


def safe_log_error(title: str, message: str) -> None:
	"""在流式响应阶段安全落盘错误日志（正常流程零数据库写入）。"""
	try:
		frappe.log_error(title=title, message=message)
		if getattr(frappe.local, "db", None):
			frappe.db.commit()
	except Exception:
		pass


def format_sse_event(payload: dict) -> bytes:
	"""将事件字典编码为标准 SSE data 帧（紧凑 JSON，减少传输体积）。"""
	body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
	return f"data: {body}\n\n".encode()


def build_sse_response(events: Iterable[dict]) -> Response:
	"""将事件迭代器包装为禁用代理缓冲的标准 SSE 响应对象。"""

	def _generate() -> Iterator[bytes]:
		try:
			for event in events:
				yield format_sse_event(event)
		except GeneratorExit:
			# 客户端主动中止或断连时静默退出，由 with 上下文释放上游连接
			return

	return Response(
		_generate(),
		status=200,
		mimetype="text/event-stream; charset=utf-8",
		headers=SSE_HEADERS,
		direct_passthrough=True,
	)


def _merge_tool_call_delta(acc: dict[int, dict], delta_calls: list) -> None:
	"""将单个 SSE 分片中的 tool_calls 增量合并到按 index 归并的字典中。"""
	for item in delta_calls:
		if not isinstance(item, dict):
			continue
		raw_index = item.get("index")
		if isinstance(raw_index, int):
			idx = raw_index
		else:
			# 兼容极少数省略 index 的接口：有 id 则新开一项，否则追加到最后一项
			idx = len(acc) if (item.get("id") or not acc) else max(acc)

		slot = acc.setdefault(
			idx,
			{
				"id": "",
				"type": "function",
				"function": {"name": "", "arguments": ""},
			},
		)

		if item.get("id"):
			slot["id"] = str(item["id"])
		if item.get("type"):
			slot["type"] = str(item["type"])

		fn = item.get("function")
		if isinstance(fn, dict):
			if isinstance(fn.get("name"), str) and fn["name"]:
				slot["function"]["name"] += fn["name"]
			if isinstance(fn.get("arguments"), str) and fn["arguments"]:
				slot["function"]["arguments"] += fn["arguments"]


def _normalize_non_stream_response(data: dict) -> dict:
	"""将非流式 JSON 响应统一转换为标准 assistant 消息结构。"""
	if isinstance(data.get("error"), dict):
		err_msg = data["error"].get("message") or str(data["error"])
		raise QolaAIError(f"AI 服务返回错误：{err_msg[:300]}")

	choices = data.get("choices") or []
	if not choices:
		raise QolaAIError("AI 服务未返回有效回复，请稍后重试。")

	msg = choices[0].get("message") or {}
	return {
		"content": msg.get("content") or "",
		"reasoning_content": extract_thinking(msg),
		"tool_calls": msg.get("tool_calls") or [],
	}


def stream_chat_completions(
	settings: dict,
	messages: list[dict],
	tools: list[dict],
) -> Iterator[tuple[str, str | dict]]:
	"""流式调用 OpenAI 兼容 /chat/completions 接口。

	按顺序产出三类内部事件：
	- ("thinking", "")：首次收到推理模型思考内容时产出一次（用于前端温和提示）
	- ("delta", text)：模型实时生成的正文增量片段
	- ("message", assistant_msg)：本轮完整归并后的 assistant 消息（含 content/reasoning_content/tool_calls）
	"""
	base_url = settings["api_base_url"].rstrip("/")
	endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"

	headers = {
		"Authorization": f"Bearer {settings['api_key']}",
		"Content-Type": "application/json",
		"Accept": "text/event-stream",
	}
	payload = {
		"model": settings["model_name"],
		"messages": messages,
		"tools": tools,
		"tool_choice": "auto",
		"temperature": settings["temperature"],
		"max_tokens": settings["max_tokens"],
		"stream": True,
	}

	req_timeout = int(settings["request_timeout"])
	timeout = (min(10, req_timeout), req_timeout)

	try:
		resp_ctx = _HTTP_SESSION.post(
			endpoint,
			headers=headers,
			json=payload,
			timeout=timeout,
			stream=True,
		)
	except requests.Timeout:
		raise QolaAIError("智能助手请求超时，请稍后重试或适当增大 Qola AI Settings 中的超时时间。")
	except requests.RequestException as exc:
		safe_log_error(title="Qola AI 网络异常", message=str(exc))
		raise QolaAIError("无法连接到 AI 服务，请检查网络连通性与 API 地址配置。")

	with resp_ctx as resp:
		if resp.status_code == 401:
			raise QolaAIError("AI 服务鉴权失败（401），请检查 Qola AI Settings 中的 API Key 是否有效。")
		if resp.status_code == 429:
			raise QolaAIError("AI 服务当前请求频率过高（429），请稍后再试。")
		if resp.status_code >= 400:
			detail = resp.text[:1000]
			safe_log_error(title=f"Qola AI 接口错误 ({resp.status_code})", message=detail)
			raise QolaAIError(f"AI 服务返回异常（HTTP {resp.status_code}），请联系管理员查看错误日志。")

		content_type = (resp.headers.get("Content-Type") or "").lower()

		# 兼容少数忽略 stream=True 而直接返回完整 JSON 的中转服务
		if "application/json" in content_type and "text/event-stream" not in content_type:
			try:
				data = resp.json()
			except ValueError:
				raise QolaAIError("AI 服务返回了无法解析的数据格式，请稍后重试。")
			assistant_msg = _normalize_non_stream_response(data)
			if assistant_msg["content"]:
				yield ("delta", assistant_msg["content"])
			yield ("message", assistant_msg)
			return

		content_parts: list[str] = []
		thinking_parts: list[str] = []
		tool_calls_acc: dict[int, dict] = {}
		notified_thinking = False
		received_any_chunk = False

		try:
			# 按原始字节逐行读取后手动 UTF-8 解码：避免无 charset 时被 requests 按 ISO-8859-1 解乱码，且零攒包延迟
			for raw_line in resp.iter_lines(chunk_size=None, decode_unicode=False):
				if not raw_line:
					continue
				line = raw_line.decode("utf-8", errors="replace").strip()
				if not line or line.startswith(":"):
					continue
				if not line.startswith("data:"):
					continue

				data_str = line[5:].strip()
				if not data_str:
					continue
				if data_str == "[DONE]":
					break

				try:
					chunk = json.loads(data_str)
				except ValueError:
					continue

				if not isinstance(chunk, dict):
					continue

				if isinstance(chunk.get("error"), dict):
					err_msg = chunk["error"].get("message") or str(chunk["error"])
					raise QolaAIError(f"AI 服务返回错误：{err_msg[:300]}")

				received_any_chunk = True
				choices = chunk.get("choices") or []
				if not choices:
					continue

				choice = choices[0] or {}
				delta = choice.get("delta") or choice.get("message") or {}
				if not isinstance(delta, dict):
					continue

				thinking_piece = extract_thinking(delta)
				if thinking_piece:
					thinking_parts.append(thinking_piece)
					if not notified_thinking and not content_parts:
						notified_thinking = True
						yield ("thinking", "")

				content_piece = delta.get("content")
				if isinstance(content_piece, str) and content_piece:
					content_parts.append(content_piece)
					yield ("delta", content_piece)

				delta_tool_calls = delta.get("tool_calls")
				if isinstance(delta_tool_calls, list) and delta_tool_calls:
					_merge_tool_call_delta(tool_calls_acc, delta_tool_calls)
		except requests.Timeout:
			raise QolaAIError("智能助手响应超时，请稍后重试或适当增大 Qola AI Settings 中的超时时间。")
		except requests.RequestException as exc:
			safe_log_error(title="Qola AI 流式读取异常", message=str(exc))
			raise QolaAIError("AI 服务连接意外中断，请稍后重试。")

		if not received_any_chunk and not content_parts and not tool_calls_acc:
			raise QolaAIError("AI 服务未返回有效回复，请稍后重试。")

		ordered_tool_calls = [tool_calls_acc[idx] for idx in sorted(tool_calls_acc)]
		yield (
			"message",
			{
				"content": "".join(content_parts),
				"reasoning_content": "".join(thinking_parts),
				"tool_calls": ordered_tool_calls,
			},
		)
