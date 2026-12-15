"""云端刷新策略；业务层只通过此服务获取凭据和设备地址。"""

from __future__ import annotations

import threading
from typing import Any

from .cache import CacheStore
from .config import HaierConfig
from .errors import AuthenticationError


class AccountCloud:
    """一个账号共用一次 MQTT：发现业务机、批量取 LocalKey、立刻断开。"""

    def __init__(self, config: HaierConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._members: dict[str, tuple[HaierConfig, CacheStore]] = {}

    def register(self, config: HaierConfig, cache: CacheStore) -> None:
        self._members[config.device_id] = (config, cache)

    def credentials(self, device_id: str) -> dict[str, Any]:
        _config, cache = self._members[device_id]
        data = cache.read()
        if data.get("local_key"):
            return data
        with self._lock:
            # 其他设备可能已在等待期间完成整批密钥刷新。
            data = cache.read()
            if not data.get("local_key"):
                self._refresh_locked()
                data = cache.read()
        if not data.get("local_key"):
            raise AuthenticationError("本次刷新未返回此设备的 LocalKey")
        return data

    def refresh(self) -> None:
        with self._lock:
            self._refresh_locked()

    def _refresh_locked(self) -> None:
        from . import _legacy_v22 as legacy

        if not self._members:
            raise AuthenticationError("没有需要刷新 LocalKey 的设备")
        session = legacy.requests.Session()
        first_config, first_cache = next(iter(self._members.values()))
        try:
            client_id, token, devices = _authenticate(
                legacy, session, first_config, first_cache.read()
            )
        except Exception as exc:
            raise AuthenticationError(f"海尔账号鉴权失败: {exc}") from exc
        result = legacy.fetch_local_keys(
            first_config.gateway_host,
            list(self._members),
            token,
            client_id,
            timeout=15.0,
            connect_ip=first_config.gateway_ip,
            insecure_legacy_tls=first_config.gateway_insecure_tls,
        )
        if result.get("stage") != "done" or not result.get("keys"):
            raise AuthenticationError(f"无法刷新 LocalKey: {result.get('stage')}")
        broker = result.get("broker") or {}
        by_id = {
            str(item.get("deviceId")): item
            for item in devices
            if item.get("deviceId")
        }
        keys = result["keys"]
        for device_id, (config, cache) in self._members.items():
            item = keys.get(device_id)
            if not item:
                continue
            selected = by_id.get(device_id) or {}
            cache.update(
                client_id=client_id,
                token=token,
                local_key=item["key"],
                local_key_version=item.get("version"),
                device_ip=config.device_ip or _device_ip(selected),
                mqtt_broker_ip=broker.get("ip"),
                mqtt_broker_port=broker.get("port"),
            )


def _authenticate(legacy: Any, session: Any, config: HaierConfig,
                  cached: dict[str, Any]) -> tuple[str, str, list[dict[str, Any]]]:
    client_id = cached.get("client_id")
    token = cached.get("token")
    if client_id and token:
        try:
            devices = legacy.device_list(
                session, str(token), str(client_id), validate_auth=True
            )
            return str(client_id), str(token), devices
        except PermissionError:
            pass
    if not config.phone or not config.password:
        raise AuthenticationError("缓存登录令牌已失效，请重新配置海尔智家账号")
    client_id, token = legacy.login(session, config.phone, config.password)
    devices = legacy.device_list(session, token, client_id, validate_auth=True)
    return client_id, token, devices


def _device_ip(device: dict[str, Any]) -> str:
    for name in ("ip", "deviceIp", "lanIp", "localIp"):
        value = device.get(name)
        if value:
            return str(value)
    return ""


class CloudService:
    """优先使用缓存，仅在必要时登录并刷新。"""

    def __init__(
        self,
        config: HaierConfig,
        cache: CacheStore,
        account: AccountCloud | None = None,
    ) -> None:
        self.config = config
        self.cache = cache
        self.account = account
        if account is not None:
            account.register(config, cache)

    def credentials(self) -> dict[str, Any]:
        if self.account is not None:
            return self.account.credentials(self.config.device_id)
        data = self.cache.read()
        if data.get("local_key"):
            return data
        return self.refresh()

    def refresh(self) -> dict[str, Any]:
        if self.account is not None:
            self.account.refresh()
            return self.cache.read()
        account = AccountCloud(self.config)
        account.register(self.config, self.cache)
        account.refresh()
        return self.cache.read()
