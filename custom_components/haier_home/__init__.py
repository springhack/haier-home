"""海尔本地控制 Home Assistant 集成。"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant

from .api import AccountCloud, HaierClient, HaierConfig
from .const import (
    CONF_PASSWORD,
    CONF_PHONE,
    DOMAIN,
    PLATFORMS,
)
from .coordinator import HaierLocalCoordinator
from .devices import DEVICES, DeviceSpec

_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    hass.data.setdefault(DOMAIN, {})
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.data.setdefault(DOMAIN, {})
    coordinators: dict[str, HaierLocalCoordinator] = {}
    account: AccountCloud | None = None

    def on_ip_changed(changed_spec: DeviceSpec, ip: str) -> None:
        data = dict(entry.data)
        if data.get(changed_spec.conf_ip) == ip:
            # 设备回到登记地址时缓存仍发生了变化，但更新相同的配置不会触发监听器。
            hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
            return
        data[changed_spec.conf_ip] = ip
        _LOGGER.info("%s 配置中的局域网地址更新为 %s", changed_spec.name, ip)
        hass.config_entries.async_update_entry(entry, data=data)

    async def stop_clients(_: Event) -> None:
        for coordinator in coordinators.values():
            await coordinator.async_stop()

    for spec in DEVICES:
        if entry.data.get(spec.conf_id) in (None, ""):
            _LOGGER.info("%s 不在账号中，跳过", spec.name)
            continue
        api_config = HaierConfig(
            device_id=entry.data[spec.conf_id],
            device_ip=entry.data.get(spec.conf_ip) or "",
            profile=spec.profile,
            phone=entry.data[CONF_PHONE],
            password=entry.data[CONF_PASSWORD],
        )
        if account is None:
            account = AccountCloud(api_config)
        cache_path = hass.config.path(".storage", DOMAIN, f"{spec.key}.json")
        client = HaierClient(api_config, cache_path=cache_path, account=account)

        coordinator = HaierLocalCoordinator(hass, client, spec, on_ip_changed=on_ip_changed)
        coordinators[spec.key] = coordinator
    hass.data[DOMAIN][entry.entry_id] = {"coordinators": coordinators, "account": account}
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
        entry.async_on_unload(
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop_clients)
        )
        for coordinator in coordinators.values():
            await coordinator.async_start(entry)
    except BaseException:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        for coordinator in coordinators.values():
            await coordinator.async_stop()
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    runtime = hass.data[DOMAIN].pop(entry.entry_id)
    for coordinator in runtime["coordinators"].values():
        await coordinator.async_stop()
    return True


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
