"""Home Assistant 与局域网长连接之间的状态协调器。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .api import DeviceState, HaierClient, HaierError
from .devices import DeviceSpec

_LOGGER = logging.getLogger(__name__)


class HaierLocalCoordinator(DataUpdateCoordinator[DeviceState | None]):
    """把单台设备的本地推送转换成 Home Assistant 状态。"""

    #: 后台 IP 跟踪：启动后首次检查延时与常规检查周期（秒）。
    IP_WATCH_INITIAL_DELAY = 20.0
    IP_WATCH_INTERVAL = 120.0

    def __init__(
        self,
        hass: HomeAssistant,
        client: HaierClient,
        spec: DeviceSpec,
        on_ip_changed: Callable[[DeviceSpec, str], None] | None = None,
    ) -> None:
        super().__init__(hass, _LOGGER, name=spec.name)
        self.client = client
        self.spec = spec
        self._on_ip_changed = on_ip_changed
        self._remove_api_listener = None
        self._start_task: asyncio.Task | None = None
        self._watch_task: asyncio.Task | None = None
        self._available = asyncio.Event()

    async def async_start(self, entry: ConfigEntry) -> None:
        loop = self.hass.loop

        def receive(state: DeviceState) -> None:
            loop.call_soon_threadsafe(self._receive_in_hass, state)

        self._remove_api_listener = self.client.add_listener(receive)
        # 设备离线时首次连接也会无限重试，两项任务都不能参与 HA 启动等待。
        self._start_task = entry.async_create_background_task(
            self.hass, self._async_connect(), f"haier_home.{self.spec.key}.connect"
        )
        self._watch_task = entry.async_create_background_task(
            self.hass, self._async_watch_ip(), f"haier_home.{self.spec.key}.watch_ip"
        )

    def _discover_and_cache_ip(self) -> str | None:
        """广播和地址缓存读写都在线程池执行。"""
        from .api.discovery import discover_device_ip

        found = discover_device_ip(self.client.config.device_id, 2.5)
        if not found:
            return None
        previous = self.client.current_ip()
        if found == previous:
            return None
        self.client.apply_ip(found)
        _LOGGER.info("%s 局域网地址变化：%s → %s", self.spec.name, previous, found)
        return found

    async def _async_refresh_ip(self) -> str | None:
        try:
            return await self.hass.async_add_executor_job(self._discover_and_cache_ip)
        except Exception:
            _LOGGER.debug("%s IP 发现或缓存更新失败", self.spec.name, exc_info=True)
            return None

    async def _async_watch_ip(self) -> None:
        """首次检查只等初始延时，此后按固定间隔重试。"""
        delay = self.IP_WATCH_INITIAL_DELAY
        while True:
            await asyncio.sleep(delay)
            delay = self.IP_WATCH_INTERVAL
            found = await self._async_refresh_ip()
            if not found:
                continue
            if self._on_ip_changed is not None:
                self._on_ip_changed(self.spec, found)
                return
            await self.client.async_stop()
            await self.client.async_start()

    async def _async_connect(self) -> None:
        delay = 30.0
        while True:
            try:
                await self._async_refresh_ip()
                self._available.clear()
                await self.client.async_start()
                # 复用状态推送，避免卸载后仍有线程等待 90 秒。
                await asyncio.wait_for(self._available.wait(), timeout=90.0)
                return
            except (HaierError, OSError) as exc:
                _LOGGER.warning(
                    "%s 连接失败，%.0f 秒后重试：%s",
                    self.spec.name, delay, str(exc) or "等待设备状态超时",
                )
                await self.client.async_stop()
                await asyncio.sleep(delay)
                delay = min(delay * 2, 300.0)

    def _receive_in_hass(self, state: DeviceState) -> None:
        if self._remove_api_listener is None:
            return
        if state.available:
            self._available.set()
        self.async_set_updated_data(state)

    def _merge_values(self, updates: dict[str, Any]) -> None:
        state = self.data
        if state is None or not updates:
            return
        values = dict(state.values)
        values.update(updates)
        self.async_set_updated_data(
            DeviceState(
                device_id=state.device_id,
                available=state.available,
                values=values,
                raw=state.raw,
            )
        )

    async def async_set_field(self, name: str, value: Any) -> None:
        await self.client.async_set(name, value)
        self._merge_values({name: value})

    async def async_set_operation(self, name: str, fields: dict[str, Any] | None = None) -> None:
        payload = dict(fields or {})
        await self.client.async_set_operation(name, payload)
        self._merge_values(payload)

    async def async_set_zero_cold(self, action: str, on: bool) -> None:
        values = dict(self.data.values) if self.data else {}
        if action == "single":
            try:
                minutes = int(values.get("singleResnTime") or 0)
            except (TypeError, ValueError):
                minutes = 0
            if minutes <= 0:
                minutes = 20
            await self.async_set_operation(
                "grSetSingleResn",
                {"zeroColdWaterStatus": 1 if on else 0, "singleResnTime": minutes},
            )
            try:
                await self.async_set_field("zeroColdWaterStatus", 1 if on else 0)
            except Exception as exc:
                _LOGGER.debug("单次零冷水状态字段写入失败：%s", exc)
            self._merge_values({"zeroColdWaterStatus": 1 if on else 0, "singleResnTime": minutes})
            return
        if action == "water":
            await self.async_set_field("zeroColdWaterMode", 6 if on else 4)
            self._merge_values({"cycFuncSelect": 1 if on else 0, "zeroColdWaterMode": 6 if on else 4})
            return
        if action == "timing":
            temp = values.get("zeroColdWaterTargetTemp")
            if temp in (None, ""):
                temp = values.get("targetTemp") or 0
            try:
                temp = int(temp)
            except (TypeError, ValueError):
                temp = 0
            await self.async_set_operation(
                "zcwTimingCycle",
                {
                    "zeroColdWaterStatus": 1 if on else 0,
                    "timingCMTargetTemperature": temp,
                    "timingCycleStartDate": 0,
                    "timingCycleStartTime": 0,
                    "timingCycleEndDate": 0,
                    "timingCycleEndTime": 0,
                },
            )
            self._merge_values({"zcwTimingCycleStatus": on, "zeroColdWaterStatus": 1 if on else 0})
            return
        raise ValueError(f"未知零冷水动作: {action}")

    async def async_set_zcw_hours(self, text: str) -> None:
        from .mappings import hour_fields_from_text, parse_hour_text

        fields = hour_fields_from_text(text)
        await self.async_set_operation("grSetCycResnAll", fields)
        selected = set(parse_hour_text(text))
        updates = {
            name: (1 if int(name.rsplit("Hour", 1)[-1]) in selected else 0)
            for name in fields
        }
        self._merge_values(updates)

    async def async_stop(self) -> None:
        if self._remove_api_listener:
            self._remove_api_listener()
            self._remove_api_listener = None
        for task in (self._start_task, self._watch_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._start_task = None
        self._watch_task = None
        await self.client.async_stop()
