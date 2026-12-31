/**
 * Qola 智能助手前端 SSE 流式客户端
 * 使用原生 fetch + ReadableStream 消费 Frappe POST SSE 接口，
 * 自动携带 CSRF Token、正确处理分包/粘包与 UTF-8 边界，并支持 AbortController 主动中断。
 */

frappe.provide("qola_erp.ai");

(function () {
	"use strict";

	const STREAM_ENDPOINT = "/api/method/qola_erp.ai.api.chat_stream";

	/** 从 Frappe 标准错误响应中提取对用户友好的提示文案 */
	function extractServerError(payload, fallbackText) {
		if (!payload || typeof payload !== "object") {
			return fallbackText;
		}
		if (payload._server_messages) {
			try {
				const msgs = JSON.parse(payload._server_messages);
				const first = Array.isArray(msgs) && msgs[0] ? JSON.parse(msgs[0]) : null;
				if (first && first.message) {
					return $("<div>").html(first.message).text().trim() || fallbackText;
				}
			} catch (_e) {
				// 解析失败时继续尝试其他字段
			}
		}
		if (typeof payload.message === "string" && payload.message.trim()) {
			return payload.message.trim();
		}
		if (payload.message && typeof payload.message.error === "string" && payload.message.error.trim()) {
			return payload.message.error.trim();
		}
		return fallbackText;
	}

	/** 解析单个完整的 SSE 帧并按事件类型分发 */
	function dispatchSseBlock(rawBlock, handlers) {
		if (!rawBlock) return;
		const dataLines = [];
		for (const line of rawBlock.split("\n")) {
			if (!line || line.startsWith(":")) continue;
			if (line.startsWith("data:")) {
				const value = line.slice(5);
				dataLines.push(value.startsWith(" ") ? value.slice(1) : value);
			}
		}
		if (!dataLines.length) return;

		const rawData = dataLines.join("\n").trim();
		if (!rawData || rawData === "[DONE]") return;

		let event;
		try {
			event = JSON.parse(rawData);
		} catch (_e) {
			return;
		}
		if (!event || typeof event !== "object") return;

		switch (event.type) {
			case "status":
				if (handlers.onStatus && event.text) {
					handlers.onStatus(String(event.text));
				}
				break;
			case "delta":
				if (handlers.onDelta && typeof event.content === "string" && event.content) {
					handlers.onDelta(event.content);
				}
				break;
			case "replace":
				if (handlers.onReplace) {
					handlers.onReplace(typeof event.content === "string" ? event.content : "");
				}
				break;
			case "done":
				if (handlers.onDone) {
					handlers.onDone(event);
				}
				break;
			case "error":
				if (handlers.onError) {
					handlers.onError(String(event.error || "请求未能完成，请稍后重试。"));
				}
				break;
			default:
				break;
		}
	}

	/**
	 * 发起流式对话请求
	 * @param {object} options
	 * @param {string} options.message 用户输入文本
	 * @param {Array} options.history 对话历史
	 * @param {object} options.pageContext 当前页面上下文
	 * @param {AbortSignal} [options.signal] 中断信号
	 * @param {Function} [options.onStatus] 进度状态回调 (text) => void
	 * @param {Function} [options.onDelta] 正文增量回调 (chunk) => void
	 * @param {Function} [options.onReplace] 正文重置回调 (content) => void
	 * @param {Function} [options.onDone] 完成回调 (event) => void
	 * @param {Function} [options.onError] 业务错误回调 (errorText) => void
	 */
	async function streamChat(options) {
		const {
			message,
			history,
			pageContext,
			signal,
			onStatus,
			onDelta,
			onReplace,
			onDone,
			onError,
		} = options || {};

		const headers = {
			"Content-Type": "application/json",
			Accept: "text/event-stream",
			"X-Requested-With": "XMLHttpRequest",
		};
		if (window.frappe && frappe.csrf_token) {
			headers["X-Frappe-CSRF-Token"] = frappe.csrf_token;
		}

		const resp = await fetch(STREAM_ENDPOINT, {
			method: "POST",
			credentials: "same-origin",
			headers,
			body: JSON.stringify({
				message,
				history: history || [],
				page_context: pageContext || {},
			}),
			signal,
		});

		const contentType = (resp.headers.get("content-type") || "").toLowerCase();

		if (!resp.ok) {
			let fallback = `请求失败（HTTP ${resp.status}），请稍后重试。`;
			if (resp.status === 401 || resp.status === 403) {
				fallback = "登录状态已失效或无权限访问，请刷新页面后重试。";
			} else if (resp.status === 503) {
				fallback = "服务正在启动或维护中，请稍后重试。";
			}

			if (contentType.includes("application/json")) {
				try {
					const errJson = await resp.json();
					throw new Error(extractServerError(errJson, fallback));
				} catch (parseErr) {
					if (parseErr instanceof Error && parseErr.message !== fallback) {
						throw parseErr;
					}
				}
			}
			throw new Error(fallback);
		}

		const handlers = { onStatus, onDelta, onReplace, onDone, onError };

		// 兜底兼容：若代理或环境返回了普通 JSON 响应
		if (contentType.includes("application/json") && !contentType.includes("text/event-stream")) {
			const data = await resp.json();
			const payload = (data && data.message) || data || {};
			if (payload.ok === false || payload.error) {
				if (onError) onError(payload.error || "请求未能完成，请稍后重试。");
			} else if (onDone) {
				onDone({
					type: "done",
					reply: payload.reply || "已完成处理。",
					actions: Array.isArray(payload.actions) ? payload.actions : [],
					traces: Array.isArray(payload.traces) ? payload.traces : [],
				});
			}
			return;
		}

		// 兼容不支持 ReadableStream 的低版本浏览器
		if (!resp.body || typeof resp.body.getReader !== "function") {
			const fullText = (await resp.text()).replace(/\r\n/g, "\n");
			for (const block of fullText.split("\n\n")) {
				dispatchSseBlock(block, handlers);
			}
			return;
		}

		const reader = resp.body.getReader();
		const decoder = new TextDecoder("utf-8");
		let buffer = "";

		try {
			while (true) {
				const { value, done } = await reader.read();
				if (done) break;
				if (!value || !value.byteLength) continue;

				buffer = (buffer + decoder.decode(value, { stream: true })).replace(/\r\n/g, "\n");

				let boundary = buffer.indexOf("\n\n");
				while (boundary !== -1) {
					const block = buffer.slice(0, boundary);
					buffer = buffer.slice(boundary + 2);
					dispatchSseBlock(block, handlers);
					boundary = buffer.indexOf("\n\n");
				}
			}

			// 冲刷解码器中可能残留的字节与最后一个未以空行结尾的帧
			buffer = (buffer + decoder.decode()).replace(/\r\n/g, "\n").replace(/\r/g, "\n");
			if (buffer.trim()) {
				for (const block of buffer.split("\n\n")) {
					dispatchSseBlock(block, handlers);
				}
			}
		} finally {
			try {
				reader.releaseLock();
			} catch (_e) {
				// 忽略已释放的 reader
			}
		}
	}

	qola_erp.ai.StreamClient = {
		streamChat,
	};
})();
