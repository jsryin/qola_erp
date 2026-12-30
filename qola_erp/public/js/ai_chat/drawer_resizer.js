/**
 * Qola 智能助手电脑端侧边栏宽度拖拽控制器
 * 能力：
 * 1. 支持左边缘手柄拖拽调节宽度（Pointer Events + rAF 合帧，零卡顿、防 iframe 丢事件）
 * 2. 使用 localStorage 按用户持久化记住宽度，窗口缩放时自动钳制但不覆写偏好值
 * 3. 支持双击手柄恢复默认宽度及键盘方向键无障碍微调
 * 4. 仅在电脑端视口生效，移动端自动让渡全宽样式
 */

frappe.provide("qola_erp.ai");

(function () {
	"use strict";

	const STORAGE_PREFIX = "qola_ai_drawer_width_v1_";
	const DEFAULT_WIDTH = 400;
	const MIN_WIDTH = 320;
	const MAX_VIEWPORT_RATIO = 0.85;
	const MIN_LEFT_SPACE = 120;
	const KEYBOARD_STEP = 24;
	const KEYBOARD_STEP_LARGE = 64;
	const MOBILE_BREAKPOINT = 768;
	const RESET_TRANSITION_MS = 200;

	function getWidthStorageKey() {
		const user =
			(window.frappe && frappe.session && frappe.session.user) || "default";
		return `${STORAGE_PREFIX}${user}`;
	}

	function createDebounce(fn, wait) {
		if (window.frappe && frappe.utils && typeof frappe.utils.debounce === "function") {
			return frappe.utils.debounce(fn, wait);
		}
		let timer = null;
		const debounced = function (...args) {
			clearTimeout(timer);
			timer = setTimeout(() => fn.apply(this, args), wait);
		};
		debounced.cancel = () => clearTimeout(timer);
		return debounced;
	}

	class DrawerResizer {
		/**
		 * @param {object} options
		 * @param {HTMLElement} options.rootEl 聊天根容器 (.qola-ai-root)
		 * @param {HTMLElement} options.drawerEl 侧边栏容器 (.qola-ai-drawer)
		 * @param {HTMLElement} options.handleEl 左侧拖拽手柄 (.qola-ai-resizer)
		 * @param {number} [options.defaultWidth=400] 默认宽度（px）
		 * @param {number} [options.minWidth=320] 最小宽度（px）
		 * @param {number} [options.mobileBreakpoint=768] 移动端断点（px）
		 */
		constructor(options) {
			this.rootEl = options.rootEl;
			this.drawerEl = options.drawerEl;
			this.handleEl = options.handleEl;
			this.defaultWidth = options.defaultWidth || DEFAULT_WIDTH;
			this.minWidth = options.minWidth || MIN_WIDTH;
			this.mobileBreakpoint = options.mobileBreakpoint || MOBILE_BREAKPOINT;

			this.storageKey = getWidthStorageKey();
			// 记录用户偏好的目标宽度（null 表示使用默认宽度）；窗口缩小只钳制渲染，不覆写用户偏好
			this.preferredWidth = this.loadWidth();
			this.currentWidth = this.defaultWidth;

			this.isDragging = false;
			this.activePointerId = null;
			this.dragStartX = 0;
			this.dragStartWidth = 0;
			this.pendingClientX = 0;
			this.didMove = false;
			this.rafId = 0;
			this.resetTimer = 0;

			this.onPointerDown = this.onPointerDown.bind(this);
			this.onPointerMove = this.onPointerMove.bind(this);
			this.onPointerEnd = this.onPointerEnd.bind(this);
			this.onDoubleClick = this.onDoubleClick.bind(this);
			this.onKeyDown = this.onKeyDown.bind(this);
			this.onWindowBlur = this.onWindowBlur.bind(this);
			this.onWindowResize = createDebounce(() => this.syncToViewport(), 100);

			if (!this.drawerEl || !this.handleEl) return;

			this.syncToViewport();
			this.bindEvents();
		}

		isDesktopViewport() {
			return window.innerWidth >= this.mobileBreakpoint;
		}

		getMaxWidth() {
			const byRatio = Math.floor(window.innerWidth * MAX_VIEWPORT_RATIO);
			const byRemain = window.innerWidth - MIN_LEFT_SPACE;
			return Math.max(this.minWidth, Math.min(byRatio, byRemain));
		}

		clampWidth(width) {
			const maxWidth = this.getMaxWidth();
			return Math.round(Math.min(Math.max(width, this.minWidth), maxWidth));
		}

		loadWidth() {
			try {
				const raw = localStorage.getItem(this.storageKey);
				if (!raw) return null;
				const parsed = Number.parseInt(raw, 10);
				return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
			} catch (_e) {
				return null;
			}
		}

		saveWidth(width) {
			try {
				localStorage.setItem(this.storageKey, String(Math.round(width)));
			} catch (_e) {
				// 忽略隐私模式或存储受限异常
			}
		}

		clearSavedWidth() {
			try {
				localStorage.removeItem(this.storageKey);
			} catch (_e) {
				// 忽略隐私模式或存储受限异常
			}
		}

		updateAria(width) {
			if (!this.handleEl) return;
			this.handleEl.setAttribute("aria-valuemin", String(this.minWidth));
			this.handleEl.setAttribute("aria-valuemax", String(this.getMaxWidth()));
			this.handleEl.setAttribute("aria-valuenow", String(Math.round(width)));
		}

		applyWidth(width) {
			const clamped = this.clampWidth(width);
			this.currentWidth = clamped;
			this.drawerEl.style.setProperty("--qola-ai-drawer-width", `${clamped}px`);
			this.updateAria(clamped);
			return clamped;
		}

		/** 根据当前视口尺寸同步宽度（仅桌面端设置变量，移动端自动使用全宽 CSS） */
		syncToViewport() {
			if (!this.isDesktopViewport()) {
				if (this.isDragging) {
					this.finishDrag(false);
				}
				return;
			}

			if (this.preferredWidth !== null) {
				this.applyWidth(this.preferredWidth);
			} else {
				this.drawerEl.style.removeProperty("--qola-ai-drawer-width");
				this.currentWidth = this.clampWidth(this.defaultWidth);
				this.updateAria(this.currentWidth);
			}
		}

		/** 恢复默认宽度并清除记忆（附带平滑过渡） */
		resetWidth() {
			if (!this.isDesktopViewport()) return;

			this.preferredWidth = null;
			this.clearSavedWidth();

			this.drawerEl.classList.add("is-resetting");
			clearTimeout(this.resetTimer);
			this.drawerEl.style.removeProperty("--qola-ai-drawer-width");
			this.currentWidth = this.clampWidth(this.defaultWidth);
			this.updateAria(this.currentWidth);

			this.resetTimer = setTimeout(() => {
				this.drawerEl.classList.remove("is-resetting");
			}, RESET_TRANSITION_MS);
		}

		bindEvents() {
			this.handleEl.addEventListener("pointerdown", this.onPointerDown);
			this.handleEl.addEventListener("dblclick", this.onDoubleClick);
			this.handleEl.addEventListener("keydown", this.onKeyDown);
			window.addEventListener("resize", this.onWindowResize);
		}

		onPointerDown(e) {
			if (!this.isDesktopViewport()) return;
			// 仅响应鼠标主键或触控/手写笔按下
			if (e.pointerType === "mouse" && e.button !== 0) return;

			e.preventDefault();
			clearTimeout(this.resetTimer);
			this.drawerEl.classList.remove("is-resetting");

			this.isDragging = true;
			this.activePointerId = e.pointerId;
			this.dragStartX = e.clientX;
			this.pendingClientX = e.clientX;
			this.dragStartWidth = Math.round(this.drawerEl.getBoundingClientRect().width);
			this.didMove = false;

			if (this.rootEl) {
				this.rootEl.classList.add("is-resizing");
			}
			document.body.classList.add("qola-ai-resizing");

			if (typeof this.handleEl.setPointerCapture === "function") {
				try {
					this.handleEl.setPointerCapture(e.pointerId);
				} catch (_err) {
					// 忽略合成事件等场景的捕获失败，依赖 window 监听兜底
				}
			}

			window.addEventListener("pointermove", this.onPointerMove);
			window.addEventListener("pointerup", this.onPointerEnd);
			window.addEventListener("pointercancel", this.onPointerEnd);
			window.addEventListener("blur", this.onWindowBlur);
		}

		onPointerMove(e) {
			if (!this.isDragging) return;
			if (this.activePointerId !== null && e.pointerId !== this.activePointerId) return;

			this.pendingClientX = e.clientX;
			if (Math.abs(e.clientX - this.dragStartX) >= 1) {
				this.didMove = true;
			}

			if (!this.rafId) {
				this.rafId = window.requestAnimationFrame(() => {
					this.rafId = 0;
					if (!this.isDragging) return;
					const nextWidth = this.dragStartWidth + (this.dragStartX - this.pendingClientX);
					this.applyWidth(nextWidth);
				});
			}
		}

		onPointerEnd(e) {
			if (!this.isDragging) return;
			if (this.activePointerId !== null && e.pointerId !== this.activePointerId) return;

			if (this.didMove) {
				const finalWidth = this.dragStartWidth + (this.dragStartX - e.clientX);
				this.applyWidth(finalWidth);
			}
			this.finishDrag(this.didMove);
		}

		onWindowBlur() {
			if (this.isDragging) {
				this.finishDrag(this.didMove);
			}
		}

		finishDrag(shouldPersist) {
			if (this.rafId) {
				window.cancelAnimationFrame(this.rafId);
				this.rafId = 0;
			}

			if (
				this.activePointerId !== null &&
				typeof this.handleEl.hasPointerCapture === "function" &&
				this.handleEl.hasPointerCapture(this.activePointerId)
			) {
				try {
					this.handleEl.releasePointerCapture(this.activePointerId);
				} catch (_err) {
					// 忽略释放捕获异常
				}
			}

			window.removeEventListener("pointermove", this.onPointerMove);
			window.removeEventListener("pointerup", this.onPointerEnd);
			window.removeEventListener("pointercancel", this.onPointerEnd);
			window.removeEventListener("blur", this.onWindowBlur);

			this.isDragging = false;
			this.activePointerId = null;

			if (this.rootEl) {
				this.rootEl.classList.remove("is-resizing");
			}
			document.body.classList.remove("qola-ai-resizing");

			if (shouldPersist) {
				this.preferredWidth = this.currentWidth;
				this.saveWidth(this.currentWidth);
			}
		}

		onDoubleClick(e) {
			e.preventDefault();
			this.resetWidth();
		}

		onKeyDown(e) {
			if (!this.isDesktopViewport()) return;

			const step = e.shiftKey ? KEYBOARD_STEP_LARGE : KEYBOARD_STEP;
			if (e.key === "ArrowLeft") {
				e.preventDefault();
				const width = this.applyWidth(this.currentWidth + step);
				this.preferredWidth = width;
				this.saveWidth(width);
			} else if (e.key === "ArrowRight") {
				e.preventDefault();
				const width = this.applyWidth(this.currentWidth - step);
				this.preferredWidth = width;
				this.saveWidth(width);
			} else if (e.key === "Home") {
				e.preventDefault();
				this.resetWidth();
			}
		}

		/** 中止进行中的拖拽（如抽屉被快捷键关闭时调用） */
		cancelDrag() {
			if (this.isDragging) {
				this.finishDrag(false);
			}
		}

		destroy() {
			this.cancelDrag();
			clearTimeout(this.resetTimer);
			if (this.onWindowResize && typeof this.onWindowResize.cancel === "function") {
				this.onWindowResize.cancel();
			}
			this.handleEl.removeEventListener("pointerdown", this.onPointerDown);
			this.handleEl.removeEventListener("dblclick", this.onDoubleClick);
			this.handleEl.removeEventListener("keydown", this.onKeyDown);
			window.removeEventListener("resize", this.onWindowResize);
		}
	}

	qola_erp.ai.DrawerResizer = DrawerResizer;
})();
