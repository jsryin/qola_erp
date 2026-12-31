# Copyright (c) 2026, jvx and contributors
# For license information, please see license.txt

"""菜单元数据、表单字段结构与关联档案检索（充分利用 Frappe 缓存，降低数据库压力）。"""

from __future__ import annotations

import re

import frappe
from frappe import _
from frappe.desk.desk_views import DeskViews
from frappe.desk.search import search_link

DOCTYPE_SUMMARY_CACHE_KEY = "qola_ai_doctype_summary_v1"
NAV_INDEX_CACHE_PREFIX = "qola_ai_nav_index_v1"

# 跳过布局与纯展示字段，避免浪费模型上下文 Token
LAYOUT_FIELDTYPES = frozenset(
	{
		"Section Break",
		"Column Break",
		"Tab Break",
		"HTML",
		"HTML Editor",
		"Button",
		"Heading",
		"Fold",
		"Image",
		"Attach",
		"Attach Image",
		"Signature",
		"Geolocation",
		"Password",
		"Code",
		"JSON",
	}
)

# 禁止 AI 自动修改的高危系统/权限类单据（仍允许导航与查看说明）
PROTECTED_DOCTYPES = frozenset(
	{
		"User",
		"Role",
		"Role Profile",
		"Module Profile",
		"User Permission",
		"DocType",
		"Custom DocPerm",
		"Server Script",
		"Client Script",
		"System Settings",
		"Website Settings",
		"Qola AI Settings",
		"OAuth Client",
		"OAuth Provider Settings",
		"Connected App",
		"Scheduled Job Type",
	}
)

# 业务表单里常作为主键联动源的字段，前端应优先填写以触发 ERPNext 默认带出逻辑
PRIORITY_LINK_FIELDS = frozenset(
	{
		"company",
		"customer",
		"supplier",
		"party_type",
		"party",
		"employee",
		"project",
		"currency",
		"price_list",
		"selling_price_list",
		"buying_price_list",
		"set_warehouse",
		"warehouse",
	}
)


def _get_doctype_summary_map() -> dict[str, dict]:
	"""全站共享的 DocType 基础摘要缓存（单条 SQL 缓存 30 分钟）。"""
	cached = frappe.cache.get_value(DOCTYPE_SUMMARY_CACHE_KEY)
	if cached is not None:
		return cached

	rows = frappe.get_all(
		"DocType",
		filters={"istable": 0},
		fields=["name", "module", "description", "issingle", "is_submittable"],
	)
	summary = {
		row.name: {
			"module": row.module or "",
			"description": (row.description or "").strip(),
			"issingle": bool(row.issingle),
			"is_submittable": bool(row.is_submittable),
		}
		for row in rows
	}
	frappe.cache.set_value(DOCTYPE_SUMMARY_CACHE_KEY, summary, expires_in_sec=1800)
	return summary


def _get_user_permissions_sets() -> tuple[set[str], set[str]]:
	"""获取当前用户的可读/可新建 DocType 集合（复用 frappe.get_user() 缓存）。"""
	user = frappe.get_user()
	if not user.can_read:
		user.build_permissions()
	return set(user.can_read or []), set(user.can_create or [])


