"""Minimal read-only TCP client for the ps4debug wire protocol."""

from __future__ import annotations

import socket
import struct
from dataclasses import dataclass

PACKET_MAGIC = 0xFFAABBCC
CMD_VERSION = 0xBD000001
CMD_PROC_LIST = 0xBDAA0001
CMD_PROC_READ = 0xBDAA0002
CMD_PROC_WRITE = 0xBDAA0003
CMD_PROC_MAPS = 0xBDAA0004
CMD_PROC_INFO = 0xBDAA000A
CMD_SUCCESS = 0x80000000

PROT_READ = 1
PROT_WRITE = 2
PROT_EXEC = 4
MAX_READ_CHUNK = 0x10000
MAX_WRITE_CHUNK = 0x10000


class Ps4DebugError(RuntimeError):
    """ps4debug returned an error status or invalid data."""


class Ps4DebugUnavailable(Ps4DebugError):
    """ps4debug is unreachable or the connection was lost."""


@dataclass
class ProcessInfo:
    pid: int
    name: str
    title_id: str = ""
    path: str = ""
    content_id: str = ""


@dataclass
class MemoryMap:
    start: int
    end: int
    offset: int
    prot: int
    name: str

    @property
    def size(self) -> int:
        return self.end - self.start

    @property
    def readable(self) -> bool:
        return bool(self.prot & PROT_READ)

    @property
    def writable(self) -> bool:
        return bool(self.prot & PROT_WRITE)

    @property
    def executable(self) -> bool:
        return bool(self.prot & PROT_EXEC)


def _cstr(raw: bytes) -> str:
    return raw.split(b"\0", 1)[0].decode("utf-8", "replace")


class Ps4DebugClient:
    """One short-lived TCP connection to ps4debug; read-only commands only."""

    def __init__(self, host: str, port: int = 744, timeout: float = 10.0) -> None:
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self._sock: socket.socket | None = None

    def __enter__(self) -> "Ps4DebugClient":
        self.connect()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def connect(self) -> "Ps4DebugClient":
        if self._sock is not None:
            return self
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as error:
            raise Ps4DebugUnavailable(
                f"ps4debug nie odpowiada na {self.host}:{self.port} ({error}); "
                "wczytaj payload ps4debug (port 744) przez GoldHEN BinLoader i nie testuj portu 9090"
            ) from error
        sock.settimeout(self.timeout)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        self._sock = sock
        return self

    def _abort(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def close(self) -> None:
        """Release the server-side client slot before closing the socket.

        ps4debug v1.1.19 keeps a client slot until its command handler exits;
        an invalid command makes cmd_handler return 1, so the server frees the
        slot immediately instead of leaking it.
        """
        sock, self._sock = self._sock, None
        if sock is None:
            return
        try:
            sock.sendall(struct.pack("<III", PACKET_MAGIC, 0, 0))
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            try:
                sock.settimeout(0.2)
                while sock.recv(64):
                    pass
            except OSError:
                pass
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _send(self, cmd: int, fields: bytes = b"") -> None:
        if self._sock is None:
            raise Ps4DebugUnavailable("brak połączenia z ps4debug")
        packet = struct.pack("<III", PACKET_MAGIC, cmd, len(fields)) + fields
        try:
            self._sock.sendall(packet)
        except OSError as error:
            self._abort()
            raise Ps4DebugUnavailable(f"ps4debug: błąd wysyłania ({error})") from error

    def _recv_exact(self, length: int) -> bytes:
        if self._sock is None:
            raise Ps4DebugUnavailable("brak połączenia z ps4debug")
        data = bytearray()
        while len(data) < length:
            try:
                chunk = self._sock.recv(min(length - len(data), 1 << 16))
            except OSError as error:
                self._abort()
                raise Ps4DebugUnavailable(f"ps4debug: błąd odczytu ({error})") from error
            if not chunk:
                self._abort()
                raise Ps4DebugUnavailable("ps4debug zamknął połączenie")
            data += chunk
        return bytes(data)

    def _u32(self) -> int:
        return struct.unpack("<I", self._recv_exact(4))[0]

    def _status(self, what: str) -> None:
        status = self._u32()
        if status != CMD_SUCCESS:
            raise Ps4DebugError(f"ps4debug {what}: status {status:#010x}")

    def version(self) -> str:
        self._send(CMD_VERSION)
        length = self._u32()
        return self._recv_exact(length).decode("ascii", "replace")

    def processes(self) -> list[ProcessInfo]:
        self._send(CMD_PROC_LIST)
        self._status("lista procesów")
        count = self._u32()
        data = self._recv_exact(36 * count)
        result = []
        for index in range(count):
            offset = 36 * index
            name = _cstr(data[offset:offset + 32])
            pid = struct.unpack_from("<I", data, offset + 32)[0]
            result.append(ProcessInfo(pid=pid, name=name))
        return result

    def process_info(self, pid: int) -> ProcessInfo:
        self._send(CMD_PROC_INFO, struct.pack("<I", pid))
        self._status(f"info procesu {pid}")
        data = self._recv_exact(188)
        return ProcessInfo(
            pid=struct.unpack_from("<I", data, 0)[0],
            name=_cstr(data[4:44]),
            path=_cstr(data[44:108]),
            title_id=_cstr(data[108:124]),
            content_id=_cstr(data[124:188]),
        )

    def maps(self, pid: int) -> list[MemoryMap]:
        self._send(CMD_PROC_MAPS, struct.pack("<I", pid))
        self._status(f"mapy procesu {pid}")
        count = self._u32()
        data = self._recv_exact(58 * count)
        result = []
        for index in range(count):
            offset = 58 * index
            name = _cstr(data[offset:offset + 32])
            start, end, file_offset = struct.unpack_from("<QQQ", data, offset + 32)
            prot = struct.unpack_from("<H", data, offset + 56)[0]
            result.append(MemoryMap(start=start, end=end, offset=file_offset, prot=prot, name=name))
        return result

    def read(self, pid: int, address: int, length: int) -> bytes:
        if length < 0 or length > MAX_READ_CHUNK:
            raise ValueError(f"odczyt musi mieć 0..{MAX_READ_CHUNK} bajtów")
        if length == 0:
            return b""
        self._send(CMD_PROC_READ, struct.pack("<IQI", pid, address, length))
        self._status(f"odczyt {address:#x}")
        return self._recv_exact(length)

    def write(self, pid: int, address: int, data: bytes | bytearray) -> None:
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("dane zapisu muszą być bajtami")
        payload = bytes(data)
        if len(payload) < 1 or len(payload) > MAX_WRITE_CHUNK:
            raise ValueError(f"zapis musi mieć 1..{MAX_WRITE_CHUNK} bajtów")
        self._send(CMD_PROC_WRITE, struct.pack("<IQI", pid, address, len(payload)))
        self._status(f"zapis {address:#x} (gotowość)")
        if self._sock is None:
            raise Ps4DebugUnavailable("brak połączenia z ps4debug")
        try:
            self._sock.sendall(payload)
        except OSError as error:
            self._abort()
            raise Ps4DebugUnavailable(f"ps4debug: błąd wysyłania danych zapisu ({error})") from error
        self._status(f"zapis {address:#x} (weryfikacja)")
