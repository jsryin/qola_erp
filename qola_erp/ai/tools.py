# Copyright (c) 2026, jvx and contributors
# For license information, please see license.txt

"""AI 工具定义与统一调度（分离后端检索工具与前端页面动作指令）。"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.desk.desk_views import DeskViews

from qola_erp.ai.metadata import (
	get_doctype_form_schema,
	search_link_values,
	search_navigation,
	validate_fill_payload,
)

# 符合 OpenAI / IFM Function Calling 规范的工具列表
TOOLS: list[dict] = [
	{
		"type": "function",
		"function": {
			"name": "search_menus",
			"description": "搜索当前 ERPNext 系统中用户有权限访问的菜单、单据(DocType)、报表(Report)、页面(Page)、工作区(Workspace)及其位置路径与功能说明。当用户询问某功能在哪里、有什么用、有哪些模块或需要定位某个菜单时必须先调用此工具。",
			"parameters": {
				"type": "object",
				"properties": {
					"query": {
						"type": "string",
						"description": "搜索关键词（支持中文或英文，如'采购订单'、'客户'、'库存报表'；留空则返回系统主要模块概览）",
					},
					"limit": {
						"type": "integer",
						"description": "最多返回条数，默认 10",
					},
				},
				"required": ["query"],
			},
		},
	},
	{
		"type": "function",
		"function": {
			"name": "get_form_fields",
			"description": "获取指定单据(DocType)的可编辑字段清单、必填字段、下拉选项(Select)、关联单据(Link)以及子表结构。在解释单据字段含义或调用 fill_form 自动填表前，必须先调用此工具确认准确的字段名(fieldname)。",
			"parameters": {
				"type": "object",
				"properties": {
					"doctype": {
						"type": "string",
						"description": "英文 DocType 名称，例如 'Sales Order'、'Purchase Order'、'Customer'、'Item'",
					}
				},
				"required": ["doctype"],
			},
		},
	},
	{
		"type": "function",
		"function": {
			"name": "search_records",
			"description": "在指定 DocType 中按关键词搜索真实存在的记录值(name/value)。在向 Link 类型字段（如客户 customer、供应商 supplier、物料 item_code、仓库 warehouse、公司 company）填值前，应先调用此工具核实系统中真实存在的记录名。",
			"parameters": {
				"type": "object",
				"properties": {
					"doctype": {
						"type": "string",
						"description": "关联目标 DocType 英文名，如 'Customer'、'Supplier'、'Item'、'Warehouse'、'Company'",
					},
					"query": {
						"type": "string",
						"description": "搜索关键词，留空可查看前几条可选记录",
					},
					"limit": {
						"type": "integer",
						"description": "最多返回记录数，默认 8",
					},
				},
				"required": ["doctype"],
			},
		},
	},
	{
		"type": "function",
		"function": {
			"name": "navigate_to",
			"description": "让用户浏览器跳转到对应的 ERPNext 菜单、列表页、新建单据页、单据详情页、报表、页面或工作区。当用户明确要求打开/进入某个菜单、新建某个单据，或确认打开你刚推荐的页面时必须调用此工具；不调用此工具浏览器不会发生跳转。",
			"parameters": {
				"type": "object",
				"properties": {
					"target_type": {
						"type": "string",
						"enum": ["DocType", "Report", "Page", "Workspace", "Dashboard"],
						"description": "目标类型",
					},
					"target_name": {
						"type": "string",
						"description": "目标英文标识名（来自 search_menus 返回的 name，例如 'Sales Order'、'Stock Balance'）",
					},
					"view": {
						"type": "string",
						"enum": ["list", "new", "form", "report", "page", "workspace", "dashboard"],
						"description": "打开视图：DocType 默认 list，新建单据传 new，打开指定单据或配置页传 form",
					},
					"docname": {
						"type": "string",
						"description": "当 view 为 form 时要打开的具体单据编号（单据配置页可不传）",
					},
				},
				"required": ["target_type", "target_name"],
			},
		},
	},
	{
		"type": "function",
		"function": {
			"name": "fill_form",
			"description": "在前端表单页面上自动填写主表字段和/或子表行（仅在页面填写，绝不自动保存或提交）。可用于编辑当前打开的表单，也可通过 open_new=true 自动打开新建单据后填写。",
			"parameters": {
				"type": "object",
				"properties": {
					"doctype": {
						"type": "string",
						"description": "目标单据英文 DocType 名称；若编辑当前已打开表单，请传当前表单的 doctype",
					},
					"open_new": {
						"type": "boolean",
						"description": "如果当前页面不是目标表单，是否先自动打开该 DocType 的新建表单再填写，默认 false",
					},
					"fields": {
						"type": "object",
						"description": "主表字段键值对，key 必须是 get_form_fields 返回的精确 fieldname",
					},
					"child_tables": {
						"type": "array",
						"description": "需要填写的子表列表（如订单明细 items）",
						"items": {
							"type": "object",
							"properties": {
								"fieldname": {
									"type": "string",
									"description": "子表在主表中的 fieldname，例如 'items'",
								},
								"mode": {
									"type": "string",
									"enum": ["append", "replace"],
									"description": "append 追加行，replace 清空原有行后重写，默认 append",
								},
								"rows": {
									"type": "array",
									"items": {"type": "object"},
									"description": "要填入的子表行数组，每行为 {子表fieldname: 值}",
								},
							},
							"required": ["fieldname", "rows"],
						},
					},
				},
				"required": ["doctype"],
			},
		},
	},
]

TOOL_STATUS_TEXT = {
	"search_menus": "正在检索系统菜单与功能说明…",
	"get_form_fields": "正在读取单据字段结构…",
	"search_records": "正在匹配系统真实档案记录…",
	"navigate_to": "正在准备打开目标页面…",
	"fill_form": "正在校验字段并准备自动填写…",
}


def get_tool_status_label(tool_name: str, args: dict) -> str:
	"""生成用户友好的实时进度文案。"""
	if tool_name == "search_menus" and args.get("query"):
		return f"正在查找「{args['query']}」相关菜单…"
	if tool_name == "get_form_fields" and args.get("doctype"):
		return f"正在读取「{_(args['doctype'])}」字段结构…"
	if tool_name == "search_records" and args.get("doctype"):
		return f"正在查询「{_(args['doctype'])}」档案…"
	if tool_name == "navigate_to" and args.get("target_name"):
		return f"正在打开「{_(args['target_name'])}」…"
	if tool_name == "fill_form" and args.get("doctype"):
		return f"正在为「{_(args['doctype'])}」生成表单填写指令…"
	return TOOL_STATUS_TEXT.get(tool_name, "正在处理请求…")


def _handle_navigate_to(args: dict, pending_actions: list[dict]) -> dict:
	"""校验跳转权限与目标合法性，并加入前端待执行动作队列。"""
	target_type = (args.get("target_type") or "").strip()
	target_name = (args.get("target_name") or "").strip()
	view = (args.get("view") or "").strip().lower()
	docname = (args.get("docname") or "").strip()

	if not target_type or not target_name:
		return {"ok": False, "error": "缺少跳转目标类型或名称"}

	if target_type == "DocType":
		if not frappe.db.exists("DocType", target_name):
			return {"ok": False, "error": f"系统中不存在单据类型：{target_name}"}

		meta = frappe.get_meta(target_name)
		if meta.istable:
			return {"ok": False, "error": f"{target_name} 是子表，不能直接打开"}

		if meta.issingle:
			if not frappe.has_permission(target_name, "read"):
				return {"ok": False, "error": f"你没有访问 {_(target_name)} 的权限"}
			view = "form"
			docname = target_name
		elif view == "new":
			if not frappe.has_permission(target_name, "create"):
				return {"ok": False, "error": f"你没有新建 {_(target_name)} 的权限"}
		elif view == "form" and docname:
			if not frappe.has_permission(target_name, "read", doc=docname):
				return {"ok": False, "error": f"你没有查看 {_(target_name)} {docname} 的权限"}
		else:
			if not frappe.has_permission(target_name, "read"):
				return {"ok": False, "error": f"你没有查看 {_(target_name)} 的权限"}
			view = "list"

		action = {
			"type": "navigate",
			"target_type": "DocType",
			"target_name": target_name,
			"view": view,
			"docname": docname,
			"label": _(target_name),
		}
		pending_actions.append(action)
		return {"ok": True, "scheduled": action}

	if target_type == "Report":
		allowed = DeskViews.get_allowed_reports(cache=True) or {}
		if target_name not in allowed:
			return {"ok": False, "error": f"未找到报表或无权限访问：{target_name}"}
		action = {
			"type": "navigate",
			"target_type": "Report",
			"target_name": target_name,
			"view": "report",
			"label": _(target_name),
		}
		pending_actions.append(action)
		return {"ok": True, "scheduled": action}

	if target_type == "Page":
		allowed = DeskViews.get_allowed_pages(cache=True) or {}
		if target_name not in allowed:
			return {"ok": False, "error": f"未找到页面或无权限访问：{target_name}"}
		action = {
			"type": "navigate",
			"target_type": "Page",
			"target_name": target_name,
			"view": "page",
			"label": _(target_name),
		}
		pending_actions.append(action)
		return {"ok": True, "scheduled": action}

	if target_type == "Workspace":
		if not frappe.db.exists("Workspace", target_name):
			return {"ok": False, "error": f"未找到工作区：{target_name}"}
		action = {
			"type": "navigate",
			"target_type": "Workspace",
			"target_name": target_name,
			"view": "workspace",
			"label": _(target_name),
		}
		pending_actions.append(action)
		return {"ok": True, "scheduled": action}

	if target_type == "Dashboard":
		allowed = {d.get("name") for d in (DeskViews.get_allowed_dashboards(cache=True) or [])}
		if target_name not in allowed:
			return {"ok": False, "error": f"未找到仪表盘或无权限访问：{target_name}"}
		action = {
			"type": "navigate",
			"target_type": "Dashboard",
			"target_name": target_name,
			"view": "dashboard",
			"label": _(target_name),
		}
		pending_actions.append(action)
		return {"ok": True, "scheduled": action}

	return {"ok": False, "error": f"不支持的跳转类型：{target_type}"}


def _handle_fill_form(args: dict, page_context: dict, pending_actions: list[dict]) -> dict:
	"""校验填表权限与字段合法性，并组装前端自动填写指令。"""
	doctype = (args.get("doctype") or page_context.get("doctype") or "").strip()
	if not doctype:
		return {"ok": False, "error": "未指定要填写的单据类型(doctype)，且当前页面不是表单页"}

	open_new = bool(args.get("open_new"))
	current_doctype = (page_context.get("doctype") or "").strip()

	# 如果同一次对话里前面刚安排了打开同一 DocType 的新建跳转，合并为一次动作避免重复新建
	if pending_actions:
		last = pending_actions[-1]
		if (
			last.get("type") == "navigate"
			and last.get("target_type") == "DocType"
			and last.get("target_name") == doctype
			and last.get("view") == "new"
		):
			pending_actions.pop()
			open_new = True

	meta = frappe.get_meta(doctype) if frappe.db.exists("DocType", doctype) else None
	open_single = bool(meta and meta.issingle and current_doctype != doctype)

	if not open_new and not open_single and current_doctype != doctype:
		if meta and not meta.issingle:
			open_new = True

	if open_new and not frappe.has_permission(doctype, "create"):
		return {"ok": False, "error": f"你没有新建 {_(doctype)} 的权限"}

	try:
		clean_fields, clean_tables, skipped = validate_fill_payload(
			doctype=doctype,
			fields=args.get("fields"),
			child_tables=args.get("child_tables"),
		)
	except ValueError as exc:
		return {"ok": False, "error": str(exc)}

	if not clean_fields and not clean_tables:
		return {
			"ok": False,
			"error": "没有有效的可填写字段，请先调用 get_form_fields 核对准确字段名",
			"skipped_fields": skipped,
		}

	# 附带中文标签映射，便于前端直接渲染清晰的填写明细
	field_labels = {}
	for fname in clean_fields:
		df = meta.get_field(fname) if meta else None
		field_labels[fname] = _(df.label or fname) if df else fname

	action = {
		"type": "fill_form",
		"doctype": doctype,
		"label": _(doctype),
		"open_new": open_new,
		"open_single": open_single,
		"fields": clean_fields,
		"field_labels": field_labels,
		"child_tables": clean_tables,
	}
	pending_actions.append(action)

	return {
		"ok": True,
		"doctype": doctype,
		"filled_fields": list(clean_fields.keys()),
		"filled_tables": [t["fieldname"] for t in clean_tables],
		"skipped_fields": skipped,
		"note": "已生成前端自动填写指令（不会自动保存，需由用户核对后手动保存）",
	}


def execute_tool(
	tool_name: str,
	args: dict,
	page_context: dict,
	pending_actions: list[dict],
) -> dict:
	"""统一执行后端工具，返回 JSON 可序列化结果。"""
	if tool_name == "search_menus":
		return search_navigation(query=args.get("query", ""), limit=args.get("limit", 10))
	if tool_name == "get_form_fields":
		return get_doctype_form_schema(doctype=args.get("doctype", ""))
	if tool_name == "search_records":
		return search_link_values(
			doctype=args.get("doctype", ""),
			query=args.get("query", ""),
			limit=args.get("limit", 8),
		)
	if tool_name == "navigate_to":
		return _handle_navigate_to(args, pending_actions)
	if tool_name == "fill_form":
		return _handle_fill_form(args, page_context, pending_actions)
	return {"error": f"未知工具：{tool_name}"}
