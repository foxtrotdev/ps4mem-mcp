"""Fake ps4debug TCP server for unit tests (no real console)."""

from __future__ import annotations

import socket
import socketserver
import struct
import threading
import time
from typing import Iterable

from ps4mem_mcp.protocol import (
    CMD_PROC_INFO,
    CMD_PROC_LIST,
    CMD_PROC_MAPS,
    CMD_PROC_READ,
    CMD_PROC_WRITE,
    CMD_SUCCESS,
    CMD_VERSION,
    PACKET_MAGIC,
    ProcessInfo,
)


def _pad(text: str, length: int) -> bytes:
    return text.encode("utf-8")[:length].ljust(length, b"\0")


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        state: FakePs4Debug = self.server.state  # type: ignore[attr-defined]
        with state._lock:
            state.connection_count += 1
        sock: socket.socket = self.request
        while True:
            header = self._recv_exact(sock, 12)
            if header is None:
                return
            magic, cmd, datalen = struct.unpack("<III", header)
            if magic != PACKET_MAGIC:
                return
            body = b""
            if datalen:
                body = self._recv_exact(sock, datalen)
                if body is None:
                    return
            if cmd == CMD_VERSION:
                payload = state.version.encode("ascii")
                sock.sendall(struct.pack("<I", len(payload)) + payload)
            elif cmd == CMD_PROC_LIST:
                out = bytearray(struct.pack("<I", CMD_SUCCESS))
                out += struct.pack("<I", len(state.processes))
                for proc in state.processes:
                    out += _pad(proc.name, 32) + struct.pack("<I", proc.pid)
                sock.sendall(out)
            elif cmd == CMD_PROC_INFO:
                pid = struct.unpack("<I", body)[0]
                info = state.infos.get(pid)
                if info is None:
                    sock.sendall(struct.pack("<I", 0xF0000001))
                else:
                    out = bytearray(struct.pack("<I", CMD_SUCCESS))
                    out += struct.pack("<I", info.pid)
                    out += _pad(info.name, 40)
                    out += _pad(info.path, 64)
                    out += _pad(info.title_id, 16)
                    out += _pad(info.content_id, 64)
                    sock.sendall(out)
            elif cmd == CMD_PROC_MAPS:
                pid = struct.unpack("<I", body)[0]
                maps = state.maps_by_pid.get(pid)
                if maps is None:
                    maps = state.maps
                out = bytearray(struct.pack("<I", CMD_SUCCESS))
                out += struct.pack("<I", len(maps))
                for entry in maps:
                    out += _pad(entry.name, 32)
                    out += struct.pack("<QQQH", entry.start, entry.end, entry.offset, entry.prot)
                sock.sendall(out)
            elif cmd == CMD_PROC_READ:
                pid, address, length = struct.unpack("<IQI", body)
                if not state.note_read():
                    sock.close()
                    return
                data = state.read_bytes(pid, address, length)
                if data is None:
                    sock.sendall(struct.pack("<I", 0xF0000001))
                else:
                    sock.sendall(struct.pack("<I", CMD_SUCCESS) + data)
            elif cmd == CMD_PROC_WRITE:
                pid, address, length = struct.unpack("<IQI", body)
                sock.sendall(struct.pack("<I", CMD_SUCCESS))
                data = self._recv_exact(sock, length)
                if data is None:
                    return
                if state.write_bytes(pid, address, data):
                    if state.write_delay_s:
                        time.sleep(state.write_delay_s)
                    if address in state.lose_write_ack_addrs:
                        sock.close()
                        return
                    sock.sendall(struct.pack("<I", CMD_SUCCESS))
                else:
                    sock.sendall(struct.pack("<I", 0xF0000001))
            else:
                # Real ps4debug: cmd_handler returns 1 for an invalid command,
                # handle_client exits and free_client() releases the slot.
                with state._lock:
                    state.invalid_cmd_count += 1
                return

    @staticmethod
    def _recv_exact(sock: socket.socket, length: int) -> bytes | None:
        data = bytearray()
        while len(data) < length:
            try:
                chunk = sock.recv(length - len(data))
            except OSError:
                return None
            if not chunk:
                return None
            data += chunk
        return bytes(data)


class _TCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class FakePs4Debug:
    def __init__(
        self,
        *,
        version: str = "1.3",
        processes: Iterable[ProcessInfo] | None = None,
        infos: dict[int, ProcessInfo] | None = None,
        maps: list | None = None,
        maps_by_pid: dict[int, list] | None = None,
        regions: Iterable[tuple[int, bytes | bytearray]] | None = None,
    ) -> None:
        self.version = version
        self.processes = list(processes or [])
        self.infos = dict(infos or {})
        self.maps = list(maps or [])
        self.maps_by_pid = dict(maps_by_pid or {})
        self.regions = [
            (start, data if isinstance(data, bytearray) else bytearray(data))
            for start, data in (regions or [])
        ]
        self.fail_read_addrs: set[int] = set()
        self.fail_read_addrs_after_write: set[int] = set()
        self.fail_write_addrs: set[int] = set()
        self.lose_write_ack_addrs: set[int] = set()
        self.write_override_addrs: dict[int, bytes] = {}
        self.after_write_mutations: dict[int, dict[int, bytes]] = {}
        self.write_delay_s = 0.0
        self._written_starts: set[int] = set()
        self.fail_all_reads = False
        self.close_after_reads: int | None = None
        self.invalid_cmd_count = 0
        self.connection_count = 0
        self._read_count = 0
        self._lock = threading.Lock()
        self._server = _TCPServer(("127.0.0.1", 0), _Handler)
        self._server.state = self  # type: ignore[attr-defined]
        self.host = "127.0.0.1"
        self.port = self._server.server_address[1]
        self._started = False
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )

    def start(self) -> "FakePs4Debug":
        if not self._started:
            self._started = True
            self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def __enter__(self) -> "FakePs4Debug":
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    def note_read(self) -> bool:
        with self._lock:
            self._read_count += 1
            return self.close_after_reads is None or self._read_count <= self.close_after_reads

    def read_bytes(self, pid: int, address: int, length: int) -> bytes | None:
        if self.fail_all_reads or address in self.fail_read_addrs:
            return None
        if address in self.fail_read_addrs_after_write and address in self._written_starts:
            return None
        for start, data in self.regions:
            if start <= address and address + length <= start + len(data):
                offset = address - start
                return bytes(data[offset:offset + length])
        return None

    def write_bytes(self, pid: int, address: int, payload: bytes) -> bool:
        del pid
        if address in self.fail_write_addrs:
            return False
        for start, data in self.regions:
            if start <= address and address + len(payload) <= start + len(data):
                offset = address - start
                data[offset:offset + len(payload)] = payload
                override = self.write_override_addrs.get(address)
                if override is not None and len(override) <= len(data) - offset:
                    data[offset:offset + len(override)] = override
                for target, mutation in self.after_write_mutations.get(address, {}).items():
                    for region_start, region_data in self.regions:
                        if region_start <= target and target + len(mutation) <= region_start + len(region_data):
                            target_offset = target - region_start
                            region_data[target_offset:target_offset + len(mutation)] = mutation
                            break
                self._written_starts.add(address)
                return True
        return False

    def write(self, address: int, payload: bytes) -> None:
        if not self.write_bytes(0, address, payload):
            raise ValueError(f"address {address:#x} outside regions")
