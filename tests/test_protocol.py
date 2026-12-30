import struct
import unittest

from ps4mem_mcp.protocol import (
    MemoryMap,
    ProcessInfo,
    PROT_READ,
    PROT_WRITE,
    Ps4DebugClient,
    Ps4DebugError,
    Ps4DebugUnavailable,
)
from tests.fake_ps4debug import FakePs4Debug


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.maps = [
            MemoryMap(start=0x1000, end=0x3000, offset=0, prot=PROT_READ | PROT_WRITE, name="[heap]"),
            MemoryMap(start=0x4000, end=0x5000, offset=0, prot=PROT_READ, name="libc.prx"),
        ]
        self.proc = ProcessInfo(pid=42, name="eboot.bin")
        self.info = ProcessInfo(
            pid=42, name="eboot.bin", title_id="CUSA47783", path="/app0/eboot.bin", content_id="UP0001-CUSA47783_00-0000000000000000"
        )
        self.fake = FakePs4Debug(
            version="1.3",
            processes=[ProcessInfo(pid=7, name="SceShellUI"), self.proc],
            infos={42: self.info},
            maps=self.maps,
            regions=[(0x1000, bytes(range(256)) * 16)],
        ).start()
        self.addCleanup(self.fake.stop)

    def test_version_processes_info_maps_read(self):
        with Ps4DebugClient(self.fake.host, self.fake.port, timeout=2) as client:
            self.assertEqual(client.version(), "1.3")
            procs = client.processes()
            self.assertEqual([(p.pid, p.name) for p in procs], [(7, "SceShellUI"), (42, "eboot.bin")])
            info = client.process_info(42)
            self.assertEqual((info.name, info.title_id, info.path), ("eboot.bin", "CUSA47783", "/app0/eboot.bin"))
            maps = client.maps(42)
            self.assertEqual(len(maps), 2)
            self.assertEqual(maps[0].name, "[heap]")
            self.assertEqual((maps[0].start, maps[0].end, maps[0].prot), (0x1000, 0x3000, PROT_READ | PROT_WRITE))
            self.assertTrue(maps[0].readable and maps[0].writable and not maps[0].executable)
            self.assertFalse(maps[1].writable)
            self.assertEqual(client.read(42, 0x1000, 16), bytes(range(16)))

    def test_read_error_status_raises_ps4debug_error(self):
        self.fake.fail_read_addrs.add(0x1000)
        with Ps4DebugClient(self.fake.host, self.fake.port, timeout=2) as client:
            with self.assertRaises(Ps4DebugError):
                client.read(42, 0x1000, 4)

    def test_unreachable_raises_unavailable_with_hint(self):
        probe = FakePs4Debug().start()
        port = probe.port
        probe.stop()
        with self.assertRaises(Ps4DebugUnavailable) as ctx:
            Ps4DebugClient("127.0.0.1", port, timeout=0.5).connect()
        self.assertIn("744", str(ctx.exception))
        self.assertIn("9090", str(ctx.exception))

    def test_connection_closed_raises_unavailable(self):
        self.fake.close_after_reads = 0
        with Ps4DebugClient(self.fake.host, self.fake.port, timeout=2) as client:
            with self.assertRaises(Ps4DebugUnavailable):
                client.read(42, 0x1000, 4)

    def test_write_updates_memory_and_readback(self):
        with Ps4DebugClient(self.fake.host, self.fake.port, timeout=2) as client:
            client.write(42, 0x1000, struct.pack("<f", 100.0))
            self.assertEqual(struct.unpack("<f", client.read(42, 0x1000, 4))[0], 100.0)
            with self.assertRaises(Ps4DebugError):
                client.write(42, 0x999999, b"\x00\x00\x00\x00")

    def test_close_sends_invalid_command_to_release_server_slot(self):
        self.assertEqual(self.fake.invalid_cmd_count, 0)
        with Ps4DebugClient(self.fake.host, self.fake.port, timeout=2) as client:
            self.assertEqual(client.version(), "1.3")
        self.assertEqual(self.fake.invalid_cmd_count, 1)


if __name__ == "__main__":
    unittest.main()
