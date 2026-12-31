"""PushPlus WeChat personal push notifier (markdown template)."""

from __future__ import annotations

from typing import Any

from .base import NotificationEvent, NotifierCapability, NotifierPlugin, require_config_str

PUSHPLUS_DEFAULT_ENDPOINT = "https://www.pushplus.plus/send"


class PushplusNotifier(NotifierPlugin):
    capability = NotifierCapability(
        channel_type="pushplus",
        display_name="微信推送",
        contract_version="1.0",
        supports_signing=False,
        supports_severity_level=False,
        secret_fields=("token",),
        config_schema={
            "type": "object",
            "properties": {
                "token": {"type": "string", "title": "推送令牌", "secret": True},
                "endpoint": {
                    "type": "string",
                    "title": "接口地址",
                    "default": PUSHPLUS_DEFAULT_ENDPOINT,
                },
            },
            "required": ["token"],
        },
    )

    def send(self, event: NotificationEvent, config: dict[str, Any], *, http: Any) -> None:
        token = require_config_str(config, "token")
        endpoint = str(config.get("endpoint") or PUSHPLUS_DEFAULT_ENDPOINT)
        payload = {
            "token": token,
            "title": event.title,
            "content": event.message,
            "template": "markdown",
        }
        http.post_json(endpoint, payload)