def _build_navigation_index() -> list[dict]:
	"""为当前用户构建权限过滤后的菜单与功能索引，并缓存 10 分钟。"""
	lang = frappe.local.lang or "en"
	cache_key = f"{NAV_INDEX_CACHE_PREFIX}:{lang}"
	cached = frappe.cache.get_value(cache_key, user=frappe.session.user)
	if cached is not None:
		return cached

	doctype_summary = _get_doctype_summary_map()
	can_read, can_create = _get_user_permissions_sets()
	entries: list[dict] = []
	seen: set[tuple[str, str]] = set()

	def add_entry(
		item_type: str,
		name: str,
		label: str,
		module: str = "",
		path: str = "",
		description: str = "",
		issingle: bool = False,
	):
		if not name:
			return
		key = (item_type, name)
		if key in seen:
			return
		seen.add(key)

		translated_label = _(label or name)
		translated_module = _(module) if module else ""
		desc = _(description) if description else ""

		entries.append(
			{
				"type": item_type,
				"name": name,
				"label": translated_label,
				"module": translated_module,
				"module_raw": module,
				"path": path or (f"{translated_module} > {translated_label}" if translated_module else translated_label),
				"description": desc,
				"issingle": issingle,
				"can_create": (name in can_create) if item_type == "DocType" else False,
			}
		)

	# 1. 优先读取 Frappe v16 侧边栏菜单（最贴合用户界面看到的真实菜单路径）
	try:
		from frappe.boot import get_module_sidebars

		sidebars = get_module_sidebars() or {}
	except Exception:
		sidebars = {}

	for shell_name, sidebar_data in sidebars.items():
		shell_title = _(sidebar_data.get("title") or shell_name)
		current_section = ""
		for item in sidebar_data.get("items") or []:
			item_kind = item.get("type")
			if item_kind == "Section Break":
				current_section = _(item.get("label") or "")
				continue
			if item_kind != "Link":
				continue

			link_type = item.get("link_type") or ""
			link_to = item.get("link_to") or ""
			if link_type not in {"DocType", "Report", "Page", "Workspace", "Dashboard"} or not link_to:
				continue

			raw_label = item.get("label") or link_to
			parts = [p for p in (shell_title, current_section, _(raw_label)) if p]
			menu_path = " > ".join(parts)

			dt_info = doctype_summary.get(link_to, {}) if link_type == "DocType" else {}
			add_entry(
				item_type=link_type,
				name=link_to,
				label=raw_label,
				module=shell_name,
				path=menu_path,
				description=dt_info.get("description", ""),
				issingle=dt_info.get("issingle", False),
			)

	# 2. 补充未出现在侧边栏但用户有权限访问的 DocType
	for dt_name in sorted(can_read):
		dt_info = doctype_summary.get(dt_name)
		if not dt_info:
			continue
		add_entry(
			item_type="DocType",
			name=dt_name,
			label=dt_name,
			module=dt_info["module"],
			description=dt_info["description"],
			issingle=dt_info["issingle"],
		)

	# 3. 补充允许访问的报表与自定义页面（走 DeskViews 缓存）
	try:
		for report_name in sorted((DeskViews.get_allowed_reports(cache=True) or {}).keys()):
			add_entry(item_type="Report", name=report_name, label=report_name)
		for page_name, page_info in (DeskViews.get_allowed_pages(cache=True) or {}).items():
			title = page_info.get("title") if isinstance(page_info, dict) else page_name
			add_entry(item_type="Page", name=page_name, label=title or page_name)
	except Exception:
		pass

	frappe.cache.set_value(cache_key, entries, user=frappe.session.user, expires_in_sec=600)
	return entries


def _score_entry(entry: dict, query_lower: str, tokens: list[str]) -> int:
	"""对单个菜单项进行轻量相关性打分（纯内存计算）。"""
	label_l = entry["label"].lower()
	name_l = entry["name"].lower()
	path_l = entry["path"].lower()
	desc_l = entry["description"].lower()
	mod_l = entry["module"].lower()

	score = 0
	if query_lower == label_l or query_lower == name_l:
		score += 120
	elif label_l.startswith(query_lower) or name_l.startswith(query_lower):
		score += 80
	elif query_lower in label_l or query_lower in name_l:
		score += 55
	elif query_lower in path_l:
		score += 35
	elif query_lower in desc_l:
		score += 20

	# 分词匹配（兼容中英文混搜，如 "销售 订单"、"采购 invoice"）
	matched_tokens = 0
	for tok in tokens:
		if not tok:
			continue
		if tok in label_l or tok in name_l:
			score += 22
			matched_tokens += 1
		elif tok in path_l or tok in mod_l:
			score += 12
			matched_tokens += 1
		elif tok in desc_l:
			score += 6
			matched_tokens += 1

	if len(tokens) > 1 and matched_tokens == len(tokens):
		score += 25

	# 轻微偏好业务单据与工作区
	if score > 0 and entry["type"] in {"DocType", "Workspace"}:
		score += 5
	return score


