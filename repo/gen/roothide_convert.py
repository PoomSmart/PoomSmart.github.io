"""Convert latest in-scope rootless debs into RootHide iphoneos-arm64e packages."""

from __future__ import annotations

import gzip
import lzma
import os
import plistlib
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from .deb_index import version_compare

_FIRMWARE = re.compile(
    r"firmware\s*\(\s*(>=|>>|<=|<<|=)\s*([^)\s]+)\s*\)",
    re.IGNORECASE,
)
_MACHO_MAGICS = {
    b"\xcf\xfa\xed\xfe",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xfe\xed\xfa\xce",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"\xca\xfe\xba\xbf",
    b"\xbf\xba\xfe\xca",
}
_MH_EXECUTE = 0x2
_REQUIRED_TOOLS = ("dpkg-deb", "dpkg", "otool", "install_name_tool", "ldid", "strings")
_ROOTHIDE_ENTITLEMENTS = {
    "platform-application": True,
    "com.apple.private.security.no-sandbox": True,
    "com.apple.private.security.storage.AppBundles": True,
    "com.apple.private.security.storage.AppDataContainers": True,
}
_SCRIPT_NAMES = frozenset({"preinst", "prerm", "postinst", "postrm", "extrainst_"})
_ROOTFS_PREFIXES = (
    "/Applications/",
    "/Library/",
    "/private/",
    "/System/",
    "/sbin/",
    "/bin/",
    "/etc/",
    "/lib/",
    "/usr/",
    "/var/",
)


class RootHideConvertError(RuntimeError):
    pass


def convert_repo(repo_dir: Path | None = None, refresh: bool = False) -> list[Path]:
    """Convert RootHide twins for latest in-scope rootless debs.

    By default, convert only when the matching RootHide deb is missing.
    Pass refresh=True to also reconvert when the twin is stale.
    """
    repo_dir = Path(repo_dir) if repo_dir is not None else Path(__file__).resolve().parents[1]
    _require_tools()
    debs_dir = repo_dir / "debs"
    if not debs_dir.is_dir():
        raise RootHideConvertError(f"debs directory not found at {debs_dir}")

    latest = _latest_rootless(debs_dir)
    written: list[Path] = []
    errors: list[str] = []
    for package, (version, source) in sorted(latest.items()):
        control = _deb_control(source)
        if not firmware_includes_ios15(control.get("Depends", "")):
            continue
        dest = _roothide_path(source)
        if not _needs_convert(source, dest, version, refresh=refresh):
            continue
        try:
            convert_deb(source, dest)
        except Exception as error:
            errors.append(f"{package} {version}: {error}")
            if dest.exists():
                dest.unlink()
            continue
        written.append(dest)
        print(f"Converted {source.name} -> {dest.name}")
    if errors:
        raise RootHideConvertError(
            "RootHide conversion failed:\n" + "\n".join(errors)
        )
    return written


def convert_deb(source: Path, dest: Path) -> None:
    """Convert one rootless deb into a RootHide deb at dest."""
    source = Path(source)
    dest = Path(dest)
    with tempfile.TemporaryDirectory(prefix="roothide-convert-") as tmp:
        stage = Path(tmp) / "stage"
        _run(["dpkg-deb", "-R", str(source), str(stage)])
        control_path = stage / "DEBIAN" / "control"
        control_text = control_path.read_text(encoding="utf-8")
        fields = _parse_control(control_text)
        if fields.get("Architecture") != "iphoneos-arm64":
            raise RootHideConvertError(
                f"{source.name} is {fields.get('Architecture')}, not iphoneos-arm64"
            )
        _relocate_payload(stage)
        _rewrite_tree(stage)
        control_path.write_text(_rewrite_control(control_text), encoding="utf-8")
        leftovers = _leftover_var_jb_paths(stage)
        if leftovers:
            raise RootHideConvertError(
                "leftover /var/jb path after conversion:\n" + "\n".join(leftovers)
            )
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_deb = Path(tmp) / dest.name
        _pack_lzma_deb(stage, tmp_deb)
        shutil.move(str(tmp_deb), dest)


def firmware_includes_ios15(depends: str) -> bool:
    """Return True when the Depends firmware range still includes iOS 15."""
    max_excl: list[str] = []
    max_incl: list[str] = []
    for op, version in _FIRMWARE.findall(depends or ""):
        if op == "<<":
            max_excl.append(version)
        elif op in {"<=", "="}:
            max_incl.append(version)
    for version in max_excl:
        if version_compare("15.0", version) >= 0:
            return False
    for version in max_incl:
        if version_compare("15.0", version) > 0:
            return False
    return True


