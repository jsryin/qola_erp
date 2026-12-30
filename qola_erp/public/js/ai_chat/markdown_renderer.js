/**
 * Qola 智能助手安全 Markdown 渲染模块
 * 优先复用 Frappe 内置的 showdown 转换器（独立实例，不修改全局 frappe.md2html），
 * 并通过 DOM 白名单净化防止 XSS，同时优化电脑端与手机端的排版体验。
 */

frappe.provide("qola_erp.ai");

(function () {
	"use strict";

	// 面向聊天气泡优化的 showdown 配置（与 Frappe 内置版本兼容）
	const CONVERTER_OPTIONS = {
		tables: true,
		strikethrough: true,
		tasklists: true,
		simpleLineBreaks: true,
		simplifiedAutoLink: true,
		literalMidWordUnderscores: true,
		disableForced4SpacesIndentedSublists: true,
		requireSpaceBeforeHeadingText: true,
		noHeaderId: true,
		openLinksInNewWindow: true,
	};

	const ALLOWED_TAGS = new Set([
		"p",
		"br",
		"hr",
		"h1",
		"h2",
		"h3",
		"h4",
		"h5",
		"h6",
		"ul",
		"ol",
		"li",
		"blockquote",
		"pre",
		"code",
		"em",
		"strong",
		"del",
		"s",
		"b",
		"i",
		"a",
		"img",
		"table",
		"thead",
		"tbody",
		"tr",
		"th",
		"td",
		"input",
	]);

	// 危险容器标签直接整节点移除，避免脚本或样式源码残留为正文
	const DROP_TAGS = new Set([
		"script",
		"style",
		"iframe",
		"object",
		"embed",
		"svg",
		"math",
		"form",
		"textarea",
		"template",
		"noscript",
	]);

	const SAFE_LINK_RE = /^(https?:|mailto:|tel:|#|\/(?!\/))/i;
	const SAFE_IMG_RE = /^(https?:|\/(?!\/))/i;
	const SAFE_ALIGN_RE = /^text-align:\s*(left|right|center|justify);?$/i;
	const SAFE_CODE_CLASS_RE = /^[a-z0-9_\-\s]+$/i;
	const CONTROL_CHAR_RE = /[\u0000-\u001f\u007f]/;

	let cachedConverter = null;
	let cachedParser = null;

	/** 基础 HTML 实体转义 */
	function escapeHtml(text) {
		return String(text || "")
			.replace(/&/g, "&amp;")
			.replace(/</g, "&lt;")
			.replace(/>/g, "&gt;")
			.replace(/"/g, "&quot;")
			.replace(/'/g, "&#39;");
	}

	function isSafeUrl(raw, pattern) {
		if (!raw || CONTROL_CHAR_RE.test(raw)) return false;
		return pattern.test(raw.trim());
	}

	/** 复用 Frappe 已加载的 showdown 构造器创建独立转换器单例 */
	function getConverter() {
		if (cachedConverter) return cachedConverter;
		if (!window.frappe) return null;

		if (!frappe.md2html && typeof frappe.markdown === "function") {
			try {
				frappe.markdown("");
			} catch (_e) {
				return null;
			}
		}

		const base = frappe.md2html;
		if (
			base &&
			typeof base.makeHtml === "function" &&
			typeof base.constructor === "function"
		) {
			try {
				cachedConverter = new base.constructor(CONVERTER_OPTIONS);
				return cachedConverter;
			} catch (_e) {
				return null;
			}
		}
		return null;
	}

	function getDomParser() {
		if (!cachedParser) {
			cachedParser = new DOMParser();
		}
		return cachedParser;
	}

	/** 白名单净化 HTML，并为宽表格包裹横向滚动容器以适配窄屏/手机端 */
	function sanitizeAndEnhanceHtml(rawHtml) {
		const doc = getDomParser().parseFromString(rawHtml || "", "text/html");

		function cleanNode(parent) {
			for (const el of [...parent.children]) {
				const tag = el.tagName.toLowerCase();

				if (DROP_TAGS.has(tag)) {
					el.remove();
					continue;
				}

				cleanNode(el);

				if (!ALLOWED_TAGS.has(tag)) {
					el.replaceWith(...el.childNodes);
					continue;
				}

				// 仅保留任务列表的只读复选框
				if (tag === "input") {
					const inputType = (el.getAttribute("type") || "").toLowerCase();
					if (inputType !== "checkbox") {
						el.remove();
						continue;
					}
					const isChecked = el.hasAttribute("checked");
					for (const attr of [...el.attributes]) {
						el.removeAttribute(attr.name);
					}
					el.setAttribute("type", "checkbox");
					el.setAttribute("disabled", "");
					if (isChecked) {
						el.setAttribute("checked", "");
					}
					continue;
				}

				for (const attr of [...el.attributes]) {
					const name = attr.name.toLowerCase();
					const val = attr.value.trim();
					const keep =
						name === "title" ||
						(tag === "img" && name === "alt") ||
						(tag === "a" && name === "href" && isSafeUrl(attr.value, SAFE_LINK_RE)) ||
						(tag === "img" && name === "src" && isSafeUrl(attr.value, SAFE_IMG_RE)) ||
						((tag === "code" || tag === "pre") &&
							name === "class" &&
							SAFE_CODE_CLASS_RE.test(val)) ||
						(tag === "li" && name === "class" && val === "task-list-item") ||
						((tag === "th" || tag === "td") &&
							name === "style" &&
							SAFE_ALIGN_RE.test(val));
					if (!keep) {
						el.removeAttribute(attr.name);
					}
				}

				if (tag === "a") {
					const href = (el.getAttribute("href") || "").trim();
					if (!href) {
						// 非法协议链接移除后还原为纯文本，避免显示无法点击的伪链接
						el.replaceWith(...el.childNodes);
						continue;
					}
					el.setAttribute("href", href);
					if (!href.startsWith("#")) {
						el.setAttribute("target", "_blank");
						el.setAttribute("rel", "noopener noreferrer");
					}
				} else if (tag === "img") {
					const src = (el.getAttribute("src") || "").trim();
					if (!src) {
						el.remove();
					} else {
						el.setAttribute("src", src);
						el.setAttribute("loading", "lazy");
					}
				}
			}
		}

		cleanNode(doc.body);

		// 表格外层包横向滚动容器，避免在电脑端窄抽屉或手机端撑破气泡
		for (const table of [...doc.body.querySelectorAll("table")]) {
			if (table.parentElement && table.parentElement.closest("table")) {
				continue;
			}
			const wrap = doc.createElement("div");
			wrap.className = "qola-ai-md-table-wrap";
			table.parentNode.insertBefore(wrap, table);
			wrap.appendChild(table);
		}

		return doc.body.innerHTML;
	}

	/** 将 Markdown 文本渲染为可安全插入 DOM 的 HTML 字符串 */
	function render(rawText) {
		const text = String(rawText || "")
			.replace(/\r\n?/g, "\n")
			.trim();
		if (!text) return "";

		const converter = getConverter();
		if (converter) {
			return sanitizeAndEnhanceHtml(converter.makeHtml(text));
		}

		// 兜底：复用 Frappe 内置 frappe.markdown
		if (window.frappe && typeof frappe.markdown === "function") {
			return sanitizeAndEnhanceHtml(frappe.markdown(text));
		}

		// 最终降级：纯文本安全转义并保留换行
		return `<p>${escapeHtml(text).replace(/\n/g, "<br>")}</p>`;
	}

	qola_erp.ai.MarkdownRenderer = {
		escapeHtml,
		render,
	};
})();