def search_navigation(query: str = "", limit: int = 12) -> dict:
	"""搜索当前用户可访问的菜单、单据、报表与功能说明。"""
	entries = _build_navigation_index()
	limit = max(1, min(int(limit or 12), 20))
	query_clean = (query or "").strip()

	if not query_clean:
		# 无关键词时返回模块概览，方便用户了解系统整体功能分布
		modules: dict[str, list[str]] = {}
		other_module = _("其他")
		for item in entries:
			mod = item["module"] or other_module
			bucket = modules.setdefault(mod, [])
			if len(bucket) < 5:
				bucket.append(f"{item['label']}({item['name']})")
		overview = [{"module": m, "samples": items} for m, items in list(modules.items())[:15]]
		return {"total_accessible": len(entries), "modules_overview": overview}

	query_lower = query_clean.lower()
	# 按空白/标点切分，同时对纯长中文短语保留整词与双字切分以提高召回率
	raw_tokens = [t for t in re.split(r"[\s,，、/|>]+", query_lower) if t]
	tokens = list(raw_tokens)
	if len(raw_tokens) == 1 and len(query_lower) >= 4 and re.fullmatch(r"[\u4e00-\u9fff]+", query_lower):
		tokens.extend(query_lower[i : i + 2] for i in range(0, len(query_lower) - 1, 2))

	scored = []
	for entry in entries:
		s = _score_entry(entry, query_lower, tokens)
		if s > 0:
			scored.append((s, entry))

	scored.sort(key=lambda pair: (-pair[0], len(pair[1]["label"]), pair[1]["name"]))
	results = []
	for _score, item in scored[:limit]:
		results.append(
			{
				"type": item["type"],
				"name": item["name"],
				"label": item["label"],
				"menu_path": item["path"],
				"description": item["description"] or _default_type_desc(item["type"], item["issingle"]),
				"issingle": item["issingle"],
				"can_create": item["can_create"],
			}
		)

	return {"query": query_clean, "count": len(results), "items": results}


def _default_type_desc(item_type: str, issingle: bool) -> str:
	if item_type == "DocType":
		return _("系统配置页面") if issingle else _("业务单据/主数据管理")
	if item_type == "Report":
		return _("统计分析报表")
	if item_type == "Workspace":
		return _("模块工作区主页")
	if item_type == "Page":
		return _("功能专页")
	if item_type == "Dashboard":
		return _("数据仪表盘")
	return ""


def _serialize_field(df) -> dict:
	"""精简序列化单个字段定义，降低 Token 体积。"""
	info = {
		"fieldname": df.fieldname,
		"label": _(df.label or df.fieldname),
		"fieldtype": df.fieldtype,
	}
	if df.reqd:
		info["required"] = True
	if df.fieldtype == "Link" and df.options:
		info["link_doctype"] = df.options
	elif df.fieldtype == "Select" and df.options:
		opts = [o.strip() for o in str(df.options).split("\n") if o.strip()]
		info["options"] = opts[:20]
	elif df.fieldtype == "Dynamic Link" and df.options:
		info["dynamic_link_field"] = df.options
	if df.default and len(str(df.default)) <= 60:
		info["default"] = str(df.default)
	if df.description:
		info["description"] = _(str(df.description).strip())[:120]
	return info


def get_doctype_form_schema(doctype: str) -> dict:
	"""读取指定 DocType 的可编辑字段、必填项和子表结构（全部走 Meta 缓存）。"""
	doctype = (doctype or "").strip()
	if not doctype or not frappe.db.exists("DocType", doctype):
		return {"error": f"未找到单据类型：{doctype}"}

	if not frappe.has_permission(doctype, "read"):
		return {"error": f"当前账号没有查看 {doctype} 的权限"}

	meta = frappe.get_meta(doctype)
	if meta.istable:
		return {"error": f"{doctype} 是子表结构，不能单独打开编辑"}

	can_write = frappe.has_permission(doctype, "write") or frappe.has_permission(doctype, "create")
	is_protected = doctype in PROTECTED_DOCTYPES

	required_fields = []
	normal_fields = []
	child_tables = []

	for df in meta.fields:
		if df.fieldtype == "Table" and df.options and not df.hidden:
			child_meta = frappe.get_meta(df.options)
			child_cols = []
			for cdf in child_meta.fields:
				if cdf.fieldtype in LAYOUT_FIELDTYPES or cdf.fieldtype == "Table":
					continue
				if cdf.hidden or (cdf.read_only and not cdf.reqd):
					continue
				if cdf.in_list_view or cdf.reqd or len(child_cols) < 12:
					child_cols.append(_serialize_field(cdf))
				if len(child_cols) >= 18:
					break
			child_tables.append(
				{
					"fieldname": df.fieldname,
					"label": _(df.label or df.fieldname),
					"child_doctype": df.options,
					"required": bool(df.reqd),
					"columns": child_cols,
				}
			)
			continue

		if df.fieldtype in LAYOUT_FIELDTYPES or not df.fieldname:
			continue
		if df.hidden or (df.read_only and not df.reqd):
			continue

		item = _serialize_field(df)
		if df.reqd or df.fieldname in PRIORITY_LINK_FIELDS:
			required_fields.append(item)
		else:
			normal_fields.append(item)

	# 优先保留所有必填/关键字段，普通字段按需截断以控制模型输入长度
	fields = required_fields + normal_fields[: max(0, 60 - len(required_fields))]

	return {
		"doctype": doctype,
		"label": _(doctype),
		"module": _(meta.module or ""),
		"description": _(meta.description or "") if meta.description else "",
		"issingle": bool(meta.issingle),
		"is_submittable": bool(meta.is_submittable),
		"can_edit_via_ai": bool(can_write and not is_protected),
		"protected_reason": "该单据属于系统安全/核心配置，不支持 AI 自动填写，请手动操作"
		if is_protected
		else "",
		"fields": fields,
		"child_tables": child_tables[:6],
	}


