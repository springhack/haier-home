"""UDISCOVERY_UWT 广播发现：按 deviceId 找设备当前的局域网 IP。

设备在 UDP 7083 上应答无密钥发现查询，应答固定偏移 0x15 处携带 12 位十六进制
deviceId（即 Wi-Fi 模块 MAC）。据此可以在设备换 IP 后无需任何手动操作重新找到它。
"""

from __future__ import annotations

import socket
import struct
import threading
import time

PORT = 7083
MAGIC = b"Haier"
CMD_SEARCH = 0x6915
CMD_DEVICE_INFO = 0x684D
CLIENT_VERSION = b"2.0.0"
CLIENT_TAG = b"UDISCOVERY_SDK"
_OFF_DEVICE_ID = 0x15
_OFF_UPLUS_ID = 0x25
_MIN_REPLY = 0x25

# 广播查询必须从固定源端口 7083 发出，设备会忽略临时端口的广播。
# 多台设备的发现可能并发，用模块级锁串行化，避免端口争用。
_LOCK = threading.Lock()


def build_query() -> bytes:
    payload = bytearray(56)
    payload[0x10 : 0x10 + len(CLIENT_VERSION)] = CLIENT_VERSION
    payload[0x18 : 0x18 + len(CLIENT_TAG)] = CLIENT_TAG
    return (
        MAGIC
        + struct.pack(">I", CMD_SEARCH)
        + b"\x00" * 8
        + struct.pack(">I", len(payload))
        + bytes(payload)
    )


def parse_device_id(data: bytes) -> str | None:
    """从应答 datagram 取出 deviceId；不是应答则返回 None。"""
    if len(data) < _MIN_REPLY or not data.startswith(MAGIC):
        return None
    if struct.unpack_from(">I", data, 5)[0] != CMD_DEVICE_INFO:
        return None
    raw = data[_OFF_DEVICE_ID:_OFF_UPLUS_ID]
    text = raw.split(b"\x00")[0].decode("ascii", "replace").strip().upper()
    return text or None


def discover_device_ip(device_id: str, timeout: float = 2.5) -> str | None:
    """广播搜索，返回匹配 deviceId 的设备应答源 IP；无人应答返回 None。"""
    wanted = str(device_id).strip().upper().replace(":", "")
    if not wanted:
        return None
    with _LOCK:
        return _discover_once(wanted, timeout)


def _discover_once(wanted: str, timeout: float) -> str | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        sock.bind(("", PORT))
    except OSError:
        # 端口被别的发现流程占用；本周期跳过即可。
        return None
    try:
        sock.sendto(build_query(), ("255.255.255.255", PORT))
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            sock.settimeout(remaining)
            try:
                data, addr = sock.recvfrom(4096)
            except (TimeoutError, socket.timeout):
                break
            found = parse_device_id(data)
            if found == wanted:
                return str(addr[0])
        return None
    finally:
        sock.close()