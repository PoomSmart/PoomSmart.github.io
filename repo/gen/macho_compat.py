"""Reject newest debs whose Mach-O slices cannot run on the iOS version they claim."""

import bz2
import gzip
import io
import lzma
import os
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
    workers = os.cpu_count() or 1
    with ThreadPoolExecutor(max_workers=workers) as executor:
        grouped = executor.map(partial(_record_hits, repo_dir=repo_dir), latest)
        hits = [line for lines in grouped for line in lines]
    if hits:
        raise MachOCompatError(
            "The following binaries are incompatible with the iOS version they claim:\n"
            + "\n".join(hits)
        )


def _record_hits(record, repo_dir: Path) -> list[str]:
    filename = record.fields.get("Filename", "")
    deb_path = _resolve_deb(filename, repo_dir)
    try:
        found = issues_in_deb(deb_path)
    except (OSError, ValueError, tarfile.TarError, lzma.LZMAError) as error:
        raise MachOCompatError(f"{filename or deb_path}: {error}") from error
    return [
        f"  {record.package} {record.version} {filename} {member} "
        f"{issue.arch}: {issue.rule}"
        for member, issue in found
    ]


def issues_in_deb(path: Path) -> list[tuple[str, SliceIssue]]:
    """Return ``(tar member, issue)`` for every incompatible slice in a deb."""
    payload = _data_tar_bytes(path)
    found: list[tuple[str, SliceIssue]] = []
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
    sections: tuple[str, ...]
    segments: tuple[str, ...]
    minoses: tuple[tuple[int, int, int], ...]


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
        cputype, cpusubtype, _filetype, ncmds, sizeofcmds, _flags, _reserved = struct.unpack_from(
            endian + "IIIIIII", data, 4
        )
        command_offset = 32
    else:
        cputype, cpusubtype, _filetype, ncmds, sizeofcmds, _flags = struct.unpack_from(
            endian + "IIIIII", data, 4
        )
        command_offset = 28

    sections: list[str] = []
    segments: list[str] = []
    minoses: list[tuple[int, int, int]] = []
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
                sections.append(_c_string(data[start : start + 16]))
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
        sections=tuple(sections),
        segments=tuple(segments),
        minoses=tuple(minoses),
    )


def _slice_issues(image: _Image) -> list[SliceIssue]:
    issues: list[SliceIssue] = []
    if image.arch in _32BIT_ARCHS and "__picsymbolstub5" in image.sections:
        issues.append(
            SliceIssue(
                image.arch,
                "32-bit slice linked without ld-classic (__picsymbolstub5)",
            )
        )
    if image.arch == "arm64e" and image.caps == 0x80 and _below(image.minoses, 14):
        issues.append(
            SliceIssue(
                image.arch,
                "arm64e ABI 0x80 is incompatible with iOS earlier than 14.0",
            )
        )
    if "__DATA_CONST" in image.segments and _below(image.minoses, 9):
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


def _below(minoses: tuple[tuple[int, int, int], ...], major: int) -> bool:
    return any(version < (major, 0, 0) for version in minoses)


def _unpack_version(packed: int) -> tuple[int, int, int]:
    return (packed >> 16) & 0xFFFF, (packed >> 8) & 0xFF, packed & 0xFF


def _c_string(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("ascii", "replace")
