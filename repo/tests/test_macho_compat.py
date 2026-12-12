import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gen.macho_compat import issues_in_macho


def _version(major, minor=0, patch=0):
    return (major << 16) | (minor << 8) | patch


def _section(name, segname, bits):
    label = name.encode().ljust(16, b"\0")
    segment = segname.encode().ljust(16, b"\0")
    if bits == 32:
        return struct.pack("<16s16sIIIIIIIII", label, segment, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    return struct.pack("<16s16sQQIIIIIIII", label, segment, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)


def _segment(segname, sections, bits):
    name = segname.encode().ljust(16, b"\0")
    bodies = b"".join(_section(section, segname, bits) for section in sections)
    if bits == 32:
        cmd = 0x1
        prefix = struct.pack("<16sIIIIIIII", name, 0, 0, 0, 0, 7, 3, len(sections), 0)
    else:
        cmd = 0x19
        prefix = struct.pack("<16sQQQQIIII", name, 0, 0, 0, 0, 7, 3, len(sections), 0)
    body = prefix + bodies
    return struct.pack("<II", cmd, 8 + len(body)) + body


def _min_iphone(major, minor=0, patch=0):
    return struct.pack("<IIII", 0x25, 16, _version(major, minor, patch), 0)


def _build_version(major, minor=0, patch=0):
    return struct.pack("<IIIIII", 0x32, 24, 2, _version(major, minor, patch), 0, 0)


def _macho(cputype, cpusubtype, commands, bits):
    payload = b"".join(commands)
    if bits == 32:
        header = struct.pack(
            "<IIIIIII", 0xFEEDFACE, cputype, cpusubtype, 6, len(commands), len(payload), 0
        )
    else:
        header = struct.pack(
            "<IIIIIIII", 0xFEEDFACF, cputype, cpusubtype, 6, len(commands), len(payload), 0, 0
        )
    return header + payload


def _fat(slices):
    offset = 8 + 20 * len(slices)
    headers = []
    body = b""
    for blob in slices:
        cputype, cpusubtype = struct.unpack_from("<II", blob, 4)
        headers.append(struct.pack(">IIIII", cputype, cpusubtype, offset, len(blob), 0))
        body += blob
        offset += len(blob)
    return struct.pack(">II", 0xCAFEBABE, len(slices)) + b"".join(headers) + body


class MachOCompatTests(unittest.TestCase):
    def test_armv7_picsymbolstub5_fails(self):
        image = _macho(
            12,
            9,
            [_segment("__TEXT", ["__picsymbolstub5"], 32)],
            32,
        )
        issues = issues_in_macho(image)
        self.assertEqual([issue.arch for issue in issues], ["armv7"])
        self.assertIn("__picsymbolstub5", issues[0].rule)

    def test_armv7_stub_helper_passes(self):
        image = _macho(
            12,
            9,
            [_segment("__TEXT", ["__stub_helper"], 32)],
            32,
        )
        self.assertEqual(issues_in_macho(image), [])

    def test_arm64e_new_abi_below_ios_14_fails(self):
        image = _macho(
            0x0100000C,
            2 | (0x80 << 24),
            [_segment("__TEXT", ["__text"], 64), _build_version(13)],
            64,
        )
        issues = issues_in_macho(image)
        self.assertEqual([issue.arch for issue in issues], ["arm64e"])
        self.assertIn("14.0", issues[0].rule)

    def test_arm64e_new_abi_on_ios_14_passes(self):
        image = _macho(
            0x0100000C,
            2 | (0x80 << 24),
            [_segment("__TEXT", ["__text"], 64), _build_version(14)],
            64,
        )
        self.assertEqual(issues_in_macho(image), [])

    def test_data_const_below_ios_9_fails(self):
        image = _macho(
            0x0100000C,
            0,
            [_segment("__DATA_CONST", [], 64), _min_iphone(8)],
            64,
        )
        issues = issues_in_macho(image)
        self.assertEqual(len(issues), 1)
        self.assertIn("__DATA_CONST", issues[0].rule)

    def test_data_const_on_ios_9_passes(self):
        image = _macho(
            0x0100000C,
            0,
            [_segment("__DATA_CONST", [], 64), _min_iphone(9)],
            64,
        )
        self.assertEqual(issues_in_macho(image), [])

    def test_fat_reports_the_bad_armv7_slice(self):
        arm64 = _macho(
            0x0100000C,
            0,
            [_segment("__TEXT", ["__text"], 64), _min_iphone(14)],
            64,
        )
        armv7 = _macho(
            12,
            9,
            [_segment("__TEXT", ["__picsymbolstub5"], 32)],
            32,
        )
        issues = issues_in_macho(_fat([arm64, armv7]))
        self.assertEqual([issue.arch for issue in issues], ["armv7"])


if __name__ == "__main__":
    unittest.main()
