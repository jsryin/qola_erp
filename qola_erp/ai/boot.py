# Copyright (c) 2026, jvx and contributors
# For license information, please see license.txt

import frappe

from qola_erp.qola_erp.doctype.qola_ai_settings.qola_ai_settings import get_client_boot_config


def extend_bootinfo(bootinfo):
	"""在 Desk 启动时注入轻量 AI 配置，避免前端额外发初始化请求。"""
	if frappe.session.user == "Guest":
		return
	try:
		bootinfo.qola_ai = get_client_boot_config()
	except Exception:
		# 避免配置异常阻断 ERPNext 正常登录与桌面加载
		frappe.log_error("Qola AI boot 注入失败")
		bootinfo.qola_ai = {"enabled": False, "configured": False, "is_admin": False}
