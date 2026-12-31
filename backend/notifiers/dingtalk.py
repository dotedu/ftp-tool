"""DingTalk (钉钉) group robot notifier with optional URL timestamp/sign HMAC-SHA256 signing."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .base import (
    NotificationEvent,
    NotifierCapability,
    NotifierPlugin,
    render_event_text,
    require_config_str,
)


def compute_dingtalk_signature(timestamp_ms: str, secret: str) -> str:
    string_to_sign = f"{timestamp_ms}\n{secret}"
    digest = hmac.new(
        secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii")


def append_query_params(url: str, params: dict[str, str]) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.update(params)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


class DingtalkNotifier(NotifierPlugin):
    capability = NotifierCapability(
        channel_type="dingtalk_webhook",
        display_name="钉钉",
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
        secret = config.get("secret")
        if secret:
            timestamp_ms = str(int(round(time.time() * 1000)))
            sign = compute_dingtalk_signature(timestamp_ms, str(secret))
            url = append_query_params(url, {"timestamp": timestamp_ms, "sign": sign})
        payload = {
            "msgtype": "markdown",
            "markdown": {"title": event.title, "text": render_event_text(event)},
        }
        http.post_json(url, payload)
