import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from gen.roothide_convert import (
    RootHideConvertError,
    convert_deb,
    convert_repo,
    firmware_includes_ios15,
    rewrite_depends,
)


def _write(path: Path, content: str | bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    path.chmod(mode)


def _build_deb(root: Path, dest: Path) -> None:
    subprocess.check_call(
        ["dpkg-deb", "-Zgzip", "--root-owner-group", "-b", str(root), str(dest)],
        stdout=subprocess.DEVNULL,
    )


def _compile_dylib(path: Path, extra_c: str = "") -> None:
    source = path.with_suffix(".c")
    source.write_text(
        extra_c + 'const char *marker = "/var/jb";\n',
        encoding="utf-8",
    )
    subprocess.check_call(
        [
            "xcrun",
            "--sdk",
            "macosx",
            "clang",
            "-arch",
            "arm64",
            "-dynamiclib",
            "-o",
            str(path),
            str(source),
            "-Wl,-rpath,/var/jb/usr/lib",
            "-Wl,-rpath,@loader_path/.jbroot/usr/lib",
        ]
    )
    path.chmod(0o755)
    source.unlink()


class FirmwareTests(unittest.TestCase):
    def test_includes_ios15_when_max_is_open(self):
        self.assertTrue(firmware_includes_ios15("firmware (>= 11.0)"))

    def test_excludes_ios15_when_max_is_below(self):
        self.assertFalse(firmware_includes_ios15("firmware (>= 10.0), firmware (<< 12.0)"))

    def test_rewrite_raises_old_minimum_and_adds_missing_minimum(self):
        self.assertEqual(
            rewrite_depends("mobilesubstrate, firmware (>= 9.0)"),
            "mobilesubstrate, firmware (>= 15.0)",
        )
        self.assertEqual(rewrite_depends("wget, curl"), "wget, curl, firmware (>= 15.0)")
        self.assertEqual(rewrite_depends(""), "firmware (>= 15.0)")
        self.assertEqual(
            rewrite_depends("firmware (>= 16.4)"),
            "firmware (>= 16.4)",
        )


class ConvertDebTests(unittest.TestCase):
    def test_converts_layout_rpaths_scripts_and_firmware(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            stage = tmp_path / "src"
            dylib = stage / "var/jb/Library/MobileSubstrate/DynamicLibraries/Demo.dylib"
            dylib.parent.mkdir(parents=True)
            _compile_dylib(dylib)
            _write(
                stage / "var/jb/Library/PreferenceLoader/Preferences/Demo/entry.plist",
                """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>icon</key>
    <string>/var/jb/Library/PreferenceLoader/Preferences/Demo/icon.png</string>
</dict>
</plist>
""",
            )
            _write(
                stage / "var/jb/usr/bin/demo.sh",
                "#!/bin/sh\nFONT_PATH=/var/jb/Library/Themes\n",
                0o755,
            )
            _write(
                stage / "DEBIAN/control",
                "Package: com.ps.demo\n"
                "Version: 1.0.0\n"
                "Architecture: iphoneos-arm64\n"
                "Depends: mobilesubstrate, firmware (>= 11.0)\n"
                "Description: Demo\n"
                "Maintainer: PoomSmart\n",
            )
            _write(
                stage / "DEBIAN/postinst",
                "#!/bin/bash\n"
                'if [[ -d "/var/jb/Library/Demo" ]]; then\n'
                "  cp -r /var/jb/Library/Demo /var/MobileAsset/Demo\n"
                "fi\n",
                0o755,
            )
            source = tmp_path / "com.ps.demo_1.0.0_iphoneos-arm64.deb"
            dest = tmp_path / "com.ps.demo_1.0.0_iphoneos-arm64e.deb"
            _build_deb(stage, source)
            convert_deb(source, dest)

            self.assertEqual(
                subprocess.check_output(
                    ["dpkg-deb", "-f", str(dest), "Architecture"], text=True
                ).strip(),
                "iphoneos-arm64e",
            )
            self.assertIn(
                "firmware (>= 15.0)",
                subprocess.check_output(
                    ["dpkg-deb", "-f", str(dest), "Depends"], text=True
                ),
            )
            extracted = tmp_path / "out"
            subprocess.check_call(["dpkg-deb", "-x", str(dest), str(extracted)])
            converted = extracted / "Library/MobileSubstrate/DynamicLibraries/Demo.dylib"
            self.assertTrue(converted.is_file())
            rpaths = subprocess.check_output(["otool", "-l", str(converted)], text=True)
            self.assertNotIn("/var/jb/usr/lib", rpaths)
            self.assertIn("@loader_path/.jbroot/usr/lib", rpaths)
            strings = subprocess.check_output(["strings", "-a", str(converted)], text=True)
            self.assertIn("/var/jb", strings)
            self.assertNotIn("/var/jb/", strings)
            plist = (
                extracted / "Library/PreferenceLoader/Preferences/Demo/entry.plist"
            ).read_text(encoding="utf-8")
            self.assertIn("/Library/PreferenceLoader/Preferences/Demo/icon.png", plist)
            script = (extracted / "usr/bin/demo.sh").read_text(encoding="utf-8")
            self.assertIn("FONT_PATH=/Library/Themes", script)
            control_dir = tmp_path / "control"
            subprocess.check_call(["dpkg-deb", "-e", str(dest), str(control_dir)])
            postinst = (control_dir / "postinst").read_text(encoding="utf-8")
            self.assertIn("/rootfs/var/MobileAsset/Demo", postinst)
            self.assertNotIn("/var/jb/", postinst)

    def test_fails_when_binary_keeps_full_var_jb_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            stage = tmp_path / "src"
            dylib = stage / "var/jb/Library/MobileSubstrate/DynamicLibraries/Bad.dylib"
            dylib.parent.mkdir(parents=True)
            _compile_dylib(dylib, extra_c='const char *hosts = "/var/jb/etc/hosts";\n')
            _write(
                stage / "DEBIAN/control",
                "Package: com.ps.bad\n"
                "Version: 1.0.0\n"
                "Architecture: iphoneos-arm64\n"
                "Depends: firmware (>= 15.0)\n"
                "Description: Bad\n"
                "Maintainer: PoomSmart\n",
            )
            source = tmp_path / "com.ps.bad_1.0.0_iphoneos-arm64.deb"
            dest = tmp_path / "com.ps.bad_1.0.0_iphoneos-arm64e.deb"
            _build_deb(stage, source)
            with self.assertRaisesRegex(RootHideConvertError, "leftover /var/jb path"):
                convert_deb(source, dest)
            self.assertFalse(dest.exists())


class ConvertRepoTests(unittest.TestCase):
    def test_skips_out_of_scope_and_converts_latest_in_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            debs = repo / "debs"
            debs.mkdir()

            def make(package, version, arch, depends, name):
                stage = repo / f"stage-{name}"
                _write(
                    stage / "DEBIAN/control",
                    f"Package: {package}\n"
                    f"Version: {version}\n"
                    f"Architecture: {arch}\n"
                    f"Depends: {depends}\n"
                    "Description: Demo\n"
                    "Maintainer: PoomSmart\n",
                )
                _write(stage / "var/jb/usr/share/demo.txt", "ok\n")
                dest = debs / f"{package}_{version}_{arch}.deb"
                _build_deb(stage, dest)
                return dest

            make(
                "com.ps.old",
                "1.0.0",
                "iphoneos-arm64",
                "firmware (>= 10.0), firmware (<< 12.0)",
                "old",
            )
            make(
                "com.ps.keep",
                "1.0.0",
                "iphoneos-arm64",
                "firmware (>= 11.0)",
                "keep-old",
            )
            latest = make(
                "com.ps.keep",
                "1.1.0",
                "iphoneos-arm64",
                "firmware (>= 11.0)",
                "keep-new",
            )
            written = convert_repo(repo)
            names = sorted(path.name for path in written)
            self.assertEqual(names, ["com.ps.keep_1.1.0_iphoneos-arm64e.deb"])
            self.assertFalse((debs / "com.ps.old_1.0.0_iphoneos-arm64e.deb").exists())
            self.assertFalse((debs / "com.ps.keep_1.0.0_iphoneos-arm64e.deb").exists())
            converted = debs / "com.ps.keep_1.1.0_iphoneos-arm64e.deb"
            self.assertTrue(converted.exists())
            newer = converted.stat().st_mtime + 5
            os.utime(latest, (newer, newer))
            written_again = convert_repo(repo)
            self.assertEqual(written_again, [])
            written_refresh = convert_repo(repo, refresh=True)
            self.assertEqual(
                [path.name for path in written_refresh],
                ["com.ps.keep_1.1.0_iphoneos-arm64e.deb"],
            )


if __name__ == "__main__":
    unittest.main()
