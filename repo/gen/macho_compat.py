"""Reject newest debs whose Mach-O slices cannot run on the iOS version they claim."""

import bz2
import gzip
import io
import lzma
import os
import re
import struct
import tarfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from .deb_index import version_compare

_FAT_MAGIC = 0xCAFEBABE
_FAT_MAGIC_64 = 0xCAFEBABF
_MH_MAGIC = 0xFEEDFACE
_MH_MAGIC_64 = 0xFEEDFACF
_MH_CIGAM = 0xCEFAEDFE
_MH_CIGAM_64 = 0xCFFAEDFE

_CPU_TYPE_ARM = 12
_CPU_TYPE_ARM64 = 0x0100000C
_CPU_TYPES = {7, 12, 18, 0x01000007, _CPU_TYPE_ARM64, 0x0200000C}

_LC_SEGMENT = 0x1
_LC_SEGMENT_64 = 0x19
_LC_VERSION_MIN_IPHONEOS = 0x25
_LC_BUILD_VERSION = 0x32
_PLATFORM_IOS = 2
_PLATFORM_IOSSIMULATOR = 7

_ARM_SUBTYPES = {6: "armv6", 9: "armv7", 11: "armv7s"}
_32BIT_ARCHS = frozenset(_ARM_SUBTYPES.values())

_MH_EXECUTE = 0x2
_MH_DYLIB = 0x6
_MH_BUNDLE = 0x8
_CODE_FILETYPES = frozenset({_MH_EXECUTE, _MH_DYLIB, _MH_BUNDLE})

# First iOS release that shipped each architecture. A slice for a newer
# architecture does not have to support an older claimed minimum.
_ARCH_FLOOR = {
    "armv6": (1, 0, 0),
    "armv7": (3, 0, 0),
    "armv7s": (6, 0, 0),
    "arm64": (7, 0, 0),
    "arm64e": (12, 0, 0),
}
_ROOTLESS_ARCHITECTURES = frozenset({"iphoneos-arm64", "iphoneos-arm64e"})
_ROOTLESS_FLOOR = (15, 0, 0)
# Claim iOS 4 while the binaries were built for iOS 5. Left as published.
_DEPLOYMENT_CLAIM_WHITELIST = frozenset({
    "com.ps.staticzoom",
    "com.ps.tapformore",
})
_FIRMWARE_MIN = re.compile(r"firmware\s*\(\s*>=\s*([^)\s]+)\s*\)", re.IGNORECASE)


class MachOCompatError(ValueError):
    pass


@dataclass(frozen=True)
class SliceIssue:
    arch: str
    rule: str


def check_latest_debs(records, repo_dir: Path) -> None:
    """Raise when the newest deb of any package/architecture pair is incompatible."""
    latest = _latest_records(records)
    if not latest:
        return
    depictions = _depiction_versions()
    workers = os.cpu_count() or 1
    with ThreadPoolExecutor(max_workers=workers) as executor:
        grouped = executor.map(
            partial(_record_hits, repo_dir=repo_dir, depictions=depictions), latest
        )
        compat_hits: list[str] = []
        deploy_hits: list[str] = []
        for compat, deploy in grouped:
            compat_hits.extend(compat)
            deploy_hits.extend(deploy)
    parts: list[str] = []
    if compat_hits:
        parts.append(
            "The following binaries are incompatible with the iOS version they claim:\n"
            + "\n".join(compat_hits)
        )
    if deploy_hits:
        parts.append(
            "The following packages claim an iOS version their binaries were not built for:\n"
            + "\n".join(deploy_hits)
        )
    if parts:
        raise MachOCompatError("\n\n".join(parts))


def _record_hits(record, repo_dir: Path, depictions) -> tuple[list[str], list[str]]:
    filename = record.fields.get("Filename", "")
    deb_path = _resolve_deb(filename, repo_dir)
    try:
        found, deployments = _inspect_deb(deb_path)
        claim = _effective_claim(record, depictions)
    except (OSError, ValueError, tarfile.TarError, lzma.LZMAError) as error:
        raise MachOCompatError(f"{filename or deb_path}: {error}") from error
    compat = [
        f"  {record.package} {record.version} {filename} {member} "
        f"{issue.arch}: {issue.rule}"
        for member, issue in found
    ]
    deploy: list[str] = []
    if claim is not None and record.package not in _DEPLOYMENT_CLAIM_WHITELIST:
        gap = _deployment_gap(claim, deployments)
        if gap:
            deploy.append(f"  {record.package} {record.version} {filename}: {gap}")
    return compat, deploy


def _depiction_versions() -> dict[str, tuple[int, int, int]]:
    from .data_loader import load_all_tweaks, parse_ios_range

    versions = {}
    for entry in load_all_tweaks():
        ios = entry.get("ios")
        if ios:
            versions[entry["file"]] = _parse_version(parse_ios_range(ios).min)
    return versions


