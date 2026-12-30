/**
 * Qola 智能助手前端动作执行器：
 * 1. 采集当前页面/表单上下文（供后端精准理解用户所在位置）
 * 2. 执行路由跳转（支持工作区、列表、新建完整表单、报表、页面、仪表盘）
 * 3. 执行表单自动填写（支持主表联动顺序、子表空行复用、字段高亮与一键撤销，绝不自动保存）
 */

frappe.provide("qola_erp.ai");

(function () {
	"use strict";

	// 主表优先填写的联动源字段（确保带出默认税率、币种、地址等不覆盖后续字段）
	const PRIORITY_FIELDS = [
		"company",
		"customer",
		"supplier",
		"party_type",
		"party",
		"employee",
		"project",
		"currency",
		"selling_price_list",
		"buying_price_list",
		"price_list",
		"set_warehouse",
		"warehouse",
	];

	// 子表优先填写的触发字段（如物料编码先触发带出名称/单位/单价，再填数量与自定义价格）
	const CHILD_PRIORITY_FIELDS = [
		"item_code",
		"account",
		"expense_type",
		"salary_component",
		"warehouse",
		"s_warehouse",
		"t_warehouse",
	];

	const INTERNAL_ROW_KEYS = new Set([
		"name",
		"owner",
		"creation",
		"modified",
		"modified_by",
		"docstatus",
		"idx",
		"parent",
		"parentfield",
		"parenttype",
		"doctype",
		"__islocal",
		"__unsaved",
		"__checked",
	]);

	function sleep(ms) {
		return new Promise((resolve) => setTimeout(resolve, ms));
	}

	/** 判断当前路由是否正处于表单视图且与 cur_frm 匹配 */
	function getActiveForm() {
		const route = frappe.get_route ? frappe.get_route() : [];
		if (route[0] !== "Form" || !window.cur_frm || !window.cur_frm.doc) {
			return null;
		}
		if (route[1] && window.cur_frm.doctype !== route[1]) {
			return null;
		}
		return window.cur_frm;
	}

	/** 采集当前页面上下文（仅发送精简有效信息，减少传输与 Token 消耗） */
	function getPageContext() {
		const route = frappe.get_route ? frappe.get_route() : [];
		const pageTitle =
			(window.cur_page &&
				window.cur_page.page &&
				window.cur_page.page.title) ||
			document.title ||
			"";

		const ctx = {
			route: route.join("/"),
			view: route[0] || "",
			title: String(pageTitle).trim().slice(0, 80),
		};

		const frm = getActiveForm();
		if (frm) {
			ctx.doctype = frm.doctype;
			ctx.docname = frm.docname;
			ctx.is_new = Boolean(frm.is_new && frm.is_new());
			ctx.docstatus = Number(frm.doc.docstatus || 0);

			const values = {};
			const fields = (frm.meta && frm.meta.fields) || [];
			let count = 0;
			for (const df of fields) {
				if (count >= 25) break;
				if (!df.fieldname || df.hidden) continue;
				if (
					[
						"Section Break",
						"Column Break",
						"Tab Break",
						"Table",
						"HTML",
						"HTML Editor",
						"Text Editor",
						"Code",
						"Password",
					].includes(df.fieldtype)
				) {
					continue;
				}
				const val = frm.doc[df.fieldname];
				if (val === undefined || val === null || val === "") continue;
				const strVal = String(val);
				if (strVal.length > 120) continue;
				values[df.fieldname] = val;
				count += 1;
			}
			ctx.values = values;
		} else if (route[0] === "List" && route[1]) {
			ctx.list_doctype = route[1];
		}

		return ctx;
	}

	/** 打开指定 DocType 的完整新建表单（避开 Quick Entry 弹窗，便于直接自动填写） */
	function openNewDocForm(doctype) {
		return new Promise((resolve, reject) => {
			frappe.model.with_doctype(doctype, () => {
				try {
					const doc = frappe.model.get_new_doc(doctype);
					frappe.route_flags.jump = true;
					Promise.resolve(frappe.set_route("Form", doctype, doc.name))
						.then(() => resolve(doc.name))
						.catch(reject);
				} catch (err) {
					reject(err);
				}
			});
		});
	}

	/** 轮询等待目标表单在前端渲染就绪 */
	async function waitForForm(doctype, expectedDocname, timeoutMs = 6000) {
		const deadline = Date.now() + timeoutMs;
		while (Date.now() < deadline) {
			const frm = getActiveForm();
			if (
				frm &&
				frm.doctype === doctype &&
				(!expectedDocname || frm.docname === expectedDocname) &&
				frm.fields_dict &&
				!frm.is_loading
			) {
				await sleep(160);
				return frm;
			}
			await sleep(120);
		}
		return null;
	}

	/** 执行路由跳转动作 */
	async function executeNavigate(action) {
		const targetType = action.target_type;
		const targetName = action.target_name;
		const view = (action.view || "").toLowerCase();

		frappe.route_flags.jump = true;

		if (targetType === "DocType") {
			if (view === "new") {
				await openNewDocForm(targetName);
				return {
					ok: true,
					summary: `已打开新建「${action.label || targetName}」表单`,
				};
			}
			if (view === "form") {
				await frappe.set_route("Form", targetName, action.docname || targetName);
				return {
					ok: true,
					summary: `已打开「${action.label || targetName}」`,
				};
			}
			await frappe.set_route("List", targetName);
			return {
				ok: true,
				summary: `已打开「${action.label || targetName}」列表`,
			};
		}

		if (targetType === "Report") {
			const reportInfo =
				(frappe.boot &&
					frappe.boot.allowed_reports &&
					frappe.boot.allowed_reports[targetName]) ||
				null;
			if (
				reportInfo &&
				reportInfo.report_type === "Report Builder" &&
				reportInfo.ref_doctype
			) {
				await frappe.set_route("List", reportInfo.ref_doctype, "Report", targetName);
			} else {
				await frappe.set_route("query-report", targetName);
			}
			return { ok: true, summary: `已打开报表「${action.label || targetName}」` };
		}

		if (targetType === "Page") {
			await frappe.set_route(targetName);
			return { ok: true, summary: `已打开页面「${action.label || targetName}」` };
		}

		if (targetType === "Workspace") {
			await frappe.set_route("Workspaces", targetName);
			return { ok: true, summary: `已打开工作区「${action.label || targetName}」` };
		}

		if (targetType === "Dashboard") {
			await frappe.set_route("dashboard-view", targetName);
			return { ok: true, summary: `已打开仪表盘「${action.label || targetName}」` };
		}

		return { ok: false, summary: `不支持的跳转目标：${targetName}` };
	}

	/** 判断子表某一行是否为空白默认行 */
	function isEmptyChildRow(row) {
		if (!row) return false;
		for (const key of Object.keys(row)) {
			if (INTERNAL_ROW_KEYS.has(key)) continue;
			const val = row[key];
			if (val !== undefined && val !== null && val !== "" && val !== 0) {
				return false;
			}
		}
		return true;
	}

	/** 提取干净的子表行数据（用于撤销快照） */
	function cloneChildRows(rows) {
		return (rows || []).map((row) => {
			const copy = {};
			for (const key of Object.keys(row)) {
				if (!INTERNAL_ROW_KEYS.has(key)) {
					copy[key] = row[key];
				}
			}
			return copy;
		});
	}

	/** 对刚自动填写的字段施加短暂淡蓝高亮并滚动至首个字段 */
	function highlightFields(frm, fieldnames) {
		let scrolled = false;
		for (const fname of fieldnames) {
			const fieldObj = frm.fields_dict && frm.fields_dict[fname];
			const $wrapper = fieldObj && fieldObj.$wrapper;
			if (!$wrapper || !$wrapper.length) continue;

			$wrapper.removeClass("qola-ai-field-highlight");
			// 触发一次重排确保重复填写时动画重新播放
			void $wrapper[0].offsetWidth;
			$wrapper.addClass("qola-ai-field-highlight");

			if (!scrolled && $wrapper.is(":visible")) {
				scrolled = true;
				try {
					$wrapper[0].scrollIntoView({ behavior: "smooth", block: "center" });
				} catch (_e) {
					// 忽略低版本浏览器平滑滚动兼容差异
				}
			}
			setTimeout(() => $wrapper.removeClass("qola-ai-field-highlight"), 2800);
		}
	}

	/** 执行前端自动填表动作（支持主表 + 子表，返回撤销快照） */
	async function executeFillForm(action) {
		const doctype = action.doctype;
		let expectedDocname = null;

		if (action.open_new) {
			expectedDocname = await openNewDocForm(doctype);
		} else if (action.open_single) {
			frappe.route_flags.jump = true;
			await frappe.set_route("Form", doctype, doctype);
			expectedDocname = doctype;
		}

		let frm = getActiveForm();
		if (!frm || frm.doctype !== doctype || (expectedDocname && frm.docname !== expectedDocname)) {
			frm = await waitForForm(doctype, expectedDocname);
		}

		if (!frm || frm.doctype !== doctype) {
			return {
				ok: false,
				summary: `未能就绪「${action.label || doctype}」表单，请先手动打开该页面后再试`,
			};
		}

		if (Number(frm.doc.docstatus || 0) !== 0) {
			return {
				ok: false,
				summary: `当前「${action.label || doctype}」已提交或已取消，无法直接编辑`,
			};
		}

		const fields = action.fields || {};
		const fieldLabels = action.field_labels || {};
		const childTables = action.child_tables || [];

		// 1. 记录撤销快照（主表旧值 + 子表旧数据）
		const snapshot = {
			doctype: frm.doctype,
			docname: frm.docname,
			fields: {},
			child_tables: {},
		};
		for (const fname of Object.keys(fields)) {
			snapshot.fields[fname] = frm.doc[fname];
		}
		for (const tSpec of childTables) {
			snapshot.child_tables[tSpec.fieldname] = cloneChildRows(frm.doc[tSpec.fieldname]);
		}

		// 2. 按优先级填写主表字段（先填联动源字段，再填其他字段）
		const fieldKeys = Object.keys(fields).sort((a, b) => {
			const pa = PRIORITY_FIELDS.indexOf(a);
			const pb = PRIORITY_FIELDS.indexOf(b);
			if (pa === -1 && pb === -1) return 0;
			if (pa === -1) return 1;
			if (pb === -1) return -1;
			return pa - pb;
		});

		const appliedDetails = [];
		const touchedFieldnames = [];

		for (const fname of fieldKeys) {
			if (!frm.fields_dict || !frm.fields_dict[fname]) continue;
			try {
				await frm.set_value(fname, fields[fname]);
				touchedFieldnames.push(fname);
				appliedDetails.push(`${fieldLabels[fname] || fname}：${fields[fname]}`);
				if (PRIORITY_FIELDS.includes(fname)) {
					// 给 ERPNext 联动脚本短暂执行窗口，避免覆盖后续填入字段
					await sleep(120);
				}
			} catch (err) {
				console.warn("[Qola AI] 字段填写失败:", fname, err);
			}
		}

		// 3. 填写子表行（走 frappe.model.set_value 保留明细自动算价/带出逻辑）
		for (const tSpec of childTables) {
			const tField = tSpec.fieldname;
			if (!frm.fields_dict || !frm.fields_dict[tField]) continue;

			const rows = tSpec.rows || [];
			if (!rows.length) continue;

			if (tSpec.mode === "replace") {
				frm.clear_table(tField);
			}

			let addedCount = 0;
			for (const rowData of rows) {
				const existingRows = frm.doc[tField] || [];
				let targetRow = null;
				// ERPNext 新建单据常自带 1 行空白明细，追加时优先复用避免留下空行
				if (existingRows.length === 1 && isEmptyChildRow(existingRows[0])) {
					targetRow = existingRows[0];
				} else {
					targetRow = frm.add_child(tField);
				}

				const colKeys = Object.keys(rowData).sort((a, b) => {
					const pa = CHILD_PRIORITY_FIELDS.indexOf(a);
					const pb = CHILD_PRIORITY_FIELDS.indexOf(b);
					if (pa === -1 && pb === -1) return 0;
					if (pa === -1) return 1;
					if (pb === -1) return -1;
					return pa - pb;
				});

				for (const col of colKeys) {
					try {
						await frappe.model.set_value(targetRow.doctype, targetRow.name, col, rowData[col]);
						if (CHILD_PRIORITY_FIELDS.includes(col)) {
							await sleep(120);
						}
					} catch (err) {
						console.warn("[Qola AI] 子表字段填写失败:", tField, col, err);
					}
				}
				addedCount += 1;
			}

			frm.refresh_field(tField);
			touchedFieldnames.push(tField);
			appliedDetails.push(`${tSpec.label || tField}：已填 ${addedCount} 行`);
		}

		highlightFields(frm, touchedFieldnames);

		if (!appliedDetails.length) {
			return {
				ok: false,
				summary: "当前页面没有匹配到可写入的字段，请检查表单状态",
			};
		}

		return {
			ok: true,
			summary: `已在「${action.label || doctype}」自动填写 ${appliedDetails.length} 项（未自动保存）`,
			details: appliedDetails,
			undo_snapshot: snapshot,
		};
	}

	/** 一键撤销最近一次自动填表 */
	async function undoFill(snapshot) {
		if (!snapshot) return { ok: false, message: "没有可撤销的记录" };

		const frm = getActiveForm();
		if (!frm || frm.doctype !== snapshot.doctype || frm.docname !== snapshot.docname) {
			return {
				ok: false,
				message: "当前页面已切换，无法撤销原表单的填写",
			};
		}
		if (Number(frm.doc.docstatus || 0) !== 0) {
			return { ok: false, message: "单据已提交或已取消，无法撤销" };
		}

		for (const [fname, oldVal] of Object.entries(snapshot.fields || {})) {
			if (frm.fields_dict && frm.fields_dict[fname]) {
				await frm.set_value(fname, oldVal === undefined ? null : oldVal);
			}
		}

		for (const [tField, oldRows] of Object.entries(snapshot.child_tables || {})) {
			if (!frm.fields_dict || !frm.fields_dict[tField]) continue;
			frm.clear_table(tField);
			for (const rowData of oldRows || []) {
				const row = frm.add_child(tField);
				Object.assign(row, rowData);
			}
			frm.refresh_field(tField);
		}

		frappe.show_alert({ message: "已撤销刚才的自动填写", indicator: "blue" });
		return { ok: true, message: "已恢复原字段内容" };
	}

	/** 顺序执行后端返回的全部前端动作 */
	async function runActions(actions) {
		const results = [];
		for (const action of actions || []) {
			try {
				if (action.type === "navigate") {
					const res = await executeNavigate(action);
					results.push({ action, ...res });
				} else if (action.type === "fill_form") {
					const res = await executeFillForm(action);
					results.push({ action, ...res });
				}
			} catch (err) {
				console.error("[Qola AI] 动作执行失败:", action, err);
				results.push({
					action,
					ok: false,
					summary: `操作执行失败：${(err && err.message) || "未知错误"}`,
				});
			}
		}
		return results;
	}

	qola_erp.ai.ActionRunner = {
		getPageContext,
		executeNavigate,
		executeFillForm,
		undoFill,
		runActions,
	};
})();
