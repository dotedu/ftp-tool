"""Feishu (飞书) group robot notifier with optional HMAC-SHA256 timestamp signing."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from typing import Any

from .base import (
    NotificationEvent,
    NotifierCapability,
    NotifierPlugin,
    require_config_str,
)


def compute_feishu_signature(timestamp: str, secret: str) -> str:
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"), b"", hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


class FeishuNotifier(NotifierPlugin):
    capability = NotifierCapability(
        channel_type="feishu_webhook",
        display_name="飞书",
        contract_version="1.0",
        supports_signing=True,
        supports_severity_level=False,
        secret_fields=("webhook_url", "secret"),
        config_schema={
            "type": "object",
            "properties": {
                "webhook_url": {"type": "string", "title": "推送地址", "secret": True},
                "secret": {"type": "string", "title": "加签密钥", "secret": True},
            },
            "required": ["webhook_url"],
        },
    )

    def send(self, event: NotificationEvent, config: dict[str, Any], *, http: Any) -> None:
        url = require_config_str(config, "webhook_url")
        payload: dict[str, Any] = {
            "msg_type": "text",
            "content": {"text": f"{event.title}\n{event.message}"},
        }
        secret = config.get("secret")
        if secret:
            timestamp = str(int(time.time()))
            payload["timestamp"] = timestamp
            payload["sign"] = compute_feishu_signature(timestamp, str(secret))
        http.post_json(url, payload)