def _effective_claim(record, depictions: dict[str, tuple[int, int, int]]):
    """Lowest iOS this deb says it supports, or None when it makes no claim."""
    from .data_loader import DEPICTION_URL_PATTERN

    versions = []
    match = DEPICTION_URL_PATTERN.match(record.depiction or "")
    if match:
        depicted = depictions.get(match.group(1))
        if depicted is not None:
            versions.append(depicted)
    firmware = [
        _parse_version(text) for text in _FIRMWARE_MIN.findall(record.fields.get("Depends", ""))
    ]
    if firmware:
        versions.append(max(firmware))
    if not versions:
        return None
    claim = min(versions)
    if record.fields.get("Architecture", "") in _ROOTLESS_ARCHITECTURES:
        claim = max(claim, _ROOTLESS_FLOOR)
    return claim


def _deployment_gap(claim, deployments) -> str | None:
    """Return why no binary can load on ``claim``, or None when one can."""
    if not deployments:
        return None
    relevant = [
        built for arch, built in deployments if _ARCH_FLOOR.get(arch, (0, 0, 0)) <= claim
    ]
    if any(built <= claim for built in relevant):
        return None
    if not relevant:
        return (
            f"claims iOS {_format_version(claim)} but has no binary "
            "for an architecture from that iOS"
        )
    oldest = min(relevant)
    return (
        f"claims iOS {_format_version(claim)} but binaries were built "
        f"for iOS {_format_version(oldest)}"
    )


def _parse_version(text: str) -> tuple[int, int, int]:
    parts = text.split(".")
    if not 1 <= len(parts) <= 3 or not all(part.isdigit() for part in parts):
        raise ValueError(f"invalid iOS version {text!r}")
    numbers = [int(part) for part in parts]
    while len(numbers) < 3:
        numbers.append(0)
    return numbers[0], numbers[1], numbers[2]


def _format_version(version: tuple[int, int, int]) -> str:
    major, minor, patch = version
    if patch:
        return f"{major}.{minor}.{patch}"
    return f"{major}.{minor}"


def issues_in_deb(path: Path) -> list[tuple[str, SliceIssue]]:
    """Return ``(tar member, issue)`` for every incompatible slice in a deb."""
    found, _deployments = _inspect_deb(path)
    return found


def _inspect_deb(path: Path):
    payload = _data_tar_bytes(path)
    found: list[tuple[str, SliceIssue]] = []
    deployments: list[tuple[str, tuple[int, int, int]]] = []
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as archive:
        for member in archive.getmembers():
            if not member.isfile() or member.size < 4:
                continue
            extracted = archive.extractfile(member)
            if extracted is None:
                continue
            blob = extracted.read()
            if not _looks_like_macho(blob):
                continue
            for issue in issues_in_macho(blob):
                found.append((member.name, issue))
            deployments.extend(code_deployments(blob))
    return found, deployments


def code_deployments(data: bytes) -> list[tuple[str, tuple[int, int, int]]]:
    """Return ``(arch, deployment target)`` for dylibs, bundles, and executables."""
    found = []
    for image in _images(data):
        if image.filetype not in _CODE_FILETYPES or not image.minoses:
            continue
        found.append((image.arch, max(image.minoses)))
    return found


def issues_in_macho(data: bytes) -> list[SliceIssue]:
    """Return compatibility failures for a thin or fat Mach-O image."""
    issues: list[SliceIssue] = []
    for image in _images(data):
        issues.extend(_slice_issues(image))
    return issues


def _latest_records(records):
    winners = {}
    for record in records:
        key = (record.package, record.fields.get("Architecture", ""))
        current = winners.get(key)
        if current is None or version_compare(record.version, current.version) > 0:
            winners[key] = record
    return list(winners.values())


def _resolve_deb(filename: str, repo_dir: Path) -> Path:
    relative = filename[2:] if filename.startswith("./") else filename
    if not relative:
        raise MachOCompatError("deb record is missing Filename")
    return repo_dir / relative


def _data_tar_bytes(path: Path) -> bytes:
    with path.open("rb") as handle:
        magic = handle.read(8)
        if magic != b"!<arch>\n":
            raise ValueError(f"{path}: not a deb archive")
        while True:
            header = handle.read(60)
            if not header:
                break
            if len(header) != 60:
                raise ValueError(f"{path}: truncated ar header")
            member_size = int(header[48:58])
            name, data_size = _ar_name(handle, header[:16], member_size)
            payload = _read_exact(handle, data_size, path)
            if member_size % 2:
                _read_exact(handle, 1, path)
            if name.startswith("data.tar"):
                return _decompress_tar(name, payload, path)
    raise ValueError(f"{path}: missing data.tar member")


