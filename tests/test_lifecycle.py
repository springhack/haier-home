"""Offline regression tests using the real Home Assistant task scheduler."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import MappingProxyType
import unittest
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.config_entries import ConfigEntry, current_entry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.helpers import frame

from custom_components.haier_home import HaierLocalCoordinator, async_setup_entry
from custom_components.haier_home.api import DeviceState, HaierClient, HaierConfig
from custom_components.haier_home.api.errors import TransportError
from custom_components.haier_home.devices import FRIDGE


class CoordinatorTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.hass = HomeAssistant(tmp.name)
        frame.async_setup(self.hass)
        self.entry = ConfigEntry(
            domain="haier_home",
            title="Test",
            data={"fridge_id": "device", "phone": "", "password": ""},
            version=1,
            minor_version=1,
            options={},
            source="user",
            unique_id="test",
            subentries_data=(),
            discovery_keys=MappingProxyType({}),
        )
        self.client = HaierClient(
            HaierConfig(device_id="device"), cache_path=Path(tmp.name) / "test.json"
        )
        self.client.async_start = AsyncMock()
        self.client.async_stop = AsyncMock()
        token = current_entry.set(self.entry)
        try:
            self.coordinator = HaierLocalCoordinator(self.hass, self.client, FRIDGE)
        finally:
            current_entry.reset(token)
        self.discovery = self.enterContext(
            patch(
                "custom_components.haier_home.api.discovery.discover_device_ip",
                return_value=None,
            )
        )
        self.addAsyncCleanup(self.coordinator.async_stop)

    async def test_offline_device_does_not_block_startup(self):
        started = asyncio.Event()
        self.client.async_start.side_effect = started.set
        await self.coordinator.async_start(self.entry)
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(self.hass.async_block_till_done(), 1)
        await asyncio.wait_for(self.hass.async_start(), 1)
        tasks = (self.coordinator._start_task, self.coordinator._watch_task)
        self.assertTrue(all(not task.done() for task in tasks))
        await self.coordinator.async_stop()
        self.assertTrue(all(task.cancelled() for task in tasks))
        self.assertFalse(self.client._listeners)
        self.coordinator._receive_in_hass(DeviceState("device", True))
        self.assertIsNone(self.coordinator.data)

    async def test_retry_does_not_block_startup(self):
        stopped = asyncio.Event()
        self.client.async_start.side_effect = TransportError("offline")
        self.client.async_stop.side_effect = stopped.set
        with self.assertLogs(
            "custom_components.haier_home.coordinator", level="WARNING"
        ):
            await self.coordinator.async_start(self.entry)
            await asyncio.wait_for(stopped.wait(), 2)
        await asyncio.wait_for(self.hass.async_block_till_done(), 1)
        self.assertFalse(self.coordinator._start_task.done())

    async def test_push_completes_connection(self):
        self.client.async_start.side_effect = lambda: self.client._handle_state(
            {"kind": "change_status", "changes": [{"name": "test", "value": 42}]}
        )
        await self.coordinator.async_start(self.entry)
        await asyncio.wait_for(self.coordinator._start_task, 2)
        self.assertEqual(self.coordinator.data.values["test"], 42)
        self.assertFalse(self.coordinator._watch_task.done())

    async def test_ip_interval_and_cache_io(self):
        self.discovery.side_effect = [OSError(), None, "192.0.2.1"]
        self.coordinator._on_ip_changed = Mock()
        main = threading.get_ident()
        threads = []
        original = self.client.apply_ip

        def update(ip):
            threads.append(threading.get_ident())
            original(ip)

        self.client.apply_ip = update
        with patch("asyncio.sleep", new_callable=AsyncMock) as sleep:
            await self.coordinator._async_watch_ip()
        self.assertEqual(
            [call.args[0] for call in sleep.await_args_list], [20, 120, 120]
        )
        self.coordinator._on_ip_changed.assert_called_once_with(FRIDGE, "192.0.2.1")
        self.assertNotEqual(threads[0], main)
        self.assertEqual(self.client.current_ip(), "192.0.2.1")

    async def test_ha_stop_releases_clients(self):
        self.hass.config_entries = Mock()
        self.hass.config_entries.async_forward_entry_setups = AsyncMock()
        with patch(
            "custom_components.haier_home.HaierClient", return_value=self.client
        ):
            await async_setup_entry(self.hass, self.entry)
            await asyncio.wait_for(self.hass.async_block_till_done(), 1)
            self.hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
            await asyncio.wait_for(self.hass.async_block_till_done(), 1)
        self.client.async_stop.assert_awaited_once()
        self.assertFalse(self.client._listeners)

    async def test_failed_forward_leaves_no_tasks(self):
        self.hass.config_entries = Mock()
        self.hass.config_entries.async_forward_entry_setups = AsyncMock(
            side_effect=RuntimeError
        )
        with self.assertRaises(RuntimeError):
            await async_setup_entry(self.hass, self.entry)
        self.assertNotIn(self.entry.entry_id, self.hass.data["haier_home"])
        self.discovery.assert_not_called()


class ClientTest(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_during_credentials_cannot_restart_transport(self):
        client = HaierClient(HaierConfig(device_id="test"))
        ready, release = threading.Event(), threading.Event()

        def credentials():
            ready.set()
            release.wait(3)
            return {}

        client.cloud.credentials = credentials
        client.transport = Mock(running=False)
        task = asyncio.create_task(client.async_start())
        try:
            self.assertTrue(await asyncio.to_thread(ready.wait, 2))
            await asyncio.wait_for(client.async_stop(), 1)
        finally:
            release.set()
            await task
        client.transport.start.assert_not_called()

    async def test_concurrent_devices_share_one_refresh(self):
        from custom_components.haier_home.api import AccountCloud

        configs = [HaierConfig(device_id=str(i)) for i in range(3)]
        account = AccountCloud(configs[0])
        with TemporaryDirectory() as tmp:
            clients = [
                HaierClient(
                    config, account=account, cache_path=Path(tmp) / config.device_id
                )
                for config in configs
            ]

            def refresh():
                for client in clients:
                    client.cache.update(local_key="test")

            with patch.object(
                account, "_refresh_locked", side_effect=refresh
            ) as update:
                results = await asyncio.gather(
                    *(asyncio.to_thread(client.cloud.credentials) for client in clients)
                )
            self.assertTrue(all(item["local_key"] == "test" for item in results))
            update.assert_called_once()


class SessionTest(unittest.TestCase):
    def test_push_session_does_not_retain_frame_history(self):
        from custom_components.haier_home.api import _legacy_v22 as protocol

        sock = Mock()
        sock.recv.return_value = b""
        reply = {"session": 1, "type_byte": 1, "payload": b"", "flag": 0}
        frame = b"\0" * 4 + b"\0\x0a" + b"\0" * 10
        push = Mock()
        for callback in (push, None):
            with (
                patch.object(protocol.socket, "create_connection", return_value=sock),
                patch.object(
                    protocol,
                    "uss_recv_one",
                    side_effect=[
                        (
                            dict(
                                reply,
                                info_type=protocol.USS_INFO_HELLO_RESP,
                                payload=(1 << 32).to_bytes(8),
                            ),
                            b"",
                        ),
                        (
                            dict(reply, info_type=protocol.USS_INFO_HELLO_DONE_RESP),
                            frame * 100,
                        ),
                    ],
                ),
                patch.object(
                    protocol,
                    "uss_decode_message",
                    return_value=dict(
                        reply, flag=1, payload=b"data", info_code=1, sn=1
                    ),
                ),
                patch.object(protocol, "biz_decrypt", return_value=(1, b"test data")),
                patch.object(protocol, "parse_coap_message", return_value=None),
                patch.object(protocol, "epp_summary", return_value={"type": 1}),
                patch.object(
                    protocol, "parse_fridge_payload", return_value={"kind": "sample"}
                ),
                patch.object(
                    protocol, "compact_fridge_line", return_value="sample"
                ) as compact,
                patch("builtins.print"),
            ):
                result = protocol.probe_local_56800(
                    "192.0.2.1",
                    "test",
                    "test",
                    None,
                    on_state=callback,
                    snapshot_log=None,
                )
            self.assertEqual(result["stage"], "local_done", result)
            self.assertEqual(result["push_frames"], 100)
            self.assertEqual(result["decrypted_frames"], 100)
            self.assertEqual(len(result["parsed_kinds"]), 0 if callback else 100)
            self.assertEqual(len(result["epp"]), 0 if callback else 100)
            self.assertEqual(compact.call_count, 0 if callback else 100)
        self.assertEqual(push.call_count, 100)
