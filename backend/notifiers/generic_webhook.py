"""Generic JSON webhook notifier with custom headers, bearer token, and HMAC-SHA256 signature header."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

from .base import NotificationEvent, NotifierCapability, NotifierPlugin, require_config_str


def compute_webhook_signature(secret: str, raw_body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


class GenericWebhookNotifier(NotifierPlugin):
    capability = NotifierCapability(
        channel_type="generic_webhook",
        display_name="通用推送",
        contract_version="1.0",
        supports_signing=True,
        supports_severity_level=True,
        secret_fields=("bearer_token", "hmac_secret"),
        config_schema={
            "type": "object",
            "properties": {
                "url": {"type": "string", "title": "目标地址"},
                "headers": {"type": "object", "title": "请求头", "multiline": True},
                "bearer_token": {"type": "string", "title": "访问令牌", "secret": True},
                "hmac_secret": {"type": "string", "title": "签名密钥", "secret": True},
            },
            "required": ["url"],
        },
    )

    def send(self, event: NotificationEvent, config: dict[str, Any], *, http: Any) -> None:
        url = require_config_str(config, "url")
        headers = {str(k): str(v) for k, v in (config.get("headers") or {}).items()}
        bearer = config.get("bearer_token")
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        raw = json.dumps(event.to_dict(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        hmac_secret = config.get("hmac_secret")
        if hmac_secret:
            headers["X-FileFlow-Signature"] = compute_webhook_signature(
                str(hmac_secret), raw
            )
        headers.setdefault("Content-Type", "application/json; charset=utf-8")
        http.post_raw(url, raw, headers=headers)
