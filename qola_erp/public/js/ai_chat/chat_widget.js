/**
 * Qola 智能助手全局聊天组件（适配电脑端右侧抽屉 + 手机端底部抽屉）
 * 依赖：qola_erp.ai.MarkdownRenderer, qola_erp.ai.ActionRunner, qola_erp.ai.DrawerResizer, qola_erp.ai.StreamClient
 */

frappe.provide("qola_erp.ai");

(function () {
	"use strict";

	const STORAGE_PREFIX = "qola_ai_chat_v1_";
	const MAX_STORED_MESSAGES = 30;
	const MOBILE_BREAKPOINT = 768;
	const STREAM_RENDER_INTERVAL_MS = 50;
	const AUTO_SCROLL_THRESHOLD_PX = 64;

	// 右下角悬浮入口 AI 流光星芒图标（独立常量，保持模板整洁）
	const FAB_ICON_SVG = `
		<svg class="qola-ai-fab-svg" viewBox="0 0 28 28" width="26" height="26" fill="none" aria-hidden="true">
			<path
				class="qola-ai-fab-spark-main"
				d="M12 6C12.8 11.2 15.8 14.2 21 15C15.8 15.8 12.8 18.8 12 24C11.2 18.8 8.2 15.8 3 15C8.2 14.2 11.2 11.2 12 6Z"
				fill="currentColor"
			/>
			<path
				class="qola-ai-fab-spark-sub"
				d="M21.2 3C21.6 5.4 23 6.8 25.4 7.2C23 7.6 21.6 9 21.2 11.4C20.8 9 19.4 7.6 17 7.2C19.4 6.8 20.8 5.4 21.2 3Z"
				fill="currentColor"
				fill-opacity="0.92"
			/>
			<path
				class="qola-ai-fab-spark-dot"
				d="M22 18C22.2 19.3 22.9 20 24.2 20.2C22.9 20.4 22.2 21.1 22 22.4C21.8 21.1 21.1 20.4 19.8 20.2C21.1 20 21.8 19.3 22 18Z"
				fill="currentColor"
				fill-opacity="0.78"
			/>
		</svg>
	`;

	// 发送按钮向上箭头图标（与圆形悬浮球视觉统一，居中稳重）
	const SEND_ICON_SVG = `
		<svg class="qola-ai-send-svg" viewBox="0 0 24 24" width="17" height="17" fill="none" aria-hidden="true">
			<path
				d="M12 18.5V6M12 6L6.75 11.25M12 6L17.25 11.25"
				stroke="currentColor"
				stroke-width="2.25"
				stroke-linecap="round"
				stroke-linejoin="round"
			/>
		</svg>
	`;

	// 流式输出中的停止生成图标
	const STOP_ICON_SVG = `
		<svg class="qola-ai-stop-svg" viewBox="0 0 24 24" width="13" height="13" fill="none" aria-hidden="true">
			<rect x="4" y="4" width="16" height="16" rx="3" fill="currentColor" />
		</svg>
	`;

	function escapeHtml(text) {
		return qola_erp.ai.MarkdownRenderer.escapeHtml(text);
	}

	function isMobileViewport() {
		return window.innerWidth < MOBILE_BREAKPOINT;
	}

	function getStorageKey() {
		const user = (frappe.session && frappe.session.user) || "user";
		return `${STORAGE_PREFIX}${user}`;
	}

	/** 提取极简的历史动作摘要，供后端在多轮上下文中还原工具执行事实 */
	function serializeHistoryActions(actionResults) {
		if (!Array.isArray(actionResults) || !actionResults.length) return undefined;
		const actions = [];
		for (const item of actionResults) {
			const act = item && item.action;
			if (!act || !act.type) continue;
			if (act.type === "navigate") {
				actions.push({
					type: "navigate",
					target_type: act.target_type || "",
					target_name: act.target_name || "",
					view: act.view || "",
					ok: Boolean(item.ok),
				});
			} else if (act.type === "fill_form") {
				actions.push({
					type: "fill_form",
					doctype: act.doctype || "",
					ok: Boolean(item.ok),
				});
			}
		}
		return actions.length ? actions : undefined;
	}

	class QolaAIChatWidget {
		constructor(bootConfig) {
			this.config = Object.assign({}, bootConfig);
			this.isOpen = false;
			this.isSending = false;
			this.isRefreshingConfig = false;
			this.abortController = null;
			this.streamSeq = 0;
			this.messages = this.loadHistory();
			// 撤销快照保存在当前页面内存（切页即失效，无需持久化）
			this.undoSnapshots = new Map();

			this.buildDom();
			this.initResizer();
			this.bindEvents();
			this.renderMessages();
			this.updatePageContextBar();
		}

		initResizer() {
			if (!qola_erp.ai.DrawerResizer) return;
			this.resizer = new qola_erp.ai.DrawerResizer({
				rootEl: this.$root[0],
				drawerEl: this.$drawer[0],
				handleEl: this.$resizer[0],
				mobileBreakpoint: MOBILE_BREAKPOINT,
			});
		}

		loadHistory() {
			try {
				const raw = sessionStorage.getItem(getStorageKey());
				const parsed = raw ? JSON.parse(raw) : [];
				return Array.isArray(parsed) ? parsed.slice(-MAX_STORED_MESSAGES) : [];
			} catch (_e) {
				return [];
			}
		}

		saveHistory() {
			try {
				const trimmed = this.messages.slice(-MAX_STORED_MESSAGES);
				sessionStorage.setItem(getStorageKey(), JSON.stringify(trimmed));
			} catch (_e) {
				// 忽略隐私模式下 sessionStorage 限制
			}
		}

		buildDom() {
			const adminBtn = this.config.is_admin
				? `<button type="button" class="qola-ai-icon-btn" data-action="settings" title="打开 AI 配置">
						<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>
					</button>`
				: "";

			const html = `
				<div class="qola-ai-root" aria-live="polite">
					<button type="button" class="qola-ai-fab" aria-label="打开智能助手" title="Qola 智能助手">
						<span class="qola-ai-fab-icon" aria-hidden="true">${FAB_ICON_SVG}</span>
					</button>

					<div class="qola-ai-backdrop" data-action="close"></div>

					<aside class="qola-ai-drawer" role="dialog" aria-label="Qola 智能助手" aria-hidden="true">
						<div
							class="qola-ai-resizer"
							role="separator"
							aria-orientation="vertical"
							aria-label="拖动调整侧边栏宽度，双击恢复默认"
							tabindex="0"
							title="拖动调整宽度（双击恢复默认）"
						></div>
						<div class="qola-ai-mobile-handle" aria-hidden="true"><span></span></div>
						<header class="qola-ai-header">
							<div class="qola-ai-title-wrap">
								<span class="qola-ai-dot"></span>
								<div>
									<div class="qola-ai-title">Qola 智能助手</div>
									<div class="qola-ai-context-bar" data-role="context-bar">正在感知当前页面…</div>
								</div>
							</div>
							<div class="qola-ai-header-actions">
								${adminBtn}
								<button type="button" class="qola-ai-icon-btn" data-action="clear" title="清空对话">
									<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>
								</button>
								<button type="button" class="qola-ai-icon-btn" data-action="close" title="收起 (Esc)">
									<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
								</button>
							</div>
						</header>

						<div class="qola-ai-body" data-role="messages"></div>

						<div class="qola-ai-suggestions" data-role="suggestions"></div>

						<footer class="qola-ai-footer">
							<div class="qola-ai-input-box">
								<textarea
									class="qola-ai-textarea"
									data-role="input"
									rows="1"
									placeholder="问我功能在哪、打开菜单或帮你填表…"
									maxlength="3000"
								></textarea>
								<button type="button" class="qola-ai-send-btn" data-action="send" aria-label="发送" title="发送">
									<span class="qola-ai-send-icon" aria-hidden="true">${SEND_ICON_SVG}</span>
									<span class="qola-ai-stop-icon" aria-hidden="true">${STOP_ICON_SVG}</span>
								</button>
							</div>
						</footer>
					</aside>
				</div>
			`;

			this.$root = $(html).appendTo(document.body);
			this.$fab = this.$root.find(".qola-ai-fab");
			this.$drawer = this.$root.find(".qola-ai-drawer");
			this.$resizer = this.$root.find(".qola-ai-resizer");
			this.$messages = this.$root.find('[data-role="messages"]');
			this.$suggestions = this.$root.find('[data-role="suggestions"]');
			this.$contextBar = this.$root.find('[data-role="context-bar"]');
			this.$input = this.$root.find('[data-role="input"]');
			this.$sendBtn = this.$root.find('[data-action="send"]');
		}

		bindEvents() {
			this.$fab.on("click", () => this.open());
			this.$root.on("click", '[data-action="close"]', () => this.close());
			this.$root.on("click", '[data-action="clear"]', () => this.clearChat());
			this.$root.on("click", '[data-action="settings"]', () => {
				frappe.route_flags.jump = true;
				frappe.set_route("Form", "Qola AI Settings", "Qola AI Settings");
				if (isMobileViewport()) this.close();
			});
			this.$sendBtn.on("click", () => {
				if (this.isSending) {
					this.stopStreaming();
				} else {
					this.handleSend();
				}
			});

			// 输入框自适应高度 & 键盘快捷键（PC 端 Enter 发送，Shift+Enter 换行）
			this.$input.on("input", () => this.autoResizeInput());
			this.$input.on("keydown", (e) => {
				if (e.key === "Enter" && !e.shiftKey && !e.isComposing && !isMobileViewport()) {
					e.preventDefault();
					this.handleSend();
				}
			});

			// Esc 快捷收起
			$(document).on("keydown.qola_ai", (e) => {
				if (e.key === "Escape" && this.isOpen) {
					this.close();
				}
			});

			// 快捷提示点击
			this.$suggestions.on("click", ".qola-ai-chip", (e) => {
				const text = $(e.currentTarget).data("prompt");
				if (text) {
					this.$input.val(text);
					this.autoResizeInput();
					this.handleSend();
				}
			});

			// 动作卡片按钮委托（重新打开菜单 / 撤销填表 / 手机端查看页面）
			this.$messages.on("click", "[data-card-action]", async (e) => {
				const $btn = $(e.currentTarget);
				const cardAction = $btn.data("card-action");

				if (cardAction === "re-navigate") {
					const payload = $btn.data("payload");
					if (payload) {
						await qola_erp.ai.ActionRunner.executeNavigate(payload);
						if (isMobileViewport()) this.close();
					}
				} else if (cardAction === "undo-fill") {
					const snapId = $btn.data("snapshot-id");
					const snap = this.undoSnapshots.get(snapId);
					const res = await qola_erp.ai.ActionRunner.undoFill(snap);
					if (res.ok) {
						$btn.prop("disabled", true).text("已撤销");
						this.undoSnapshots.delete(snapId);
					} else {
						frappe.show_alert({ message: res.message, indicator: "orange" });
					}
				} else if (cardAction === "view-page") {
					this.close();
				} else if (cardAction === "open-settings") {
					frappe.route_flags.jump = true;
					frappe.set_route("Form", "Qola AI Settings", "Qola AI Settings");
					if (isMobileViewport()) this.close();
				}
			});

			// 路由切换时实时更新顶部上下文感知条与场景快捷问题
			if (frappe.router && typeof frappe.router.on === "function") {
				frappe.router.on("change", () => {
					setTimeout(() => this.updatePageContextBar(), 220);
				});
			}
		}

		open() {
			this.isOpen = true;
			this.$root.addClass("is-open");
			this.$drawer.attr("aria-hidden", "false");
			this.updatePageContextBar();
			this.scrollToBottom();
			if (!this.config.configured) {
				this.refreshConfig();
			}
			if (!isMobileViewport()) {
				setTimeout(() => this.$input.trigger("focus"), 180);
			}
		}

		applyConfig(nextConfig) {
			if (!nextConfig || typeof nextConfig !== "object") return;
			const prevConfigured = Boolean(this.config.configured);
			const prevEnabled = Boolean(this.config.enabled);

			if (typeof nextConfig.enabled === "boolean") {
				this.config.enabled = nextConfig.enabled;
			}
			if (typeof nextConfig.configured === "boolean") {
				this.config.configured = nextConfig.configured;
			}
			if (typeof nextConfig.is_admin === "boolean") {
				this.config.is_admin = nextConfig.is_admin;
			}
			if (frappe.boot) {
				frappe.boot.qola_ai = Object.assign({}, frappe.boot.qola_ai, this.config);
			}

			if (prevEnabled !== Boolean(this.config.enabled)) {
				if (this.config.enabled) {
					this.$root.show();
				} else {
					this.close();
					this.$root.hide();
				}
			}

			if (prevConfigured !== Boolean(this.config.configured) && !this.messages.length) {
				this.renderMessages();
			}
		}

		async refreshConfig() {
			if (this.isRefreshingConfig) return;
			this.isRefreshingConfig = true;
			try {
				const resp = await frappe.call({
					method: "qola_erp.ai.api.get_config",
					quiet: true,
				});
				if (resp && resp.message) {
					this.applyConfig(resp.message);
				}
			} catch (_e) {
				// 静默容错，不影响打开抽屉
			} finally {
				this.isRefreshingConfig = false;
			}
		}

		close() {
			if (this.resizer) {
				this.resizer.cancelDrag();
			}
			this.isOpen = false;
			this.$root.removeClass("is-open");
			this.$drawer.attr("aria-hidden", "true");
		}

		stopStreaming() {
			if (this.abortController) {
				this.abortController.abort();
			}
		}

		clearChat() {
			if (this.isSending) {
				// 递增序号使在途回调失效，并主动中止底层 HTTP 流
				this.streamSeq += 1;
				this.stopStreaming();
				this.abortController = null;
				this.setSending(false);
			}
			this.messages = [];
			this.undoSnapshots.clear();
			this.saveHistory();
			this.renderMessages();
		}

		autoResizeInput() {
			const el = this.$input[0];
			if (!el) return;
			el.style.height = "auto";
			el.style.height = `${Math.min(el.scrollHeight, 120)}px`;
		}

		updatePageContextBar() {
			const ctx = qola_erp.ai.ActionRunner.getPageContext();
			let label = "系统主页";
			if (ctx.doctype) {
				const dtLabel = __(ctx.doctype);
				label = ctx.is_new ? `${dtLabel}（新建）` : `${dtLabel} · ${ctx.docname}`;
			} else if (ctx.list_doctype) {
				label = `${__(ctx.list_doctype)}列表`;
			} else if (ctx.title) {
				label = ctx.title;
			}
			this.$contextBar.text(`当前：${label}`);
			this.renderSuggestions(ctx);
		}

		renderSuggestions(ctx) {
			if (this.messages.length > 0) {
				this.$suggestions.empty().hide();
				return;
			}

			const chips = ctx.doctype
				? [
						`介绍当前「${__(ctx.doctype)}」有哪些必填项和作用`,
						`帮我在当前表单自动填写一组测试数据`,
						`采购订单和销售订单在哪里打开？`,
					]
				: [
						"系统里有哪些主要功能模块？",
						"采购订单在哪里？帮我打开",
						"帮我新建一张销售订单",
					];

			const html = chips
				.map(
					(text) =>
						`<button type="button" class="qola-ai-chip" data-prompt="${escapeHtml(text)}">${escapeHtml(text)}</button>`
				)
				.join("");
			this.$suggestions.html(html).show();
		}

		renderMessages() {
			this.$messages.empty();

			if (!this.messages.length) {
				const configNotice = !this.config.configured
					? `<div class="qola-ai-notice">
							尚未完成 AI 服务配置。${
								this.config.is_admin
									? '<button type="button" class="qola-ai-link-btn" data-card-action="open-settings">去配置 Qola AI Settings</button>'
									: "请联系系统管理员完成配置。"
							}
						</div>`
					: "";

				this.$messages.html(`
					<div class="qola-ai-welcome">
						<div class="qola-ai-welcome-title">你好，我是 Qola 智能助手</div>
						<p class="qola-ai-welcome-desc">我可以帮你快速查找 ERPNext 功能入口与说明、一键打开菜单，还能在表单页自动帮你填写内容。</p>
						${configNotice}
					</div>
				`);
				this.renderSuggestions(qola_erp.ai.ActionRunner.getPageContext());
				return;
			}

			this.$suggestions.empty().hide();
			for (const msg of this.messages) {
				this.appendMessageDom(msg);
			}
			this.scrollToBottom();
		}

		buildActionCardsDom(actionResults) {
			if (!Array.isArray(actionResults) || !actionResults.length) return null;

			const $cards = $('<div class="qola-ai-action-list"></div>');
			for (const item of actionResults) {
				const statusClass = item.ok ? "is-ok" : "is-warn";
				const $card = $(`
					<div class="qola-ai-action-card ${statusClass}">
						<div class="qola-ai-action-summary">${escapeHtml(item.summary || "")}</div>
					</div>
				`);

				if (Array.isArray(item.details) && item.details.length) {
					const listHtml = item.details
						.slice(0, 8)
						.map((line) => `<li>${escapeHtml(line)}</li>`)
						.join("");
					$card.append(`<ul class="qola-ai-action-details">${listHtml}</ul>`);
				}

				const $btns = $('<div class="qola-ai-action-btns"></div>');
				if (item.action && item.action.type === "navigate") {
					const $reopen = $(
						'<button type="button" class="qola-ai-mini-btn" data-card-action="re-navigate">再次打开</button>'
					);
					$reopen.data("payload", item.action);
					$btns.append($reopen);
				}
				if (item.snapshotId && this.undoSnapshots.has(item.snapshotId)) {
					$btns.append(
						`<button type="button" class="qola-ai-mini-btn" data-card-action="undo-fill" data-snapshot-id="${escapeHtml(item.snapshotId)}">撤销填写</button>`
					);
				}
				if (item.ok && isMobileViewport()) {
					$btns.append(
						'<button type="button" class="qola-ai-mini-btn is-primary" data-card-action="view-page">查看页面</button>'
					);
				}
				if ($btns.children().length) {
					$card.append($btns);
				}
				$cards.append($card);
			}
			return $cards;
		}

		appendMessageDom(msg) {
			const isUser = msg.role === "user";
			const bodyHtml = isUser
				? `<p>${escapeHtml(msg.content).replace(/\n/g, "<br>")}</p>`
				: `<div class="qola-ai-md">${qola_erp.ai.MarkdownRenderer.render(msg.content)}</div>`;

			const $item = $(`
				<div class="qola-ai-msg ${isUser ? "is-user" : "is-assistant"}">
					<div class="qola-ai-bubble">${bodyHtml}</div>
				</div>
			`);

			if (!isUser) {
				const $cards = this.buildActionCardsDom(msg.actionResults);
				if ($cards) {
					$item.find(".qola-ai-bubble").append($cards);
				}
			}

			this.$messages.append($item);
		}

		/** 创建流式输出专用的助手消息气泡（内含进度状态行与增量正文容器） */
		createStreamingBubble(initialStatus) {
			const $item = $(`
				<div class="qola-ai-msg is-assistant is-streaming">
					<div class="qola-ai-bubble">
						<div class="qola-ai-stream-status" data-role="stream-status">
							<span class="qola-ai-spinner" aria-hidden="true"></span>
							<span class="qola-ai-thinking-text">${escapeHtml(initialStatus || "正在理解你的需求…")}</span>
						</div>
						<div class="qola-ai-md" data-role="stream-content" style="display:none;"></div>
					</div>
				</div>
			`);
			this.$messages.append($item);
			this.scrollToBottom();
			return {
				$item,
				$bubble: $item.find(".qola-ai-bubble"),
				$status: $item.find('[data-role="stream-status"]'),
				$statusText: $item.find(".qola-ai-thinking-text"),
				$content: $item.find('[data-role="stream-content"]'),
			};
		}

		isNearBottom() {
			const el = this.$messages[0];
			if (!el) return true;
			return el.scrollHeight - el.scrollTop - el.clientHeight <= AUTO_SCROLL_THRESHOLD_PX;
		}

		scrollToBottom() {
			const el = this.$messages[0];
			if (el) {
				el.scrollTop = el.scrollHeight;
			}
		}

		setSending(flag) {
			const sending = Boolean(flag);
			this.isSending = sending;
			this.$sendBtn
				.toggleClass("is-sending", sending)
				.attr("aria-busy", sending ? "true" : "false")
				.attr("aria-label", sending ? "停止生成" : "发送")
				.attr("title", sending ? "停止生成" : "发送");
			this.$input.prop("disabled", sending);
		}

		async handleSend() {
			if (this.isSending) return;
			const text = String(this.$input.val() || "").trim();
			if (!text) return;

			// 首次发送先清掉欢迎态
			if (!this.messages.length) {
				this.$messages.empty();
				this.$suggestions.empty().hide();
			}

			const userMsg = { role: "user", content: text };
			// 过滤错误提示消息，保留精简的已执行动作摘要，避免模型误以为纯文本即可触发页面操作
			const historyPayload = this.messages
				.filter((m) => !m.isError)
				.slice(-12)
				.map((m) => {
					const entry = { role: m.role, content: m.content };
					if (m.role === "assistant") {
						const actions = serializeHistoryActions(m.actionResults);
						if (actions) entry.actions = actions;
					}
					return entry;
				});

			this.messages.push(userMsg);
			this.saveHistory();
			this.appendMessageDom(userMsg);

			this.$input.val("");
			this.autoResizeInput();
			this.setSending(true);

			const seq = ++this.streamSeq;
			const isStale = () => seq !== this.streamSeq;
			const controller = new AbortController();
			this.abortController = controller;

			const pageContext = qola_erp.ai.ActionRunner.getPageContext();
			const bubble = this.createStreamingBubble("正在理解你的需求…");

			let streamText = "";
			let doneEvent = null;
			let errorMessage = null;
			let renderTimer = null;
			let renderRaf = null;
			let lastRenderAt = 0;

			const cancelScheduledRender = () => {
				if (renderTimer !== null) {
					clearTimeout(renderTimer);
					renderTimer = null;
				}
				if (renderRaf !== null) {
					cancelAnimationFrame(renderRaf);
					renderRaf = null;
				}
			};

			const renderContentNow = (contentText) => {
				cancelScheduledRender();
				if (isStale()) return;
				lastRenderAt = performance.now();
				const shouldStick = this.isNearBottom();

				if (contentText) {
					bubble.$content.html(qola_erp.ai.MarkdownRenderer.render(contentText)).show();
					bubble.$status.hide();
				} else {
					bubble.$content.empty().hide();
					bubble.$status.show();
				}

				if (shouldStick) {
					this.scrollToBottom();
				}
			};

			const scheduleRender = () => {
				if (renderTimer !== null || renderRaf !== null) return;
				const elapsed = performance.now() - lastRenderAt;
				const flush = () => {
					renderRaf = requestAnimationFrame(() => {
						renderRaf = null;
						renderContentNow(streamText);
					});
				};
				if (elapsed >= STREAM_RENDER_INTERVAL_MS) {
					flush();
				} else {
					renderTimer = setTimeout(() => {
						renderTimer = null;
						flush();
					}, STREAM_RENDER_INTERVAL_MS - elapsed);
				}
			};

			const updateStatus = (statusText) => {
				if (isStale() || !statusText) return;
				const shouldStick = this.isNearBottom();
				bubble.$statusText.text(statusText);
				bubble.$status.show();
				if (shouldStick) {
					this.scrollToBottom();
				}
			};

			try {
				await qola_erp.ai.StreamClient.streamChat({
					message: text,
					history: historyPayload,
					pageContext,
					signal: controller.signal,
					onStatus: (statusText) => {
						updateStatus(statusText);
					},
					onDelta: (chunk) => {
						if (isStale()) return;
						streamText += chunk;
						scheduleRender();
					},
					onReplace: (nextContent) => {
						if (isStale()) return;
						streamText = nextContent || "";
						renderContentNow(streamText);
					},
					onDone: (event) => {
						if (isStale()) return;
						doneEvent = event;
					},
					onError: (errText) => {
						if (isStale()) return;
						errorMessage = errText;
					},
				});

				if (isStale()) return;

				if (errorMessage) {
					const finalContent = streamText.trim()
						? `${streamText.trim()}\n\n⚠️ ${errorMessage}`
						: `⚠️ ${errorMessage}`;
					renderContentNow(finalContent);
					bubble.$status.remove();
					bubble.$item.removeClass("is-streaming");
					const warnMsg = {
						role: "assistant",
						content: finalContent,
						isError: !streamText.trim(),
					};
					this.messages.push(warnMsg);
					this.saveHistory();
					return;
				}

				if (!this.config.configured) {
					this.applyConfig({ configured: true });
				}

				const finalReply = (doneEvent && doneEvent.reply) || streamText.trim();
				if (!finalReply) {
					const fallbackErr = "⚠️ 连接意外中断，请稍后重试。";
					renderContentNow(fallbackErr);
					bubble.$status.remove();
					bubble.$item.removeClass("is-streaming");
					this.messages.push({ role: "assistant", content: fallbackErr, isError: true });
					this.saveHistory();
					return;
				}

				// 先以最终文本执行一次完整渲染，确保 Markdown 语法完整闭合
				renderContentNow(finalReply);

				const actions = (doneEvent && Array.isArray(doneEvent.actions) && doneEvent.actions) || [];
				let actionResults = [];

				if (actions.length) {
					updateStatus("正在执行页面操作…");
					const rawResults = await qola_erp.ai.ActionRunner.runActions(actions);
					if (isStale()) return;

					actionResults = rawResults.map((r) => {
						const item = {
							ok: r.ok,
							summary: r.summary,
							details: r.details || [],
							action: r.action,
						};
						if (r.undo_snapshot) {
							const snapId = `snap_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
							this.undoSnapshots.set(snapId, r.undo_snapshot);
							item.snapshotId = snapId;
						}
						return item;
					});

					const $cards = this.buildActionCardsDom(actionResults);
					if ($cards) {
						bubble.$bubble.append($cards);
					}
					this.updatePageContextBar();
				}

				bubble.$status.remove();
				bubble.$item.removeClass("is-streaming");
				if (this.isNearBottom()) {
					this.scrollToBottom();
				}

				this.messages.push({
					role: "assistant",
					content: finalReply,
					actionResults,
				});
				this.saveHistory();
			} catch (err) {
				cancelScheduledRender();
				if (isStale()) return;

				if (err && err.name === "AbortError") {
					bubble.$status.remove();
					bubble.$item.removeClass("is-streaming");
					const partial = streamText.trim();
					if (partial) {
						renderContentNow(partial);
						this.messages.push({ role: "assistant", content: partial });
						this.saveHistory();
					} else {
						bubble.$item.remove();
					}
					return;
				}

				const errText = (err && err.message) || "请求失败，请稍后重试。";
				const finalContent = streamText.trim()
					? `${streamText.trim()}\n\n⚠️ ${errText}`
					: `⚠️ ${errText}`;
				renderContentNow(finalContent);
				bubble.$status.remove();
				bubble.$item.removeClass("is-streaming");
				this.messages.push({
					role: "assistant",
					content: finalContent,
					isError: !streamText.trim(),
				});
				this.saveHistory();
			} finally {
				cancelScheduledRender();
				if (!isStale()) {
					this.abortController = null;
					this.setSending(false);
					if (this.isOpen && !isMobileViewport()) {
						this.$input.trigger("focus");
					}
				}
			}
		}
	}

	function bindConfigRealtime() {
		if (window.__qola_ai_config_realtime_bound) return;
		if (!window.frappe || !frappe.realtime || typeof frappe.realtime.on !== "function") return;
		if (!frappe.session || frappe.session.user === "Guest") return;

		window.__qola_ai_config_realtime_bound = true;
		frappe.realtime.on("qola_ai_config_updated", (data) => {
			if (!data || typeof data !== "object") return;
			if (qola_erp.ai.widget) {
				qola_erp.ai.widget.applyConfig(data);
				return;
			}
			if (frappe.boot) {
				frappe.boot.qola_ai = Object.assign({}, frappe.boot.qola_ai, data);
			}
			if (data.enabled) {
				mountWidget();
			}
		});
	}

	function mountWidget() {
		bindConfigRealtime();
		if (window.__qola_ai_widget_mounted) return;
		if (!window.frappe || !frappe.boot || !frappe.session) return;
		if (frappe.session.user === "Guest") return;

		const bootConfig = frappe.boot.qola_ai;
		if (!bootConfig || !bootConfig.enabled) return;

		window.__qola_ai_widget_mounted = true;
		qola_erp.ai.widget = new QolaAIChatWidget(bootConfig);
	}

	$(document).ready(mountWidget);
})();