def _ar_name(handle, raw_name: bytes, member_size: int) -> tuple[str, int]:
    name = raw_name.decode("ascii", "replace")
    if name.startswith("#1/"):
        name_len = int(name[3:])
        name = _read_exact(handle, name_len, "deb").decode("utf-8", "replace").rstrip("\x00")
        return name, member_size - name_len
    return name.rstrip(" /"), member_size


def _read_exact(handle, size: int, path) -> bytes:
    data = handle.read(size)
    if len(data) != size:
        raise ValueError(f"{path}: truncated deb archive")
    return data


def _decompress_tar(name: str, payload: bytes, path: Path) -> bytes:
    if name == "data.tar":
        return payload
    if name.endswith(".gz"):
        return gzip.decompress(payload)
    if name.endswith(".bz2"):
        return bz2.decompress(payload)
    if name.endswith((".xz", ".lzma")):
        return lzma.decompress(payload)
    if name.endswith(".zst"):
        import compression.zstd

        return compression.zstd.decompress(payload)
    raise ValueError(f"{path}: unsupported data member {name}")


def _looks_like_macho(data: bytes) -> bool:
    if len(data) < 8:
        return False
    magic = struct.unpack("<I", data[:4])[0]
    if magic in (_MH_MAGIC, _MH_MAGIC_64, _MH_CIGAM, _MH_CIGAM_64):
        return True
    fat_magic, nfat = struct.unpack(">II", data[:8])
    if fat_magic not in (_FAT_MAGIC, _FAT_MAGIC_64) or not 1 <= nfat <= 32:
        return False
    header_size = 20 if fat_magic == _FAT_MAGIC else 32
    if len(data) < 8 + header_size:
        return False
    cputype = struct.unpack(">I", data[8:12])[0]
    return cputype in _CPU_TYPES


def _images(data: bytes):
    fat_magic = struct.unpack(">I", data[:4])[0]
    if fat_magic in (_FAT_MAGIC, _FAT_MAGIC_64):
        yield from _fat_images(data, fat_magic)
        return
    yield _parse_thin(data)


def _fat_images(data: bytes, magic: int):
    nfat = struct.unpack(">I", data[4:8])[0]
    offset = 8
    slices = []
    for _ in range(nfat):
        if magic == _FAT_MAGIC:
            if offset + 20 > len(data):
                raise ValueError("truncated fat header")
            _cputype, _subtype, file_off, file_size, _align = struct.unpack_from(
                ">IIIII", data, offset
            )
            offset += 20
        else:
            if offset + 32 > len(data):
                raise ValueError("truncated fat header")
            _cputype, _subtype, file_off, file_size, _align, _reserved = struct.unpack_from(
                ">IIQQII", data, offset
            )
            offset += 32
        end = file_off + file_size
        if file_off < 0 or end > len(data):
            raise ValueError("fat slice extends past the file")
        slices.append(data[file_off:end])
    for blob in slices:
        yield _parse_thin(blob)


@dataclass(frozen=True)
class _Image:
    arch: str
    caps: int
    filetype: int
    sections: tuple[str, ...]
    segments: tuple[str, ...]
    minoses: tuple[tuple[int, int, int], ...]
    ptrauth_objc_class_ro: bool = False


