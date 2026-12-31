"""iOS Bark push notifier (POST {server_url}/push) with group and level support."""

from __future__ import annotations

from typing import Any

from .base import NotificationEvent, NotifierCapability, NotifierPlugin, require_config_str


class BarkNotifier(NotifierPlugin):
    capability = NotifierCapability(
        channel_type="bark",
        display_name="苹果推送",
        contract_version="1.0",
        supports_signing=False,
        supports_severity_level=True,
        secret_fields=("device_key",),
        config_schema={
            "type": "object",
            "properties": {
                "server_url": {
                    "type": "string",
                    "title": "服务地址",
                    "default": "https://api.day.app",
                },
                "device_key": {"type": "string", "title": "设备密钥", "secret": True},
                "group": {"type": "string", "title": "分组名称"},
                "level": {
                    "type": "string",
                    "title": "提醒级别",
                    "enum": ["active", "timeSensitive", "passive", "critical"],
                    "enum_labels": {
                        "active": "普通",
                        "timeSensitive": "时效",
                        "passive": "静默",
                        "critical": "紧急",
                    },
                },
            },
            "required": ["device_key"],
        },
    )

    def send(self, event: NotificationEvent, config: dict[str, Any], *, http: Any) -> None:
        server_url = str(config.get("server_url") or "https://api.day.app").rstrip("/")
        device_key = require_config_str(config, "device_key")
        payload: dict[str, Any] = {
            "device_key": device_key,
            "title": event.title,
            "body": event.message,
        }
        group = config.get("group")
        if group:
            payload["group"] = str(group)
        level = config.get("level")
        if level:
            payload["level"] = str(level)
        elif event.severity in ("error", "critical"):
            payload["level"] = "timeSensitive"
        http.post_json(f"{server_url}/push", payload)