def rewrite_depends(depends: str) -> str:
    """Keep Depends, raise firmware mins below 15, and add a 15.0 min if missing."""
    depends = depends or ""

    def replace(match: re.Match[str]) -> str:
        op, version = match.group(1), match.group(2)
        if op in {">=", ">>", "="} and version_compare(version, "15.0") < 0:
            return f"firmware (>= 15.0)"
        return match.group(0)

    rewritten = _FIRMWARE.sub(replace, depends)
    has_min = any(op in {">=", ">>", "="} for op, _ in _FIRMWARE.findall(rewritten))
    if not has_min:
        rewritten = (
            f"{rewritten}, firmware (>= 15.0)" if rewritten.strip() else "firmware (>= 15.0)"
        )
    return rewritten


def _require_tools() -> None:
    missing = [tool for tool in _REQUIRED_TOOLS if shutil.which(tool) is None]
    if missing:
        raise RootHideConvertError(
            "missing RootHide conversion tools: " + ", ".join(missing)
        )


def _latest_rootless(debs_dir: Path) -> dict[str, tuple[str, Path]]:
    latest: dict[str, tuple[str, Path]] = {}
    for path in debs_dir.rglob("*_iphoneos-arm64.deb"):
        fields = _deb_control(path)
        package = fields.get("Package", "")
        version = fields.get("Version", "")
        if not package or not version:
            raise RootHideConvertError(f"{path} is missing Package or Version")
        current = latest.get(package)
        if current is None or version_compare(version, current[0]) > 0:
            latest[package] = (version, path)
    return latest


def _deb_control(path: Path) -> dict[str, str]:
    output = _run(["dpkg-deb", "-f", str(path)], capture=True)
    return _parse_control(output)