def _parse_thin(data: bytes) -> _Image:
    if len(data) < 28:
        raise ValueError("truncated Mach-O header")
    magic = struct.unpack("<I", data[:4])[0]
    if magic in (_MH_MAGIC, _MH_MAGIC_64):
        endian = "<"
        is_64 = magic == _MH_MAGIC_64
    elif magic in (_MH_CIGAM, _MH_CIGAM_64):
        endian = ">"
        is_64 = magic == _MH_CIGAM_64
    else:
        raise ValueError(f"not a Mach-O image (magic {magic:#x})")

    if is_64:
        if len(data) < 32:
            raise ValueError("truncated Mach-O header")
        cputype, cpusubtype, filetype, ncmds, sizeofcmds, _flags, _reserved = struct.unpack_from(
            endian + "IIIIIII", data, 4
        )
        command_offset = 32
    else:
        cputype, cpusubtype, filetype, ncmds, sizeofcmds, _flags = struct.unpack_from(
            endian + "IIIIII", data, 4
        )
        command_offset = 28

    sections: list[str] = []
    segments: list[str] = []
    minoses: list[tuple[int, int, int]] = []
    ptrauth_objc_class_ro = False
    for _ in range(ncmds):
        if command_offset + 8 > len(data):
            raise ValueError("truncated load command")
        cmd, cmdsize = struct.unpack_from(endian + "II", data, command_offset)
        if cmdsize < 8 or command_offset + cmdsize > len(data):
            raise ValueError("truncated load command")
        if cmd in (_LC_SEGMENT, _LC_SEGMENT_64):
            segname = _c_string(data[command_offset + 8 : command_offset + 24])
            segments.append(segname)
            if cmd == _LC_SEGMENT:
                nsects = struct.unpack_from(endian + "I", data, command_offset + 48)[0]
                section_offset = command_offset + 56
                section_size = 68
            else:
                nsects = struct.unpack_from(endian + "I", data, command_offset + 64)[0]
                section_offset = command_offset + 72
                section_size = 80
            for index in range(nsects):
                start = section_offset + index * section_size
                if start + 16 > command_offset + cmdsize:
                    raise ValueError("truncated section list")
                sectname = _c_string(data[start : start + 16])
                sections.append(sectname)
                if (
                    cmd == _LC_SEGMENT_64
                    and sectname == "__objc_data"
                    and not ptrauth_objc_class_ro
                    and start + 52 <= command_offset + cmdsize
                ):
                    _addr, sect_size, sect_off = struct.unpack_from(
                        endian + "QQI", data, start + 32
                    )
                    ptrauth_objc_class_ro = _has_ptrauth_objc_class_ro(
                        data, sect_off, sect_size, endian
                    )
        elif cmd == _LC_VERSION_MIN_IPHONEOS:
            version = struct.unpack_from(endian + "I", data, command_offset + 8)[0]
            minoses.append(_unpack_version(version))
        elif cmd == _LC_BUILD_VERSION and cmdsize >= 24:
            platform = struct.unpack_from(endian + "I", data, command_offset + 8)[0]
            if platform in (_PLATFORM_IOS, _PLATFORM_IOSSIMULATOR):
                version = struct.unpack_from(endian + "I", data, command_offset + 12)[0]
                minoses.append(_unpack_version(version))
        command_offset += cmdsize

    return _Image(
        arch=_arch_name(cputype, cpusubtype),
        caps=(cpusubtype >> 24) & 0xFF,
        filetype=filetype,
        sections=tuple(sections),
        segments=tuple(segments),
        minoses=tuple(minoses),
        ptrauth_objc_class_ro=ptrauth_objc_class_ro,
    )


def _has_ptrauth_objc_class_ro(data: bytes, offset: int, size: int, endian: str) -> bool:
    """Detect arm64e auth-rebase fixups with class_ro discriminator 0x61F8 in __objc_data."""
    end = min(offset + size, len(data))
    for pos in range(offset, end - 39, 40):
        word = struct.unpack_from(endian + "Q", data, pos + 32)[0]
        auth = (word >> 63) & 1
        bind = (word >> 62) & 1
        diversity = (word >> 32) & 0xFFFF
        addr_div = (word >> 48) & 1
        key = (word >> 49) & 3
        if auth == 1 and bind == 0 and diversity == 0x61F8 and addr_div == 1 and key == 2:
            return True
    return False


def _slice_issues(image: _Image) -> list[SliceIssue]:
    issues: list[SliceIssue] = []
    if image.arch in _32BIT_ARCHS and "__picsymbolstub5" in image.sections:
        issues.append(
            SliceIssue(
                image.arch,
                "32-bit slice linked without ld-classic (__picsymbolstub5)",
            )
        )
    if image.arch == "arm64e" and image.caps == 0x80 and _below(image.minoses, (14, 0, 0)):
        issues.append(
            SliceIssue(
                image.arch,
                "arm64e ABI 0x80 is incompatible with iOS earlier than 14.0",
            )
        )
    if (
        image.arch == "arm64e"
        and image.ptrauth_objc_class_ro
        and _below(image.minoses, (15, 4, 0))
    ):
        issues.append(
            SliceIssue(
                image.arch,
                "arm64e ObjC class_ro ptrauth is incompatible with iOS earlier than 15.4",
            )
        )
    if "__DATA_CONST" in image.segments and _below(image.minoses, (9, 0, 0)):
        issues.append(
            SliceIssue(
                image.arch,
                "__DATA_CONST segment is incompatible with iOS earlier than 9.0",
            )
        )
    return issues


def _arch_name(cputype: int, cpusubtype: int) -> str:
    subtype = cpusubtype & 0xFF
    if cputype == _CPU_TYPE_ARM:
        return _ARM_SUBTYPES.get(subtype, f"arm({subtype})")
    if cputype == _CPU_TYPE_ARM64 and subtype == 2:
        return "arm64e"
    if cputype == _CPU_TYPE_ARM64:
        return "arm64"
    return f"cpu({cputype},{subtype})"


def _below(
    minoses: tuple[tuple[int, int, int], ...],
    floor: tuple[int, int, int],
) -> bool:
    return any(version < floor for version in minoses)


def _unpack_version(packed: int) -> tuple[int, int, int]:
    return (packed >> 16) & 0xFFFF, (packed >> 8) & 0xFF, packed & 0xFF


def _c_string(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("ascii", "replace")
