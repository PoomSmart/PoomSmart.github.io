import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gen.macho_compat import (
    _deployment_gap,
    _effective_claim,
    code_deployments,
    issues_in_macho,
)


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


def _macho(cputype, cpusubtype, commands, bits, filetype=6):
    payload = b"".join(commands)
    if bits == 32:
        header = struct.pack(
            "<IIIIIII", 0xFEEDFACE, cputype, cpusubtype, filetype, len(commands), len(payload), 0
        )
    else:
        header = struct.pack(
            "<IIIIIIII",
            0xFEEDFACF,
            cputype,
            cpusubtype,
            filetype,
            len(commands),
            len(payload),
            0,
            0,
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

    def test_arm64e_class_ro_ptrauth_below_ios_15_4_fails(self):
        image = _arm64e_with_objc_data(15, 0, auth_class_ro=True)
        issues = issues_in_macho(image)
        self.assertEqual([issue.arch for issue in issues], ["arm64e"])
        self.assertIn("15.4", issues[0].rule)

    def test_arm64e_class_ro_ptrauth_on_ios_15_4_passes(self):
        image = _arm64e_with_objc_data(15, 4, auth_class_ro=True)
        self.assertEqual(issues_in_macho(image), [])

    def test_arm64e_plain_class_ro_below_ios_15_4_passes(self):
        image = _arm64e_with_objc_data(15, 0, auth_class_ro=False)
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

    def test_code_deployments_reads_dylib_minos_and_skips_objects(self):
        dylib = _macho(0x0100000C, 0, [_min_iphone(5)], 64)
        obj = _macho(0x0100000C, 0, [_min_iphone(5)], 64, filetype=1)
        self.assertEqual(code_deployments(dylib), [("arm64", (5, 0, 0))])
        self.assertEqual(code_deployments(obj), [])

    def test_deployment_gap_when_every_relevant_slice_is_newer(self):
        gap = _deployment_gap((4, 0, 0), [("armv7", (5, 0, 0)), ("arm64", (7, 0, 0))])
        self.assertIn("iOS 4.0", gap)
        self.assertIn("iOS 5.0", gap)

    def test_deployment_gap_passes_when_an_older_slice_covers_the_claim(self):
        self.assertIsNone(
            _deployment_gap((6, 0, 0), [("armv7", (6, 0, 0)), ("arm64", (11, 0, 0))])
        )

    def test_deployment_gap_fails_when_only_a_newer_architecture_is_present(self):
        gap = _deployment_gap((5, 0, 0), [("arm64", (7, 0, 0))])
        self.assertIn("no binary", gap)
        self.assertIsNone(_deployment_gap((7, 0, 0), [("arm64", (7, 0, 0))]))

    def test_effective_claim_uses_the_highest_firmware_lower_bound(self):
        record = _record("", "iphoneos-arm", "firmware (>= 4.0), firmware (>= 6.0)")
        self.assertEqual(_effective_claim(record, {}), (6, 0, 0))

    def test_effective_claim_uses_the_lower_of_depiction_and_firmware(self):
        record = _record(
            "https://poomsmart.github.io/repo/depictions/amber.html",
            "iphoneos-arm",
            "firmware (>= 11.0)",
        )
        depictions = {"amber": (7, 0, 0)}
        self.assertEqual(_effective_claim(record, depictions), (7, 0, 0))

    def test_effective_claim_lifts_rootless_packages_to_ios_15(self):
        record = _record(
            "https://poomsmart.github.io/repo/depictions/emojilibrary.html",
            "iphoneos-arm64",
            "firmware (>= 5.1)",
        )
        depictions = {"emojilibrary": (5, 1, 0)}
        self.assertEqual(_effective_claim(record, depictions), (15, 0, 0))


class _Record:
    def __init__(self, depiction, architecture, depends):
        self.depiction = depiction
        self.fields = {"Architecture": architecture, "Depends": depends}


def _record(depiction, architecture, depends):
    return _Record(depiction, architecture, depends)


def _arm64e_with_objc_data(major, minor, auth_class_ro):
    # 32-byte mach_header_64 + 152-byte LC_SEGMENT_64 (1 section) + 24-byte LC_BUILD_VERSION = 208
    sect_off = 208
    sect_size = 40
    sect = struct.pack(
        "<16s16sQQIIIIIIII",
        b"__objc_data".ljust(16, b"\0"),
        b"__DATA".ljust(16, b"\0"),
        0,
        sect_size,
        sect_off,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
    )
    prefix = struct.pack("<16sQQQQIIII", b"__DATA".ljust(16, b"\0"), 0, 0, 0, 0, 7, 3, 1, 0)
    seg = struct.pack("<II", 0x19, 8 + len(prefix) + len(sect)) + prefix + sect
    image = _macho(0x0100000C, 2 | (0x80 << 24), [seg, _build_version(major, minor)], 64)
    if auth_class_ro:
        # auth=1, bind=0, key=DA(2), addrDiv=1, diversity=0x61F8
        word = (1 << 63) | (2 << 49) | (1 << 48) | (0x61F8 << 32)
    else:
        word = 0xC000
    return image + b"\0" * 32 + struct.pack("<Q", word)


if __name__ == "__main__":
    unittest.main()
