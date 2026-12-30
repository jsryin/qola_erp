# Copyright (c) 2026, jvx and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document

CACHE_KEY = "qola_ai_settings_cache"


class QolaAISettings(Document):
	"""Qola 智能助手配置单据。"""

	def validate(self):
		"""校验基础参数范围，防止非法配置影响对话请求。"""
		if self.api_base_url:
			self.api_base_url = self.api_base_url.strip().rstrip("/")
		if self.api_key and not self.is_dummy_password(self.api_key):
			self.api_key = self.api_key.strip()
		if self.model_name:
			self.model_name = self.model_name.strip()
		if self.temperature is not None:
			self.temperature = max(0.0, min(2.0, float(self.temperature)))
		if self.max_tokens is not None and int(self.max_tokens) <= 0:
			self.max_tokens = 2048
		if self.request_timeout is not None and int(self.request_timeout) <= 0:
			self.request_timeout = 30

	def on_update(self):
		"""配置更新时清理缓存并在事务提交后通知前端同步轻量状态。"""
		clear_ai_settings_cache()

		conf = frappe.conf or {}
		fallback_key = (conf.get("qola_ifm_api_key") or "").strip()
		api_key = (self.get_password("api_key", raise_exception=False) or fallback_key).strip()
		payload = {
			"enabled": bool(self.enabled),
			"configured": bool(api_key),
		}
		try:
			frappe.publish_realtime(
				event="qola_ai_config_updated",
				message=payload,
				after_commit=True,
			)
		except Exception:
			pass


def clear_ai_settings_cache() -> None:
	"""立即及在事务结束后清理 AI 配置缓存，避免提交前并发读入脏数据。"""

	def _delete_cache():
		frappe.cache.delete_value(CACHE_KEY)

	_delete_cache()
	if hasattr(frappe.db, "after_commit"):
		frappe.db.after_commit.add(_delete_cache)
		frappe.db.after_rollback.add(_delete_cache)


def get_ai_settings() -> dict:
	"""获取 AI 配置（优先读取 Redis 缓存与站点配置，减少数据库访问）。"""
	cached = frappe.cache.get_value(CACHE_KEY)
	if cached:
		return cached

	conf = frappe.conf or {}
	settings = {
		"enabled": True,
		"api_base_url": (conf.get("qola_ifm_base_url") or "https://api.ifm.ai/v1").rstrip("/"),
		"api_key": (conf.get("qola_ifm_api_key") or "").strip(),
		"model_name": conf.get("qola_ifm_model") or "k2-horizon",
		"temperature": 0.2,
		"max_tokens": 2048,
		"request_timeout": 30,
		"system_prompt": "",
	}

	if frappe.db.exists("DocType", "Qola AI Settings"):
		doc = frappe.get_cached_doc("Qola AI Settings")
		api_key = (doc.get_password("api_key", raise_exception=False) or settings["api_key"]).strip()
		settings.update(
			{
				"enabled": bool(doc.enabled),
				"api_base_url": (doc.api_base_url or settings["api_base_url"]).strip().rstrip("/"),
				"api_key": api_key,
				"model_name": (doc.model_name or settings["model_name"]).strip(),
				"temperature": max(0.0, min(2.0, float(doc.temperature)))
				if doc.temperature is not None
				else 0.2,
				"max_tokens": max(256, int(doc.max_tokens or 2048)),
				"request_timeout": max(5, min(120, int(doc.request_timeout or 30))),
				"system_prompt": (doc.system_prompt or "").strip(),
			}
		)

	frappe.cache.set_value(CACHE_KEY, settings, expires_in_sec=300)
	return settings


def get_client_boot_config() -> dict:
	"""返回可安全下发给前端的轻量配置（绝不包含 API Key）。"""
	settings = get_ai_settings()
	roles = frappe.get_roles()
	return {
		"enabled": bool(settings.get("enabled")),
		"configured": bool(settings.get("api_key")),
		"is_admin": "System Manager" in roles,
	}