def search_link_values(doctype: str, query: str = "", limit: int = 8) -> dict:
	"""复用 Frappe 原生 search_link 检索关联记录（自动遵循当前用户权限）。"""
	doctype = (doctype or "").strip()
	if not doctype or not frappe.db.exists("DocType", doctype):
		return {"error": f"未找到单据类型：{doctype}"}

	if not (frappe.has_permission(doctype, "select") or frappe.has_permission(doctype, "read")):
		return {"error": f"当前账号没有查询 {doctype} 档案的权限"}

	limit = max(1, min(int(limit or 8), 15))
	try:
		rows = search_link(doctype=doctype, txt=(query or "").strip(), page_length=limit) or []
	except Exception as exc:
		return {"error": f"查询 {doctype} 失败：{exc!s}"}

	records = []
	for row in rows[:limit]:
		records.append(
			{
				"value": row.get("value"),
				"label": row.get("label") or row.get("value"),
				"description": row.get("description") or "",
			}
		)
	return {"doctype": doctype, "query": query, "count": len(records), "records": records}


def validate_fill_payload(
	doctype: str,
	fields: dict | None,
	child_tables: list[dict] | None,
) -> tuple[dict, list[dict], list[str]]:
	"""校验并清洗 AI 生成的填表载荷，防止非法字段名或只读/敏感单据写入。"""
	if doctype in PROTECTED_DOCTYPES:
		raise ValueError(f"{doctype} 属于受保护的系统配置单据，不允许自动填写")

	if not frappe.db.exists("DocType", doctype):
		raise ValueError(f"单据类型不存在：{doctype}")

	if not (frappe.has_permission(doctype, "write") or frappe.has_permission(doctype, "create")):
		raise ValueError(f"当前账号没有编辑或新建 {doctype} 的权限")

	meta = frappe.get_meta(doctype)
	clean_fields: dict = {}
	skipped: list[str] = []

	for fname, value in (fields or {}).items():
		df = meta.get_field(fname)
		if not df or df.fieldtype in LAYOUT_FIELDTYPES or df.fieldtype == "Table" or df.read_only or df.hidden:
			skipped.append(fname)
			continue
		clean_fields[fname] = value

	clean_tables: list[dict] = []
	for table_spec in child_tables or []:
		if not isinstance(table_spec, dict):
			continue
		t_field = table_spec.get("fieldname")
		t_df = meta.get_field(t_field) if t_field else None
		if not t_df or t_df.fieldtype != "Table" or not t_df.options or t_df.read_only or t_df.hidden:
			if t_field:
				skipped.append(t_field)
			continue

		child_meta = frappe.get_meta(t_df.options)
		clean_rows = []
		for row in table_spec.get("rows") or []:
			if not isinstance(row, dict):
				continue
			clean_row = {}
			for col, val in row.items():
				cdf = child_meta.get_field(col)
				if not cdf or cdf.fieldtype in LAYOUT_FIELDTYPES or cdf.read_only or cdf.hidden:
					continue
				clean_row[col] = val
			if clean_row:
				clean_rows.append(clean_row)

		if clean_rows:
			mode = table_spec.get("mode") if table_spec.get("mode") in {"append", "replace"} else "append"
			clean_tables.append(
				{
					"fieldname": t_field,
					"label": _(t_df.label or t_field),
					"mode": mode,
					"rows": clean_rows[:30],
				}
			)

	return clean_fields, clean_tables, skipped
