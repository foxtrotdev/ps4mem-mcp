import struct
import unittest

from ps4mem_mcp.protocol import (
    MAX_READ_CHUNK,
    MemoryMap,
    ProcessInfo,
    PROT_READ,
    PROT_WRITE,
    Ps4DebugClient,
    Ps4DebugUnavailable,
)
from ps4mem_mcp.scanner import (
    PATTERN_MAX_BYTES,
    ProcessChangedError,
    ScanError,
    find_pattern,
    format_value,
    parse_address,
    parse_pattern,
    parse_typed_value,
    resolve_maps,
    scan_filter,
    scan_first,
)
from tests.fake_ps4debug import FakePs4Debug


def region_map(start, length, *, writable=True, name="[heap]"):
    prot = PROT_READ | (PROT_WRITE if writable else 0)
    return MemoryMap(start=start, end=start + length, offset=0, prot=prot, name=name)


class ScannerTests(unittest.TestCase):
    def make_client(self, fake):
        client = Ps4DebugClient(fake.host, fake.port, timeout=2)
        client.connect()
        self.addCleanup(client.close)
        return client

    def test_exact_float_writable_only(self):
        heap = bytearray(0x2000)
        ro = bytearray(0x1000)
        struct.pack_into("<f", heap, 0x100, 120.0)
        struct.pack_into("<f", ro, 0x100, 120.0)
        maps = [
            region_map(0x1000, 0x2000, writable=True, name="[heap]"),
            region_map(0x4000, 0x1000, writable=False, name="libc.prx"),
        ]
        with FakePs4Debug(
            processes=[ProcessInfo(1, "eboot.bin")],
            infos={1: ProcessInfo(1, "eboot.bin", title_id="CUSA47783")},
            maps=maps,
            regions=[(0x1000, heap), (0x4000, ro)],
        ) as fake:
            client = self.make_client(fake)
            outcome = scan_first(
                client, 1, "float", "exact", 120.0, None, resolve_maps(maps),
                process_name="eboot.bin", title_id="CUSA47783",
            )
        self.assertEqual(outcome.state.values, {0x1100: 120.0})
        self.assertEqual(outcome.candidates, 1)
        self.assertEqual(outcome.skipped_bytes, 0)
        self.assertEqual(outcome.maps_scanned, 1)
        self.assertEqual(len(outcome.state.scan_id), 8)

    def test_exact_u64_and_double_aligned(self):
        data = bytearray(0x4000)
        big_u64 = (1 << 60) + 123
        struct.pack_into("<Q", data, 0x200, big_u64)
        struct.pack_into("<d", data, 0x1000, 12.5)
        maps = [region_map(0x10000, len(data))]
        with FakePs4Debug(maps=maps, regions=[(0x10000, data)]) as fake:
            client = self.make_client(fake)
            u64 = scan_first(client, 1, "u64", "exact", parse_typed_value("u64", str(big_u64)), None, maps)
            double = scan_first(client, 1, "double", "exact", 12.5, None, maps)
        self.assertEqual(u64.state.values, {0x10200: big_u64})
        self.assertEqual(format_value("u64", u64.state.values[0x10200]), str(big_u64))
        self.assertIsInstance(format_value("u64", big_u64), str)
        self.assertEqual(double.state.values, {0x11000: 12.5})

    def test_unaligned_crosses_chunk_boundary(self):
        data = bytearray(MAX_READ_CHUNK + 0x1000)
        boundary_addr = 0x10000000 + MAX_READ_CHUNK - 4
        struct.pack_into("<d", data, MAX_READ_CHUNK - 4, 42.25)
        maps = [region_map(0x10000000, len(data))]
        with FakePs4Debug(maps=maps, regions=[(0x10000000, data)]) as fake:
            client = self.make_client(fake)
            aligned = scan_first(client, 1, "double", "exact", 42.25, None, maps, aligned=True)
            unaligned = scan_first(client, 1, "double", "exact", 42.25, None, maps, aligned=False)
        self.assertEqual(aligned.state.values, {})
        self.assertEqual(unaligned.state.values, {boundary_addr: 42.25})

    def test_between_range_and_module_filters(self):
        a = bytearray(0x1000)
        b = bytearray(0x1000)
        struct.pack_into("<I", a, 0x10, 50)
        struct.pack_into("<I", a, 0x20, 150)
        struct.pack_into("<I", b, 0x10, 150)
        maps = [
            region_map(0x1000, 0x1000, name="[heap]"),
            region_map(0x2000, 0x1000, name="libfoo.prx"),
        ]
        with FakePs4Debug(maps=maps, regions=[(0x1000, a), (0x2000, b)]) as fake:
            client = self.make_client(fake)
            between = scan_first(client, 1, "u32", "between", 100, 200, maps)
            only_mod = scan_first(client, 1, "u32", "exact", 150, None, resolve_maps(maps, module="LIBFOO"))
            ranged = scan_first(
                client, 1, "u32", "exact", 150, None,
                resolve_maps(maps, range_start=parse_address("0x1000"), range_end=parse_address("0x1018")),
            )
        self.assertEqual(between.state.values, {0x1020: 150, 0x2010: 150})
        self.assertEqual(only_mod.state.values, {0x2010: 150})
        self.assertEqual(ranged.state.values, {})
        self.assertEqual(len(resolve_maps(maps, scope="readable")), 2)

    def test_skipped_block_counts_skipped_bytes(self):
        data = bytearray(MAX_READ_CHUNK + 0x10000)
        struct.pack_into("<f", data, MAX_READ_CHUNK + 0x10, 7.5)
        maps = [region_map(0x10000000, len(data))]
        with FakePs4Debug(maps=maps, regions=[(0x10000000, data)]) as fake:
            fake.fail_read_addrs.add(0x10000000)
            client = self.make_client(fake)
            outcome = scan_first(client, 1, "float", "exact", 7.5, None, maps)
        self.assertEqual(outcome.state.values, {0x10000000 + MAX_READ_CHUNK + 0x10: 7.5})
        self.assertEqual(outcome.skipped_bytes, MAX_READ_CHUNK)
        self.assertEqual(outcome.bytes_scanned, 0x10000)

    def test_all_blocks_fail_raises_without_state(self):
        maps = [region_map(0x10000000, 0x2000)]
        with FakePs4Debug(maps=maps, regions=[(0x10000000, bytearray(0x2000))]) as fake:
            fake.fail_all_reads = True
            client = self.make_client(fake)
            with self.assertRaises(ScanError):
                scan_first(client, 1, "u32", "exact", 0, None, maps)

    def test_connection_loss_raises(self):
        maps = [region_map(0x10000000, 0x2000)]
        with FakePs4Debug(maps=maps, regions=[(0x10000000, bytearray(0x2000))]) as fake:
            fake.close_after_reads = 0
            client = self.make_client(fake)
            with self.assertRaises(Ps4DebugUnavailable):
                scan_first(client, 1, "u32", "exact", 0, None, maps)

    def test_max_candidates_raises(self):
        data = bytearray(100)
        maps = [region_map(0x10000000, len(data))]
        with FakePs4Debug(maps=maps, regions=[(0x10000000, data)]) as fake:
            client = self.make_client(fake)
            with self.assertRaises(ScanError):
                scan_first(client, 1, "u32", "exact", 0, None, maps, max_candidates=3)

    def test_float_exact_matches_float32_rounded_value(self):
        data = bytearray(0x100)
        struct.pack_into("<f", data, 0x10, 133.1)
        maps = [region_map(0x10000, len(data))]
        with FakePs4Debug(maps=maps, regions=[(0x10000, data)]) as fake:
            client = self.make_client(fake)
            outcome = scan_first(client, 1, "float", "exact", 133.1, None, maps)
        expected = struct.unpack("<f", struct.pack("<f", 133.1))[0]
        self.assertEqual(outcome.state.values, {0x10010: expected})

    def test_parse_typed_value_accepts_decimal_and_hex_strings_for_u64(self):
        self.assertEqual(parse_typed_value("u64", "18446744073709551615"), (1 << 64) - 1)
        self.assertEqual(parse_typed_value("u64", "0xffffffffffffffff"), (1 << 64) - 1)
        self.assertEqual(parse_typed_value("i64", "-9223372036854775808"), -(1 << 63))
        self.assertEqual(parse_typed_value("u8", 255), 255)
        with self.assertRaises(ValueError):
            parse_typed_value("u8", 256)
        with self.assertRaises(ValueError):
            parse_typed_value("float", float("nan"))
        with self.assertRaises(ValueError):
            parse_address("-1")


