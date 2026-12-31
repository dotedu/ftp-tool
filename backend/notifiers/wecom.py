"""WeCom (企业微信) group robot webhook notifier."""

from __future__ import annotations

from typing import Any

from .base import (
    NotificationEvent,
    NotifierCapability,
    NotifierPlugin,
    render_event_text,
    require_config_str,
)


class WecomNotifier(NotifierPlugin):
    capability = NotifierCapability(
        channel_type="wecom_webhook",
        display_name="企业微信",
        contract_version="1.0",
        supports_signing=False,
        supports_severity_level=False,
        secret_fields=("webhook_url",),
        config_schema={
            "type": "object",
            "properties": {
                "webhook_url": {"type": "string", "title": "推送地址", "secret": True},
            },
            "required": ["webhook_url"],
        },
    )

    def send(self, event: NotificationEvent, config: dict[str, Any], *, http: Any) -> None:
        url = require_config_str(config, "webhook_url")
        payload = {
            "msgtype": "markdown",
            "markdown": {"content": render_event_text(event)},
        }
        http.post_json(url, payload)
