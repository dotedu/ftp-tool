"""Single composition root instantiating and registering every dialer, transport, and notifier plugin."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .dialers.base import DialerRegistry
from .dialers.direct import DirectDialer
from .dialers.http_connect import HttpConnectDialer
from .dialers.router import route_rule_types
from .dialers.socks5 import Socks5Dialer, Socks5hDialer
from .notifiers.bark import BarkNotifier
from .notifiers.base import NotifierRegistry
from .notifiers.dingtalk import DingtalkNotifier
from .notifiers.feishu import FeishuNotifier
from .notifiers.generic_webhook import GenericWebhookNotifier
from .notifiers.pushplus import PushplusNotifier
from .notifiers.wecom import WecomNotifier
from .transports.base import TransportRegistry
from .transports.ftp import FtpTransportFactory
from .transports.ftps import FtpsTransportFactory
from .transports.sftp import SftpTransportFactory


@dataclass(frozen=True)
class AppRegistries:
    dialers: DialerRegistry
    transports: TransportRegistry
    notifiers: NotifierRegistry
    route_rule_types: Callable[[], list[dict[str, str]]]


def build_registries() -> AppRegistries:
    dialers = DialerRegistry()
    for dialer in (
        DirectDialer(),
        Socks5hDialer(),
        Socks5Dialer(),
        HttpConnectDialer(),
    ):
        dialers.register(dialer)

    transports = TransportRegistry()
    for factory in (
        SftpTransportFactory(),
        FtpTransportFactory(),
        FtpsTransportFactory(),
    ):
        transports.register(factory)

    notifiers = NotifierRegistry()
    for plugin in (
        WecomNotifier(),
        FeishuNotifier(),
        DingtalkNotifier(),
        BarkNotifier(),
        PushplusNotifier(),
        GenericWebhookNotifier(),
    ):
        notifiers.register(plugin)

    return AppRegistries(
        dialers=dialers,
        transports=transports,
        notifiers=notifiers,
        route_rule_types=route_rule_types,
    )