def _parse_control(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    current = ""
    for line in text.splitlines():
        if not line:
            continue
        if line[0] in " \t" and current:
            fields[current] += "\n" + line
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        current = key
        fields[key] = value.strip()
    return fields


def _rewrite_control(text: str) -> str:
    lines: list[str] = []
    has_depends = False
    for line in text.splitlines():
        if line.startswith("Architecture:"):
            lines.append("Architecture: iphoneos-arm64e")
        elif line.startswith("Depends:"):
            has_depends = True
            depends = line.split(":", 1)[1].strip()
            lines.append("Depends: " + rewrite_depends(depends))
        else:
            lines.append(line)
    if not has_depends:
        lines.append("Depends: " + rewrite_depends(""))
    return "\n".join(lines) + "\n"


def _roothide_path(source: Path) -> Path:
    name = source.name
    if not name.endswith("_iphoneos-arm64.deb"):
        raise RootHideConvertError(f"unexpected rootless deb name: {name}")
    return source.with_name(name[: -len("_iphoneos-arm64.deb")] + "_iphoneos-arm64e.deb")


def _needs_convert(
    source: Path, dest: Path, version: str, refresh: bool = False
) -> bool:
    if not dest.exists():
        return True
    if not refresh:
        return False
    dest_fields = _deb_control(dest)
    dest_version = dest_fields.get("Version", "")
    if version_compare(dest_version, version) < 0:
        return True
    return source.stat().st_mtime > dest.stat().st_mtime


def _relocate_payload(stage: Path) -> None:
    jb = stage / "var" / "jb"
    relocated: set[str] = set()
    if jb.is_dir():
        for child in list(jb.iterdir()):
            target = stage / child.name
            if target.exists():
                raise RootHideConvertError(
                    f"cannot relocate {child.name}: already exists at package root"
                )
            shutil.move(str(child), str(target))
            relocated.add(child.name)
        _remove_empty(jb)
        _remove_empty(stage / "var")
    leftovers = [
        path
        for path in stage.iterdir()
        if path.name not in {"DEBIAN", "rootfs"} and path.name not in relocated
    ]
    if leftovers:
        rootfs = stage / "rootfs"
        rootfs.mkdir(exist_ok=True)
        for path in leftovers:
            shutil.move(str(path), str(rootfs / path.name))


def _remove_empty(path: Path) -> None:
    if path.is_dir() and not any(path.iterdir()):
        path.rmdir()


def _rewrite_tree(stage: Path) -> None:
    for path in sorted(stage.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        if path.parent.name == "DEBIAN" or path.name in _SCRIPT_NAMES:
            if path.name != "control":
                _rewrite_maintainer_script(path)
            continue
        if _is_macho(path):
            _rewrite_macho(path)
            continue
        if path.suffix == ".plist" or _is_plist(path):
            _rewrite_plist(path)
            continue
        if _is_text(path):
            _rewrite_text_file(path, jbroot_only=True)


def _rewrite_macho(path: Path) -> None:
    rpaths = list(dict.fromkeys(_macho_rpaths(path)))
    loads = list(dict.fromkeys(_macho_loads(path)))
    existing = set(rpaths)
    for rpath in rpaths:
        if rpath.startswith("/var/jb/"):
            new = "@loader_path/.jbroot/" + rpath[len("/var/jb/") :]
            if new in existing:
                _install_name_tool(["-delete_rpath", rpath, str(path)])
            else:
                _install_name_tool(["-rpath", rpath, new, str(path)])
                existing.add(new)
            existing.discard(rpath)
    for load in loads:
        if load.startswith("/var/jb/"):
            new = "@loader_path/.jbroot/" + load[len("/var/jb/") :]
            _install_name_tool(["-change", load, new, str(path)])
    _resign(path)


def _resign(path: Path) -> None:
    if _macho_filetype(path) == _MH_EXECUTE:
        entitlements = _merged_entitlements(path)
        with tempfile.NamedTemporaryFile("wb", suffix=".plist", delete=False) as handle:
            plistlib.dump(entitlements, handle)
            entitlements_path = handle.name
        try:
            _run(["ldid", f"-S{entitlements_path}", str(path)])
        finally:
            os.unlink(entitlements_path)
        return
    _run(["ldid", "-S", str(path)])


def _merged_entitlements(path: Path) -> dict:
    current: dict = {}
    try:
        output = subprocess.check_output(
            ["ldid", "-e", str(path)], stderr=subprocess.DEVNULL
        )
        if output.strip():
            loaded = plistlib.loads(output)
            if isinstance(loaded, dict):
                current = loaded
    except (subprocess.CalledProcessError, plistlib.InvalidFileException):
        current = {}
    merged = dict(current)
    merged.update(_ROOTHIDE_ENTITLEMENTS)
    return merged


def _rewrite_maintainer_script(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    text = text.replace("iphoneos-arm64", "iphoneos-arm64e")
    text = text.replace("/var/jb/", "/-var/jb/-")
    text = text.replace("/var/jb", "/-var/jb-")
    for prefix in _ROOTFS_PREFIXES:
        text = text.replace(f" {prefix}", f" /rootfs{prefix}")
        text = text.replace(f'"{prefix}', f'"/rootfs{prefix}')
    text = text.replace('DIR="/Library/', 'DIR="/rootfs/Library/')
    text = re.sub(r"^#!\s*/rootfs/", "#! /", text, count=1, flags=re.MULTILINE)
    text = text.replace("/-var/jb/-", "/")
    text = text.replace("/-var/jb-", "/var/jb")
    text = _rewrite_jb_text(text)
    path.write_text(text, encoding="utf-8")
    mode = path.stat().st_mode
    path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _rewrite_plist(path: Path) -> None:
    data = path.read_bytes()
    try:
        parsed = plistlib.loads(data)
    except plistlib.InvalidFileException:
        if _is_text(path):
            _rewrite_text_file(path, jbroot_only=True)
        return
    rewritten = _rewrite_plist_value(parsed)
    fmt = plistlib.FMT_BINARY if data.startswith(b"bplist") else plistlib.FMT_XML
    path.write_bytes(plistlib.dumps(rewritten, fmt=fmt))


def _rewrite_plist_value(value):
    if isinstance(value, str):
        return _rewrite_jb_text(value)
    if isinstance(value, list):
        return [_rewrite_plist_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _rewrite_plist_value(item) for key, item in value.items()}
    return value


def _rewrite_text_file(path: Path, jbroot_only: bool) -> None:
    del jbroot_only
    text = path.read_text(encoding="utf-8")
    path.write_text(_rewrite_jb_text(text), encoding="utf-8")


def _rewrite_jb_text(text: str) -> str:
    return text.replace("/var/jb/", "/").replace("/var/jb$", "$")


def _leftover_var_jb_paths(stage: Path) -> list[str]:
    leftovers: list[str] = []
    for path in sorted(stage.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(stage).as_posix()
        if _is_macho(path):
            output = _run(["strings", "-a", str(path)], capture=True)
            hits = sorted({line for line in output.splitlines() if "/var/jb/" in line})
            leftovers.extend(f"{relative}: {hit}" for hit in hits)
            continue
        if path.suffix == ".plist" or _is_plist(path):
            blob = path.read_bytes()
            try:
                parsed = plistlib.loads(blob)
                text = _plist_strings(parsed)
            except plistlib.InvalidFileException:
                text = blob.decode("utf-8", "replace")
            if "/var/jb/" in text or "/var/jb$" in text:
                leftovers.append(relative)
            continue
        data = path.read_bytes()
        if b"/var/jb/" in data or b"/var/jb$" in data:
            leftovers.append(relative)
    return leftovers


def _plist_strings(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_plist_strings(item) for item in value)
    if isinstance(value, dict):
        return "\n".join(_plist_strings(item) for item in value.values())
    return ""


def _is_macho(path: Path) -> bool:
    try:
        magic = path.read_bytes()[:4]
    except OSError:
        return False
    return magic in _MACHO_MAGICS


def _is_plist(path: Path) -> bool:
    try:
        start = path.read_bytes()[:8]
    except OSError:
        return False
    return start.startswith(b"bplist") or start.startswith(b"<?xml")


def _is_text(path: Path) -> bool:
    try:
        data = path.read_bytes()[:1024]
    except OSError:
        return False
    if b"\x00" in data:
        return False
    try:
        path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _macho_rpaths(path: Path) -> list[str]:
    output = _run(["otool", "-l", str(path)], capture=True)
    rpaths: list[str] = []
    lines = output.splitlines()
    for index, line in enumerate(lines):
        if "cmd LC_RPATH" not in line:
            continue
        for follow in lines[index : index + 4]:
            if "path " in follow:
                rpaths.append(follow.split("path ", 1)[1].split(" (offset")[0].strip())
                break
    return rpaths


def _macho_loads(path: Path) -> list[str]:
    output = _run(["otool", "-L", str(path)], capture=True)
    loads: list[str] = []
    for line in output.splitlines()[1:]:
        stripped = line.strip()
        if not stripped:
            continue
        loads.append(stripped.split(" ", 1)[0])
    return loads


def _macho_filetype(path: Path) -> int:
    header = path.read_bytes()[:16]
    magic = header[:4]
    if magic in {b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca", b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca"}:
        # Use the first slice's filetype via otool.
        output = _run(["otool", "-hv", str(path)], capture=True)
        if "EXECUTE" in output:
            return _MH_EXECUTE
        return 0
    if magic in {b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe"}:
        return int.from_bytes(header[12:16], "little")
    if magic in {b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce"}:
        return int.from_bytes(header[12:16], "big")
    return 0


def _install_name_tool(args: list[str]) -> None:
    command = ["install_name_tool", *args]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode == 0:
        return
    binary = args[-1]
    _run(["ldid", "-s", binary])
    _run(command)


def _pack_lzma_deb(stage: Path, dest: Path) -> None:
    """Build a deb with data.tar.lzma, matching the rest of this repo.

    Current dpkg-deb cannot write lzma, so pack with gzip and recompress data.tar.
    """
    with tempfile.TemporaryDirectory(prefix="roothide-pack-") as tmp:
        gzip_deb = Path(tmp) / "pkg.deb"
        _run(
            [
                "dpkg-deb",
                "-Zgzip",
                "--root-owner-group",
                "-b",
                str(stage),
                str(gzip_deb),
            ]
        )
        unpacked = Path(tmp) / "ar"
        unpacked.mkdir()
        _run(["ar", "x", str(gzip_deb.resolve())], cwd=unpacked)
        data_gz = unpacked / "data.tar.gz"
        if not data_gz.exists():
            raise RootHideConvertError("packed deb is missing data.tar.gz")
        data_tar = gzip.decompress(data_gz.read_bytes())
        (unpacked / "data.tar.lzma").write_bytes(
            lzma.compress(data_tar, format=lzma.FORMAT_ALONE)
        )
        data_gz.unlink()
        if dest.exists():
            dest.unlink()
        _run(
            [
                "ar",
                "rcsS",
                str(dest.resolve()),
                "debian-binary",
                "control.tar.gz",
                "data.tar.lzma",
            ],
            cwd=unpacked,
        )


def _run(command: list[str], capture: bool = False, cwd: Path | None = None) -> str:
    result = subprocess.run(
        command, capture_output=True, text=True, cwd=cwd
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RootHideConvertError(
            f"{' '.join(command)} failed" + (f": {detail}" if detail else "")
        )
    return result.stdout if capture else ""
