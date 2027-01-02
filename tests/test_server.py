import json
import os
import struct
import subprocess
import sys
import time
import unittest
from pathlib import Path

from ps4mem_mcp.protocol import MemoryMap, ProcessInfo, PROT_READ, PROT_WRITE
from tests.fake_ps4debug import FakePs4Debug

ROOT = Path(__file__).resolve().parents[1]


class McpClient:
    def __init__(self, port, *, extra_env=None):
        env = dict(os.environ)
        env["PS4MEM_HOST"] = "127.0.0.1"
        env["PS4MEM_PORT"] = str(port)
        env["PS4MEM_TIMEOUT"] = "2"
        if extra_env:
            env.update(extra_env)
        self.process = subprocess.Popen(
            [sys.executable, "-m", "ps4mem_mcp.server"],
            cwd=ROOT,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.next_id = 1

    def request(self, method, params=None):
        request_id = self.next_id
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            raise AssertionError(f"MCP server closed: {self.process.stderr.read()}")
        response = json.loads(line)
        if response.get("id") != request_id:
            raise AssertionError(f"unexpected response: {response}")
        return response

    def call(self, name, arguments=None):
        return self.request("tools/call", {"name": name, "arguments": arguments or {}})["result"]

    def close(self):
        if self.process.poll() is None:
            self.process.stdin.close()
            self.process.terminate()
            self.process.wait(timeout=5)
        self.process.stdout.close()
        self.process.stderr.close()


def payload(result):
    text = result["content"][0]["text"]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def make_fake(memory_size=0x2000, *, maps=None, regions=None):
    default_maps = [MemoryMap(start=0x1000, end=0x1000 + memory_size, offset=0, prot=PROT_READ | PROT_WRITE, name="[heap]")]
    return FakePs4Debug(
        processes=[ProcessInfo(7, "SceShellUI"), ProcessInfo(42, "eboot.bin")],
        infos={
            7: ProcessInfo(7, "SceShellUI"),
            42: ProcessInfo(42, "eboot.bin", title_id="CUSA47783", path="/app0/eboot.bin"),
        },
        maps=maps if maps is not None else default_maps,
        regions=regions if regions is not None else [(0x1000, bytearray(memory_size))],
    ).start()


class McpServerTests(unittest.TestCase):
    def test_initialize_and_tools_list_has_17_tools(self):
        with FakePs4Debug() as fake:
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            init = mcp.request("initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}})
            self.assertEqual(init["result"]["serverInfo"]["name"], "ps4mem")
            tools = mcp.request("tools/list")["result"]["tools"]
            names = {tool["name"] for tool in tools}
            self.assertEqual(names, {
                "status", "processes", "maps", "read_memory", "read_many", "write_memory",
                "write_many", "find_pattern", "undo_last", "diagnostics",
                "freeze_start", "freeze_stop", "freeze_list",
                "scan_start", "scan_filter", "scan_results", "scan_close",
            })
            self.assertEqual(len(tools), 17)

    def test_status_ok_and_unreachable_returns_ok_false(self):
        with make_fake() as fake:
            fake.processes.extend([ProcessInfo(80, "eboot.bin"), ProcessInfo(71, "eboot.bin")])
            fake.infos[80] = ProcessInfo(80, "eboot.bin", title_id="SSTH00001")
            fake.infos[71] = ProcessInfo(71, "eboot.bin", title_id="ITEM00002")
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            result = mcp.call("status")
            self.assertFalse(result.get("isError"))
            data = payload(result)
            self.assertTrue(data["ok"])
            self.assertEqual(data["version"], "1.3")
            self.assertEqual(data["processes_count"], 4)
            self.assertEqual(data["active_app"], {"pid": 42, "name": "eboot.bin", "title_id": "CUSA47783"})

        probe = FakePs4Debug().start()
        closed_port = probe.port
        probe.stop()
        mcp = McpClient(closed_port)
        self.addCleanup(mcp.close)
        result = mcp.call("status")
        self.assertFalse(result.get("isError"))
        data = payload(result)
        self.assertFalse(data["ok"])
        self.assertEqual(data["port"], closed_port)
        self.assertIn("error", data)
        self.assertIn("hint", data)
        other = mcp.call("processes")
        self.assertTrue(other.get("isError"))
        self.assertIn("ps4mem error", other["content"][0]["text"])

    def test_status_with_only_homebrew_has_no_active_app(self):
        with FakePs4Debug(
            processes=[ProcessInfo(7, "SceShellUI"), ProcessInfo(80, "eboot.bin"), ProcessInfo(71, "eboot.bin")],
            infos={
                7: ProcessInfo(7, "SceShellUI", title_id="NPXS20001"),
                80: ProcessInfo(80, "eboot.bin", title_id="SSTH00001"),
                71: ProcessInfo(71, "eboot.bin", title_id="ITEM00002"),
            },
            maps=[],
            regions=[],
        ) as fake:
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            data = payload(mcp.call("status"))
            self.assertTrue(data["ok"])
            self.assertIsNone(data["active_app"])

    def test_processes_maps_read_memory_hex_and_typed(self):
        memory = bytearray(0x2000)
        struct.pack_into("<f", memory, 0x100, 120.0)
        maps = [
            MemoryMap(start=0x1000, end=0x3000, offset=0, prot=PROT_READ | PROT_WRITE, name="[heap]"),
            MemoryMap(start=0x4000, end=0x5000, offset=0, prot=PROT_READ, name="libc.prx"),
        ]
        with FakePs4Debug(
            processes=[ProcessInfo(7, "SceShellUI"), ProcessInfo(42, "eboot.bin")],
            infos={
                7: ProcessInfo(7, "SceShellUI"),
                42: ProcessInfo(42, "eboot.bin", title_id="CUSA47783", path="/app0/eboot.bin"),
            },
            maps=maps,
            regions=[(0x1000, memory), (0x4000, bytearray(0x1000))],
        ) as fake:
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            procs = payload(mcp.call("processes"))
            self.assertEqual([item["name"] for item in procs["items"]], ["SceShellUI", "eboot.bin"])
            self.assertEqual(procs["items"][1]["title_id"], "CUSA47783")
            filtered = payload(mcp.call("processes", {"filter": "cusa"}))
            self.assertEqual(len(filtered["items"]), 1)
            maps_data = payload(mcp.call("maps"))
            self.assertEqual(maps_data["process"]["pid"], 42)
            self.assertEqual(maps_data["total"], 1)
            self.assertEqual(maps_data["items"][0]["start"], "0x1000")
            self.assertEqual(maps_data["items"][0]["end"], "0x3000")
            self.assertEqual(maps_data["items"][0]["size"], 0x2000)
            self.assertTrue(maps_data["items"][0]["prot"]["write"])
            read_float = payload(mcp.call("read_memory", {"address": "0x1100", "length": 4, "type": "float"}))
            self.assertEqual(read_float["value"], 120.0)
            self.assertEqual(read_float["hex"], "0000f042")
            self.assertFalse(read_float["truncated"])
            read_hex = payload(mcp.call("read_memory", {"process": 42, "address": 0x1100, "length": 300}))
            self.assertEqual(len(read_hex["hex"]), 512)
            self.assertTrue(read_hex["truncated"])

    def test_write_memory_float_and_hex_verified(self):
        with make_fake() as fake:
            fake.write(0x1100, struct.pack("<f", 120.0))
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            result = payload(mcp.call("write_memory", {"address": "0x1100", "type": "float", "value": 100}))
            self.assertEqual(result["before"], 120.0)
            self.assertEqual(result["after"], 100.0)
            self.assertTrue(result["verified"])
            self.assertEqual(result["written_hex"], "0000c842")
            check = payload(mcp.call("read_memory", {"address": "0x1100", "length": 4, "type": "float"}))
            self.assertEqual(check["value"], 100.0)
            raw = payload(mcp.call("write_memory", {"process": 42, "address": "0x1200", "type": "hex", "value": "de ad be ef"}))
            self.assertEqual(raw["after"], "deadbeef")
            self.assertTrue(raw["verified"])
            guarded = payload(mcp.call("write_memory", {
                "address": "0x1100", "type": "float", "value": 42, "expected_before": 100,
            }))
            self.assertEqual(guarded["after"], 42.0)
            self.assertTrue(guarded["verified"])
            mismatch = mcp.call("write_memory", {
                "address": "0x1100", "type": "float", "value": 7, "expected_before": 999,
            })
            self.assertTrue(mismatch.get("isError"))
            self.assertIn("expected_before", mismatch["content"][0]["text"])
            unchanged = payload(mcp.call("read_memory", {"address": "0x1100", "length": 4, "type": "float"}))
            self.assertEqual(unchanged["value"], 42.0)
            # float32 0.95000004768 vs expected_before 0.95 (within float tolerance) should pass
            fake.write(0x1200, struct.pack("<f", 0.95000005))
            tolerant = payload(mcp.call("write_memory", {
                "address": "0x1200", "type": "float", "value": 2, "expected_before": 0.95,
            }))
            self.assertEqual(tolerant["after"], 2.0)
            self.assertTrue(tolerant["verified"])
            for arguments in (
                {"address": "0x1100", "type": "hex", "value": "abc"},
                {"address": "0x1100", "type": "hex", "value": "zz"},
                {"address": "0x1100", "type": "float", "value": "nan"},
                {"address": "0x1100", "type": "float"},
            ):
                with self.subTest(arguments=arguments):
                    bad = mcp.call("write_memory", arguments)
                    self.assertTrue(bad.get("isError"), bad)
                    self.assertIn("MCP error -32602", bad["content"][0]["text"])

    def test_read_many_multiple_items_single_connection(self):
        with make_fake() as fake:
            fake.write(0x1100, struct.pack("<f", 120.0))
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            result = payload(mcp.call("read_many", {"items": [
                {"address": "0x1100", "length": 4, "type": "float"},
                {"address": "0x1100", "length": 8},
            ]}))
            self.assertEqual(result["total_bytes"], 12)
            self.assertEqual(result["items"][0]["value"], 120.0)
            self.assertEqual(result["items"][1]["length"], 8)
            self.assertEqual(fake.connection_count, 1)
            too_many = mcp.call("read_many", {"items": [
                {"address": "0x1100"} for _ in range(65)
            ]})
            self.assertTrue(too_many.get("isError"))
            self.assertIn("MCP error -32602", too_many["content"][0]["text"])

    def test_write_undo_last_restores_previous_value(self):
        with make_fake() as fake:
            fake.write(0x1100, struct.pack("<f", 120.0))
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            payload(mcp.call("write_memory", {"address": "0x1100", "type": "float", "value": 100}))
            undone = payload(mcp.call("undo_last", {}))
            self.assertTrue(undone["ok"])
            self.assertEqual(undone["restored"], 120.0)
            self.assertEqual(undone["remaining"], 0)
            check = payload(mcp.call("read_memory", {"address": "0x1100", "length": 4, "type": "float"}))
            self.assertEqual(check["value"], 120.0)
            again = mcp.call("undo_last", {})
            self.assertTrue(again.get("isError"))
            self.assertIn("no writes to undo", again["content"][0]["text"])

    def test_diagnostics_reports_counters_limits_and_errors(self):
        with make_fake() as fake:
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            payload(mcp.call("status"))
            bad = mcp.call("read_memory", {"address": "bad", "length": 4})
            self.assertTrue(bad.get("isError"))
            diag = payload(mcp.call("diagnostics", {}))
            self.assertEqual(diag["limits"]["freeze_max_active"], 4)
            self.assertEqual(diag["limits"]["write_max_bytes"], 4096)
            self.assertEqual(diag["limits"]["write_many_max_items"], 64)
            self.assertEqual(diag["limits"]["write_many_max_total_bytes"], 65536)
            self.assertEqual(diag["limits"]["pattern_max_bytes"], 256)
            self.assertEqual(diag["limits"]["rate_limit_calls"], 120)
            self.assertGreaterEqual(diag["metrics"]["tool_calls"], 3)
            self.assertGreaterEqual(diag["metrics"]["tool_errors"], 1)
            self.assertEqual(diag["freezes"]["active"], 0)
            self.assertTrue(any(err["tool"] == "read_memory" for err in diag["recent_errors"]))

    def test_rate_limit_blocks_tool_storm(self):
        with make_fake() as fake:
            mcp = McpClient(fake.port, extra_env={"PS4MEM_RATE_LIMIT": "4", "PS4MEM_RATE_WINDOW": "60"})
            self.addCleanup(mcp.close)
            for _ in range(4):
                self.assertFalse(mcp.call("status").get("isError"))
            limited = mcp.call("status")
            self.assertTrue(limited.get("isError"))
            self.assertIn("rate limit", limited["content"][0]["text"])
            diag = payload(mcp.call("diagnostics", {}))
            self.assertGreaterEqual(diag["metrics"]["rate_limited"], 1)

    def test_freeze_expected_before_mismatch_does_not_start(self):
        with make_fake() as fake:
            fake.write(0x1100, struct.pack("<f", 120.0))
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            bad = mcp.call("freeze_start", {
                "address": "0x1100", "type": "float", "value": 5000, "expected_before": 999,
            })
            self.assertTrue(bad.get("isError"))
            self.assertIn("expected_before", bad["content"][0]["text"])
            self.assertEqual(payload(mcp.call("freeze_list", {}))["items"], [])
            check = payload(mcp.call("read_memory", {"address": "0x1100", "length": 4, "type": "float"}))
            self.assertEqual(check["value"], 120.0)

    def test_freeze_ttl_auto_stops(self):
        with make_fake() as fake:
            fake.write(0x1100, struct.pack("<f", 120.0))
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            started = payload(mcp.call("freeze_start", {
                "address": "0x1100", "type": "float", "value": 5000, "interval_ms": 50, "ttl_s": 1,
            }))
            freeze_id = started["freeze_id"]
            self.assertEqual(started["ttl_s"], 1)
            time.sleep(1.3)
            listing = payload(mcp.call("freeze_list", {}))
            item = [i for i in listing["items"] if i["freeze_id"] == freeze_id][0]
            self.assertFalse(item["running"])
            self.assertEqual(item["stop_reason"], "ttl")
            stopped = payload(mcp.call("freeze_stop", {"freeze_id": freeze_id}))
            self.assertTrue(stopped["stopped"])

    def test_main_tools_reuse_one_connection(self):
        with make_fake() as fake:
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            self.assertTrue(payload(mcp.call("status"))["ok"])
            self.assertEqual(len(payload(mcp.call("processes"))["items"]), 2)
            payload(mcp.call("read_memory", {"address": "0x1100", "length": 4, "type": "float"}))
            self.assertEqual(fake.connection_count, 1)

    def test_circuit_breaker_opens_after_three_failures(self):
        probe = FakePs4Debug().start()
        closed_port = probe.port
        probe.stop()
        mcp = McpClient(closed_port)
        self.addCleanup(mcp.close)
        for _ in range(3):
            data = payload(mcp.call("status"))
            self.assertFalse(data["ok"])
            self.assertNotIn("circuit breaker", data["error"])
        blocked = payload(mcp.call("status"))
        self.assertFalse(blocked["ok"])
        self.assertIn("circuit breaker", blocked["error"])
        other = mcp.call("processes")
        self.assertTrue(other.get("isError"))
        self.assertIn("circuit breaker", other["content"][0]["text"])

    def test_freeze_start_writes_periodically_and_stop(self):
        with make_fake() as fake:
            fake.write(0x1100, struct.pack("<f", 120.0))
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            started = payload(mcp.call("freeze_start", {
                "address": "0x1100", "type": "float", "value": 5000, "interval_ms": 50,
            }))
            self.assertTrue(started["active"])
            self.assertTrue(started["verified"])
            self.assertEqual(started["after"], 5000.0)
            freeze_id = started["freeze_id"]
            fake.write(0x1100, struct.pack("<f", 120.0))
            time.sleep(0.25)
            value = payload(mcp.call("read_memory", {"address": "0x1100", "length": 4, "type": "float"}))
            self.assertEqual(value["value"], 5000.0)
            # Persistent freeze connection: start + freeze + read + etc., not one per 50 ms tick.
            self.assertLessEqual(fake.connection_count, 5)
            stopped = payload(mcp.call("freeze_stop", {"freeze_id": freeze_id}))
            self.assertTrue(stopped["ok"])
            self.assertTrue(stopped["stopped"])
            self.assertGreaterEqual(stopped["writes"], 2)
            self.assertEqual(stopped["errors"], 0)
            fake.write(0x1100, struct.pack("<f", 120.0))
            time.sleep(0.15)
            value = payload(mcp.call("read_memory", {"address": "0x1100", "length": 4, "type": "float"}))
            self.assertEqual(value["value"], 120.0)

    def test_freeze_list_and_active_limit(self):
        with make_fake() as fake:
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            ids = []
            try:
                for i in range(4):
                    started = payload(mcp.call("freeze_start", {
                        "address": hex(0x1100 + 4 * i), "type": "float", "value": float(i + 1), "interval_ms": 200,
                    }))
                    self.assertTrue(started["verified"])
                    ids.append(started["freeze_id"])
                listing = payload(mcp.call("freeze_list"))
                self.assertEqual(listing["active"], 4)
                self.assertEqual(len(listing["items"]), 4)
                self.assertTrue(all(item["running"] for item in listing["items"]))
                fifth = mcp.call("freeze_start", {
                    "address": "0x1120", "type": "float", "value": 9.0, "interval_ms": 200,
                })
                self.assertTrue(fifth.get("isError"))
                self.assertIn("active freeze limit is 4", fifth["content"][0]["text"])
                time.sleep(0.25)
                listing = payload(mcp.call("freeze_list"))
                self.assertTrue(any(item["writes"] >= 2 for item in listing["items"]))
            finally:
                for freeze_id in ids:
                    mcp.call("freeze_stop", {"freeze_id": freeze_id})
            listing = payload(mcp.call("freeze_list"))
            self.assertEqual(listing["active"], 0)
            self.assertEqual(listing["items"], [])

    def test_u64_value_as_decimal_string(self):
        memory = bytearray(0x1000)
        big = (1 << 60) + 5
        struct.pack_into("<Q", memory, 0x20, big)
        with make_fake(memory_size=0x1000) as fake:
            fake.write(0x1020, struct.pack("<Q", big))
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            started = payload(mcp.call("scan_start", {"value_type": "u64", "compare": "exact", "value": str(big)}))
            self.assertEqual(started["candidates"], 1)
            self.assertEqual(started["sample"][0]["address"], "0x1020")
            self.assertEqual(started["sample"][0]["value"], str(big))
            results = payload(mcp.call("scan_results", {"scan_id": started["scan_id"]}))
            self.assertEqual(results["items"][0]["value"], str(big))
            self.assertIsInstance(results["items"][0]["value"], str)
            read = payload(mcp.call("read_memory", {"address": "0x1020", "length": 8, "type": "u64"}))
            self.assertEqual(read["value"], str(big))
            filtered = payload(mcp.call("scan_filter", {"scan_id": started["scan_id"], "compare": "exact", "value": str(big)}))
            self.assertEqual(filtered["after"], 1)
            bad = mcp.call("scan_filter", {"scan_id": started["scan_id"], "compare": "exact", "value": "not-a-number"})
            self.assertTrue(bad.get("isError"))
            self.assertIn("MCP error -32602", bad["content"][0]["text"])

    def test_scan_flow_start_filter_results_close(self):
        memory = bytearray(0x3000)
        struct.pack_into("<f", memory, 0x100, 120.0)
        struct.pack_into("<f", memory, 0x200, 120.0)
        struct.pack_into("<f", memory, 0x300, 99.0)
        maps = [
            MemoryMap(start=0x10000000, end=0x10003000, offset=0, prot=PROT_READ | PROT_WRITE, name="[heap]"),
            MemoryMap(start=0x20000000, end=0x20001000, offset=0, prot=PROT_READ, name="libc.prx"),
        ]
        with FakePs4Debug(
            processes=[ProcessInfo(42, "eboot.bin")],
            infos={42: ProcessInfo(42, "eboot.bin", title_id="CUSA47783")},
            maps=maps,
            regions=[(0x10000000, memory), (0x20000000, bytearray(0x1000))],
        ) as fake:
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            started = payload(mcp.call("scan_start", {"value_type": "float", "compare": "exact", "value": 120}))
            scan_id = started["scan_id"]
            self.assertEqual(started["candidates"], 2)
            self.assertEqual([item["address"] for item in started["sample"]], ["0x10000100", "0x10000200"])
            self.assertEqual(started["skipped_bytes"], 0)
            fake.write(0x10000100, struct.pack("<f", 100.0))
            filtered = payload(mcp.call("scan_filter", {"scan_id": scan_id, "compare": "decreased"}))
            self.assertEqual((filtered["before"], filtered["after"], filtered["unreadable"]), (2, 1, 0))
            self.assertEqual(filtered["sample"], [{"address": "0x10000100", "value": 100.0, "map": "[heap]"}])
            results = payload(mcp.call("scan_results", {"scan_id": scan_id, "limit": 10}))
            self.assertEqual(results["total"], 1)
            self.assertEqual(results["items"][0]["address"], "0x10000100")
            closed = payload(mcp.call("scan_close", {"scan_id": scan_id}))
            self.assertTrue(closed["ok"])
            stale = mcp.call("scan_results", {"scan_id": scan_id})
            self.assertTrue(stale.get("isError"))
            self.assertIn("MCP error -32602", stale["content"][0]["text"])
            self.assertTrue(payload(mcp.call("scan_close", {"scan_id": "whatever"}))["ok"])

    def test_invalid_args_oversize_limit_and_bad_scan_id_are_is_error(self):
        with make_fake() as fake:
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            cases = [
                ("read_memory", {"address": "0x1000", "length": 70000}),
                ("maps", {"limit": 501}),
                ("scan_results", {"scan_id": "x", "limit": 201}),
                ("scan_results", {"scan_id": "unknown"}),
                ("scan_start", {"value_type": "float", "compare": "exact", "value": 1.0, "foo": 1}),
                ("scan_start", {"value_type": "float", "compare": "exact"}),
                ("scan_start", {"value_type": "float", "compare": "between", "value": 1.0}),
                ("read_memory", {"address": "0x1000", "length": 2, "type": "u32"}),
                ("freeze_start", {"address": "0x1100", "type": "float", "value": 1, "interval_ms": 49}),
                ("freeze_start", {"address": "0x1100", "type": "float"}),
                ("freeze_stop", {"freeze_id": "nope"}),
            ]
            for name, arguments in cases:
                with self.subTest(name=name, arguments=arguments):
                    result = mcp.call(name, arguments)
                    self.assertTrue(result.get("isError"), result)
                    self.assertIn("MCP error -32602", result["content"][0]["text"])

    def test_scan_filter_after_process_change_invalidates_scan(self):
        memory = bytearray(0x1000)
        struct.pack_into("<f", memory, 0x100, 120.0)
        with make_fake(memory_size=0x1000) as fake:
            fake.write(0x1100, struct.pack("<f", 120.0))
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            started = payload(mcp.call("scan_start", {"value_type": "float", "compare": "exact", "value": 120}))
            scan_id = started["scan_id"]
            fake.infos[42] = ProcessInfo(42, "eboot.bin", title_id="CUSA99999")
            result = mcp.call("scan_filter", {"scan_id": scan_id, "compare": "decreased"})
            self.assertTrue(result.get("isError"))
            self.assertIn("changed identity", result["content"][0]["text"])
            stale = mcp.call("scan_results", {"scan_id": scan_id})
            self.assertTrue(stale.get("isError"))
            self.assertIn("MCP error -32602", stale["content"][0]["text"])

    def test_write_many_preflight_guards_and_grouped_undo(self):
        with make_fake() as fake:
            fake.write(0x1100, struct.pack("<f", 120.0))
            fake.write(0x1200, struct.pack("<f", 0.95000005))
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            mismatch = mcp.call("write_many", {"items": [
                {"address": "0x1100", "type": "float", "value": 100},
                {"address": "0x1200", "type": "float", "value": 2, "expected_before": 999},
            ]})
            self.assertTrue(mismatch.get("isError"))
            self.assertIn("expected_before mismatch: items[1]", mismatch["content"][0]["text"])
            untouched = struct.unpack("<f", fake.read_bytes(42, 0x1100, 4))[0]
            self.assertEqual(untouched, 120.0)
            overlap = mcp.call("write_many", {"items": [
                {"address": "0x1100", "type": "u32", "value": 1},
                {"address": "0x1102", "type": "u16", "value": 2},
            ]})
            self.assertTrue(overlap.get("isError"))
            self.assertIn("overlaps", overlap["content"][0]["text"])
            written = payload(mcp.call("write_many", {"items": [
                {"address": "0x1100", "type": "float", "value": 100, "expected_before": 120},
                # float tolerance path must match _expected_matches, not raw bytes
                {"address": "0x1200", "type": "float", "value": 2, "expected_before": 0.95},
            ]}))
            self.assertTrue(written["all_verified"])
            self.assertEqual(written["count"], 2)
            self.assertEqual(written["attempted"], 2)
            self.assertFalse(written["stopped"])
            self.assertEqual([item["status"] for item in written["items"]], ["verified", "verified"])
            self.assertEqual(written["items"][0]["before"], 120.0)
            self.assertEqual(written["items"][0]["after"], 100.0)
            self.assertEqual(written["items"][1]["after"], 2.0)
            self.assertEqual(struct.unpack("<f", fake.read_bytes(42, 0x1100, 4))[0], 100.0)
            undone = payload(mcp.call("undo_last", {}))
            self.assertTrue(undone["batch"])
            self.assertEqual([item["status"] for item in undone["items"]], ["restored", "restored"])
            self.assertEqual(undone["remaining"], 0)
            self.assertEqual(struct.unpack("<f", fake.read_bytes(42, 0x1100, 4))[0], 120.0)
            self.assertAlmostEqual(struct.unpack("<f", fake.read_bytes(42, 0x1200, 4))[0], 0.95, places=5)

    def test_write_many_limits_and_split_65_items(self):
        with make_fake() as fake:
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            too_many = mcp.call("write_many", {"items": [
                {"address": hex(0x1800 + i), "type": "u8", "value": 1} for i in range(65)
            ]})
            self.assertTrue(too_many.get("isError"))
            self.assertIn("at most 64", too_many["content"][0]["text"])
            first = payload(mcp.call("write_many", {"items": [
                {"address": hex(0x1800 + i), "type": "u8", "value": 1} for i in range(64)
            ]}))
            self.assertTrue(first["all_verified"])
            second = payload(mcp.call("write_many", {"items": [
                {"address": "0x1840", "type": "u8", "value": 1},
            ]}))
            self.assertTrue(second["all_verified"])
            undo_second = payload(mcp.call("undo_last", {}))
            self.assertTrue(undo_second["batch"])
            self.assertEqual(undo_second["remaining"], 1)
            undo_first = payload(mcp.call("undo_last", {}))
            self.assertTrue(undo_first["batch"])
            self.assertEqual(undo_first["remaining"], 0)
            self.assertEqual(fake.read_bytes(42, 0x1800, 65), bytes(65))

    def test_write_many_stops_on_ack_loss_and_grouped_undo_restores_both(self):
        with make_fake() as fake:
            for offset, value in ((0x1100, 1.0), (0x1104, 2.0), (0x1108, 3.0)):
                fake.write(offset, struct.pack("<f", value))
            fake.lose_write_ack_addrs.add(0x1104)
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            result = mcp.call("write_many", {"items": [
                {"address": "0x1100", "type": "float", "value": 10},
                {"address": "0x1104", "type": "float", "value": 20},
                {"address": "0x1108", "type": "float", "value": 30},
            ]})
            self.assertTrue(result.get("isError"))
            self.assertIn("ps4mem error", result["content"][0]["text"])
            # The second write was applied before its ACK was lost; the third was not attempted.
            self.assertEqual(struct.unpack("<f", fake.read_bytes(42, 0x1100, 4))[0], 10.0)
            self.assertEqual(struct.unpack("<f", fake.read_bytes(42, 0x1104, 4))[0], 20.0)
            self.assertEqual(struct.unpack("<f", fake.read_bytes(42, 0x1108, 4))[0], 3.0)
            fake.lose_write_ack_addrs.clear()
            undone = payload(mcp.call("undo_last", {}))
            self.assertTrue(undone["batch"])
            self.assertEqual(undone["remaining"], 0)
            self.assertEqual(struct.unpack("<f", fake.read_bytes(42, 0x1100, 4))[0], 1.0)
            self.assertEqual(struct.unpack("<f", fake.read_bytes(42, 0x1104, 4))[0], 2.0)
            self.assertEqual(struct.unpack("<f", fake.read_bytes(42, 0x1108, 4))[0], 3.0)

    def test_write_many_readback_error_and_resumable_undo(self):
        with make_fake() as fake:
            fake.write(0x1100, struct.pack("<I", 1))
            fake.write(0x1104, struct.pack("<I", 2))
            fake._written_starts.clear()
            fake.fail_read_addrs_after_write.add(0x1104)
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            result = payload(mcp.call("write_many", {"items": [
                {"address": "0x1100", "type": "u32", "value": 10},
                {"address": "0x1104", "type": "u32", "value": 20},
            ]}))
            self.assertFalse(result["all_verified"])
            self.assertTrue(result["stopped"])
            self.assertEqual([item["status"] for item in result["items"]], ["verified", "readback_error"])
            fake.fail_read_addrs_after_write.clear()
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1100, 4))[0], 10)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1104, 4))[0], 20)
            fake.fail_write_addrs.add(0x1104)
            before_diag = payload(mcp.call("diagnostics", {}))
            failed_undo = mcp.call("undo_last", {})
            self.assertTrue(failed_undo.get("isError"))
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1100, 4))[0], 1)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1104, 4))[0], 20)
            failed_diag = payload(mcp.call("diagnostics", {}))
            self.assertEqual(
                failed_diag["metrics"]["undo_restores"] - before_diag["metrics"]["undo_restores"], 1
            )
            fake.fail_write_addrs.clear()
            resumed = payload(mcp.call("undo_last", {}))
            self.assertTrue(resumed["batch"])
            self.assertEqual([item["status"] for item in resumed["items"]], ["already_restored", "restored"])
            self.assertEqual(resumed["remaining"], 0)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1100, 4))[0], 1)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1104, 4))[0], 2)
            resumed_diag = payload(mcp.call("diagnostics", {}))
            self.assertEqual(
                resumed_diag["metrics"]["undo_restores"] - before_diag["metrics"]["undo_restores"], 2
            )

    def test_write_many_mismatch_stops_and_foreign_value_blocks_undo(self):
        with make_fake() as fake:
            for offset, value in ((0x1100, 1), (0x1104, 2), (0x1108, 3)):
                fake.write(offset, struct.pack("<I", value))
            fake.write_override_addrs[0x1104] = struct.pack("<I", 0xDEAD)
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            result = payload(mcp.call("write_many", {"items": [
                {"address": "0x1100", "type": "u32", "value": 10},
                {"address": "0x1104", "type": "u32", "value": 20},
                {"address": "0x1108", "type": "u32", "value": 30},
            ]}))
            self.assertFalse(result["all_verified"])
            self.assertTrue(result["stopped"])
            self.assertEqual([item["status"] for item in result["items"]], ["verified", "mismatch", "skipped"])
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1100, 4))[0], 10)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1104, 4))[0], 0xDEAD)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1108, 4))[0], 3)
            blocked = mcp.call("undo_last", {})
            self.assertTrue(blocked.get("isError"))
            self.assertIn("differs from written and original", blocked["content"][0]["text"])
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1100, 4))[0], 10)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1104, 4))[0], 0xDEAD)

    def test_write_many_and_undo_reject_active_freeze_overlap(self):
        with make_fake() as fake:
            fake.write(0x1100, struct.pack("<I", 1))
            fake.write(0x1104, struct.pack("<I", 2))
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            freeze_id = payload(mcp.call("freeze_start", {
                "address": "0x1100", "type": "u32", "value": 1, "interval_ms": 50,
            }))["freeze_id"]
            try:
                blocked = mcp.call("write_many", {"items": [
                    {"address": "0x1102", "type": "float", "value": 7.0},
                ]})
                self.assertTrue(blocked.get("isError"))
                self.assertIn("overlaps an active freeze", blocked["content"][0]["text"])
            finally:
                mcp.call("freeze_stop", {"freeze_id": freeze_id})
            written = payload(mcp.call("write_many", {"items": [
                {"address": "0x1100", "type": "u32", "value": 10},
                {"address": "0x1104", "type": "u32", "value": 20},
            ]}))
            self.assertTrue(written["all_verified"])
            freeze_id = payload(mcp.call("freeze_start", {
                "address": "0x1102", "type": "u16", "value": 0, "interval_ms": 50,
            }))["freeze_id"]
            try:
                blocked_undo = mcp.call("undo_last", {})
                self.assertTrue(blocked_undo.get("isError"))
                self.assertIn("a freeze is active", blocked_undo["content"][0]["text"])
            finally:
                mcp.call("freeze_stop", {"freeze_id": freeze_id})
            # First undo reverts the freeze_start entry (its write was a no-op here);
            # the second undo reverts the write_many batch.
            payload(mcp.call("undo_last", {}))
            undone = payload(mcp.call("undo_last", {}))
            self.assertTrue(undone["batch"])
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1100, 4))[0], 1)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1104, 4))[0], 2)

    def test_write_many_rechecks_expected_before_before_each_write(self):
        with make_fake() as fake:
            fake.write(0x1100, struct.pack("<I", 1))
            fake.write(0x1104, struct.pack("<I", 2))
            fake.after_write_mutations[0x1100] = {0x1104: struct.pack("<I", 0xCAFE)}
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            result = mcp.call("write_many", {"items": [
                {"address": "0x1100", "type": "u32", "value": 10, "expected_before": 1},
                {"address": "0x1104", "type": "u32", "value": 20, "expected_before": 2},
            ]})
            self.assertTrue(result.get("isError"))
            self.assertIn("expected_before mismatch: items[1]", result["content"][0]["text"])
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1100, 4))[0], 10)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1104, 4))[0], 0xCAFE)
            undone = payload(mcp.call("undo_last", {}))
            self.assertTrue(undone["batch"])
            self.assertEqual([item["address"] for item in undone["items"]], ["0x1100"])
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1100, 4))[0], 1)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1104, 4))[0], 0xCAFE)

    def test_write_many_undo_restores_latest_value_read_before_write(self):
        with make_fake() as fake:
            fake.write(0x1100, struct.pack("<I", 1))
            fake.write(0x1104, struct.pack("<I", 2))
            fake.after_write_mutations[0x1100] = {0x1104: struct.pack("<I", 7)}
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            result = payload(mcp.call("write_many", {"items": [
                {"address": "0x1100", "type": "u32", "value": 10},
                {"address": "0x1104", "type": "u32", "value": 20},
            ]}))
            self.assertTrue(result["all_verified"])
            self.assertEqual(result["items"][1]["before"], 7)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1104, 4))[0], 20)
            fake.after_write_mutations.clear()
            undone = payload(mcp.call("undo_last", {}))
            self.assertTrue(undone["batch"])
            self.assertEqual([item["status"] for item in undone["items"]], ["restored", "restored"])
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1100, 4))[0], 1)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1104, 4))[0], 7)

    def test_write_many_write_error_stops_and_undo_restores_prefix(self):
        with make_fake() as fake:
            for offset, value in ((0x1100, 1), (0x1104, 2), (0x1108, 3)):
                fake.write(offset, struct.pack("<I", value))
            fake.fail_write_addrs.add(0x1104)
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            result = mcp.call("write_many", {"items": [
                {"address": "0x1100", "type": "u32", "value": 10},
                {"address": "0x1104", "type": "u32", "value": 20},
                {"address": "0x1108", "type": "u32", "value": 30},
            ]})
            self.assertTrue(result.get("isError"))
            self.assertIn("ps4mem error", result["content"][0]["text"])
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1100, 4))[0], 10)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1104, 4))[0], 2)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1108, 4))[0], 3)
            fake.fail_write_addrs.clear()
            undone = payload(mcp.call("undo_last", {}))
            self.assertTrue(undone["batch"])
            self.assertEqual([item["address"] for item in undone["items"]], ["0x1100"])
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1100, 4))[0], 1)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1104, 4))[0], 2)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1108, 4))[0], 3)

    def test_undo_batch_rechecks_current_before_each_restore(self):
        with make_fake() as fake:
            fake.write(0x1100, struct.pack("<I", 1))
            fake.write(0x1104, struct.pack("<I", 2))
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            written = payload(mcp.call("write_many", {"items": [
                {"address": "0x1100", "type": "u32", "value": 10},
                {"address": "0x1104", "type": "u32", "value": 20},
            ]}))
            self.assertTrue(written["all_verified"])
            fake.after_write_mutations[0x1100] = {0x1104: struct.pack("<I", 0xBEEF)}
            blocked = mcp.call("undo_last", {})
            self.assertTrue(blocked.get("isError"))
            self.assertIn("differs from written and original", blocked["content"][0]["text"])
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1100, 4))[0], 1)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1104, 4))[0], 0xBEEF)

    def test_undo_batch_rechecks_initially_already_restored_items(self):
        with make_fake() as fake:
            fake.write(0x1100, struct.pack("<I", 1))
            fake.write(0x1104, struct.pack("<I", 2))
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            written = payload(mcp.call("write_many", {"items": [
                {"address": "0x1100", "type": "u32", "value": 10},
                {"address": "0x1104", "type": "u32", "value": 20},
            ]}))
            self.assertTrue(written["all_verified"])
            fake.write(0x1104, struct.pack("<I", 2))
            fake.after_write_mutations[0x1100] = {0x1104: struct.pack("<I", 0xBEEF)}
            blocked = mcp.call("undo_last", {})
            self.assertTrue(blocked.get("isError"))
            self.assertIn("differs from written and original", blocked["content"][0]["text"])
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1100, 4))[0], 1)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1104, 4))[0], 0xBEEF)
            self.assertEqual(payload(mcp.call("diagnostics", {}))["undo_entries"], 1)

    def test_undo_batch_counts_only_actual_restores(self):
        with make_fake() as fake:
            fake.write(0x1100, struct.pack("<I", 1))
            fake.write(0x1104, struct.pack("<I", 2))
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            written = payload(mcp.call("write_many", {"items": [
                {"address": "0x1100", "type": "u32", "value": 10},
                {"address": "0x1104", "type": "u32", "value": 20},
            ]}))
            self.assertTrue(written["all_verified"])
            before_diag = payload(mcp.call("diagnostics", {}))
            fake.after_write_mutations[0x1100] = {0x1104: struct.pack("<I", 2)}
            undone = payload(mcp.call("undo_last", {}))
            self.assertTrue(undone["batch"])
            self.assertEqual([item["status"] for item in undone["items"]], ["restored", "already_restored"])
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1100, 4))[0], 1)
            self.assertEqual(struct.unpack("<I", fake.read_bytes(42, 0x1104, 4))[0], 2)
            after_diag = payload(mcp.call("diagnostics", {}))
            self.assertEqual(
                after_diag["metrics"]["undo_restores"] - before_diag["metrics"]["undo_restores"], 1
            )

    def test_freeze_stop_keeps_entry_until_delayed_worker_exits(self):
        with make_fake() as fake:
            fake.write(0x1100, struct.pack("<I", 1))
            # The client timeout must exceed the 2 s freeze_stop join timeout so the
            # delayed worker is still blocked in client.write() when join returns.
            mcp = McpClient(fake.port, extra_env={"PS4MEM_TIMEOUT": "5"})
            self.addCleanup(mcp.close)
            started = payload(mcp.call("freeze_start", {
                "address": "0x1100", "type": "u32", "value": 5, "interval_ms": 50,
            }))
            freeze_id = started["freeze_id"]
            fake.write_delay_s = 2.5
            time.sleep(0.2)
            stopping = payload(mcp.call("freeze_stop", {"freeze_id": freeze_id}))
            self.assertFalse(stopping["stopped"])
            blocked = mcp.call("write_many", {"items": [
                {"address": "0x1100", "type": "u32", "value": 10},
            ]})
            self.assertTrue(blocked.get("isError"))
            self.assertIn("overlaps an active freeze", blocked["content"][0]["text"])
            time.sleep(0.7)
            fake.write_delay_s = 0.0
            stopped = payload(mcp.call("freeze_stop", {"freeze_id": freeze_id}))
            self.assertTrue(stopped["stopped"])
            written = payload(mcp.call("write_many", {"items": [
                {"address": "0x1100", "type": "u32", "value": 10},
            ]}))
            self.assertTrue(written["all_verified"])

    def test_find_pattern_tool(self):
        memory = bytearray(0x2000)
        memory[0x100:0x108] = b"\xaa\xaa\xaa\xde\x00\x0b\x00\x00"
        memory[0x300:0x304] = b"\xde\x11\x0b\x00"
        maps = [
            MemoryMap(start=0x1000, end=0x3000, offset=0, prot=PROT_READ | PROT_WRITE, name="[heap]"),
            MemoryMap(start=0x4000, end=0x5000, offset=0, prot=PROT_READ, name="libc.prx"),
        ]
        with FakePs4Debug(
            processes=[ProcessInfo(42, "eboot.bin")],
            infos={42: ProcessInfo(42, "eboot.bin", title_id="CUSA47783")},
            maps=maps,
            regions=[(0x1000, memory), (0x4000, bytearray(0x1000))],
        ) as fake:
            mcp = McpClient(fake.port)
            self.addCleanup(mcp.close)
            exact = payload(mcp.call("find_pattern", {"pattern": "de ad be"}))
            self.assertEqual(exact["items"], [])
            wildcard = payload(mcp.call("find_pattern", {"pattern": "de ?? 0b", "limit": 10}))
            self.assertEqual([item["address"] for item in wildcard["items"]], ["0x1103", "0x1300"])
            self.assertFalse(wildcard["truncated"])
            limited = payload(mcp.call("find_pattern", {"pattern": "de ?? 0b", "limit": 1}))
            self.assertTrue(limited["truncated"])
            self.assertEqual(len(limited["items"]), 1)
            bad = mcp.call("find_pattern", {"pattern": "?? ??"})
            self.assertTrue(bad.get("isError"))
            self.assertIn("MCP error -32602", bad["content"][0]["text"])
            bad_hex = mcp.call("find_pattern", {"pattern": "zz"})
            self.assertTrue(bad_hex.get("isError"))


if __name__ == "__main__":
    unittest.main()