class ScannerFilterTests(unittest.TestCase):
    def make_client(self, fake):
        client = Ps4DebugClient(fake.host, fake.port, timeout=2)
        client.connect()
        self.addCleanup(client.close)
        return client

    def make_scan(self, fake, data, count):
        maps = [region_map(0x10000, len(data))]
        struct.pack_into("<I", data, 0x10, count)
        struct.pack_into("<I", data, 0x20, count + 10)
        fake.infos[1] = ProcessInfo(1, "eboot.bin", title_id="CUSA47783")
        client = self.make_client(fake)
        outcome = scan_first(
            client, 1, "u32", "exact", count, None, maps,
            process_name="eboot.bin", title_id="CUSA47783",
        )
        return client, outcome.state, data

    def test_filter_decreased_updates_previous(self):
        data = bytearray(0x1000)
        with FakePs4Debug(
            processes=[ProcessInfo(1, "eboot.bin")],
            maps=[region_map(0x10000, len(data))],
            regions=[(0x10000, data)],
        ) as fake:
            client, state, data = self.make_scan(fake, data, 100)
            self.assertEqual(state.values, {0x10010: 100})
            struct.pack_into("<I", data, 0x10, 90)
            result = scan_filter(client, state, "decreased", None, None)
            self.assertEqual(result.values, {0x10010: 90})
            self.assertEqual((result.before, result.after, result.unreadable), (1, 1, 0))
            struct.pack_into("<I", data, 0x10, 90)
            state.values = result.values
            same = scan_filter(client, state, "unchanged", None, None)
            self.assertEqual(same.values, {0x10010: 90})

    def test_filter_increased_changed_unchanged_by_and_between(self):
        data = bytearray(0x1000)
        with FakePs4Debug(
            processes=[ProcessInfo(1, "eboot.bin")],
            maps=[region_map(0x10000, len(data))],
            regions=[(0x10000, data)],
        ) as fake:
            client, state, data = self.make_scan(fake, data, 100)
            struct.pack_into("<I", data, 0x10, 117)
            inc = scan_filter(client, state, "increased", None, None)
            self.assertEqual(inc.values, {0x10010: 117})
            state.values = inc.values
            struct.pack_into("<I", data, 0x10, 124)
            inc_by = scan_filter(client, state, "increased_by", 7, None)
            self.assertEqual(inc_by.values, {0x10010: 124})
            state.values = inc_by.values
            struct.pack_into("<I", data, 0x10, 110)
            changed = scan_filter(client, state, "changed", None, None)
            self.assertEqual(changed.values, {0x10010: 110})
            state.values = {0x10010: 100}
            struct.pack_into("<I", data, 0x10, 95)
            dec_by = scan_filter(client, state, "decreased_by", 5, None)
            self.assertEqual(dec_by.values, {0x10010: 95})
            state.values = dec_by.values
            state.values[0x10020] = 100
            struct.pack_into("<I", data, 0x10, 150)
            struct.pack_into("<I", data, 0x20, 150)
            between = scan_filter(client, state, "between", 100, 200)
            self.assertEqual(between.values, {0x10010: 150, 0x10020: 150})

    def test_filter_unreadable_candidate_dropped(self):
        data = bytearray(0x1000)
        with FakePs4Debug(
            processes=[ProcessInfo(1, "eboot.bin")],
            maps=[region_map(0x10000, len(data))],
            regions=[(0x10000, data)],
        ) as fake:
            client, state, data = self.make_scan(fake, data, 100)
            state.values[0x10100] = 100
            struct.pack_into("<I", data, 0x100, 100)
            fake.fail_read_addrs.add(0x10010)
            result = scan_filter(client, state, "exact", 100, None)
            self.assertEqual(result.values, {0x10100: 100})
            self.assertEqual(result.unreadable, 1)

    def test_filter_connection_loss_leaves_input_state_untouched(self):
        data = bytearray(0x1000)
        with FakePs4Debug(
            processes=[ProcessInfo(1, "eboot.bin")],
            maps=[region_map(0x10000, len(data))],
            regions=[(0x10000, data)],
        ) as fake:
            client, state, data = self.make_scan(fake, data, 100)
            before = dict(state.values)
            fake.close_after_reads = 0
            with self.assertRaises(Ps4DebugUnavailable):
                scan_filter(client, state, "decreased", None, None)
            self.assertEqual(state.values, before)

    def test_filter_process_identity_mismatch_raises(self):
        data = bytearray(0x1000)
        with FakePs4Debug(
            processes=[ProcessInfo(1, "eboot.bin")],
            maps=[region_map(0x10000, len(data))],
            regions=[(0x10000, data)],
        ) as fake:
            client, state, data = self.make_scan(fake, data, 100)
            fake.infos[1] = ProcessInfo(1, "eboot.bin", title_id="CUSA00001")
            with self.assertRaises(ProcessChangedError):
                scan_filter(client, state, "decreased", None, None)

    def test_parse_pattern_hex_and_wildcards(self):
        pattern, mask = parse_pattern("de ad be ef")
        self.assertEqual(pattern, bytes.fromhex("deadbeef"))
        self.assertIsNone(mask)
        pattern, mask = parse_pattern("0xde ?? 0b")
        self.assertEqual(pattern, bytes([0xDE, 0x00, 0x0B]))
        self.assertEqual(mask, bytes([0xFF, 0x00, 0xFF]))
        pattern, mask = parse_pattern("de??0b")
        self.assertEqual(pattern, bytes([0xDE, 0x00, 0x0B]))
        self.assertEqual(mask, bytes([0xFF, 0x00, 0xFF]))
        for bad in ("", "?? ??", "abc", "zz", "aa " * (PATTERN_MAX_BYTES + 1)):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_pattern(bad)

    def test_find_pattern_overlaps_limit_and_wildcard(self):
        data = bytearray(0x1000)
        data[0x100:0x103] = b"\xaa\xaa\xaa"
        data[0x200:0x204] = b"\xde\x00\x0b\x11"
        maps = [region_map(0x10000, len(data))]
        with FakePs4Debug(maps=maps, regions=[(0x10000, data)]) as fake:
            client = self.make_client(fake)
            pattern, mask = parse_pattern("aa aa")
            limited = find_pattern(client, 1, pattern, mask, maps, limit=1)
            self.assertEqual(limited.hits, [(0x10100, "[heap]")])
            self.assertTrue(limited.truncated)
            both = find_pattern(client, 1, pattern, mask, maps, limit=2)
            self.assertEqual(both.hits, [(0x10100, "[heap]"), (0x10101, "[heap]")])
            self.assertFalse(both.truncated)
            self.assertEqual(both.bytes_scanned, len(data))
            self.assertEqual(both.skipped_bytes, 0)
            self.assertEqual(both.maps_scanned, 1)
            pattern, mask = parse_pattern("de ?? 0b")
            wildcard = find_pattern(client, 1, pattern, mask, maps, limit=10)
            self.assertEqual(wildcard.hits, [(0x10200, "[heap]")])
            self.assertFalse(wildcard.truncated)

    def test_find_pattern_chunk_boundary_and_tail_reset(self):
        size = MAX_READ_CHUNK + 0x100
        data = bytearray(size)
        pattern = b"\x11\x22\x33\x44"
        offset = MAX_READ_CHUNK - 2
        data[offset:offset + len(pattern)] = pattern
        maps = [region_map(0x100000, size, name="[big]")]
        with FakePs4Debug(maps=maps, regions=[(0x100000, data)]) as fake:
            client = self.make_client(fake)
            outcome = find_pattern(client, 1, pattern, None, maps, limit=10)
        self.assertEqual(outcome.hits, [(0x100000 + offset, "[big]")])
        self.assertEqual(outcome.bytes_scanned, size)
        self.assertFalse(outcome.truncated)

        size = 3 * MAX_READ_CHUNK
        data = bytearray(size)
        data[MAX_READ_CHUNK - 1:MAX_READ_CHUNK + 2] = b"\xaa\xbb\xcc"
        maps = [region_map(0x200000, size)]
        with FakePs4Debug(maps=maps, regions=[(0x200000, data)]) as fake:
            client = self.make_client(fake)
            fake.fail_read_addrs.add(0x200000 + MAX_READ_CHUNK)
            outcome = find_pattern(client, 1, b"\xaa\xbb\xcc", None, maps, limit=10)
        self.assertEqual(outcome.hits, [])
        self.assertEqual(outcome.skipped_bytes, MAX_READ_CHUNK)
        self.assertEqual(outcome.bytes_scanned, 2 * MAX_READ_CHUNK)

        first = bytearray(0x100)
        second = bytearray(0x100)
        first[0xFE:0x100] = b"\xaa\xbb"
        second[0:2] = b"\xcc\xdd"
        maps = [region_map(0x300000, 0x100), region_map(0x400000, 0x100)]
        with FakePs4Debug(
            maps=maps, regions=[(0x300000, first), (0x400000, second)]
        ) as fake:
            client = self.make_client(fake)
            outcome = find_pattern(client, 1, b"\xaa\xbb\xcc", None, maps, limit=10)
        self.assertEqual(outcome.hits, [])
        self.assertEqual(outcome.bytes_scanned, 0x200)
        self.assertEqual(outcome.maps_scanned, 2)


if __name__ == "__main__":
    unittest.main()
