"""使用临时配置验证图标、界面及可选签名，不接触用户的曲库和证书。"""

import argparse
import os
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

from PIL import Image

import build


class PackagingTests(unittest.TestCase):
    def test_icon(self):
        for size in (16, 20, 24, 32, 40, 48, 64, 128, 256):
            with self.subTest(size=size), Image.open(build.ICON) as image:
                image.size = (size, size)
                image.load()
                self.assertEqual(image.size, (size, size))
                self.assertEqual(image.convert("RGBA").getpixel((0, 0))[3], 0)

    def test_sign_and_verify(self):
        thumbprint = build.certificate_thumbprint("\u200e" + "ab " * 20)
        self.assertEqual(thumbprint, "AB" * 20)
        for bad in ("", "A" * 39, "X" * 40):
            with self.assertRaises(argparse.ArgumentTypeError):
                build.certificate_thumbprint(bad)
        with patch("subprocess.run") as run:
            build.sign_and_verify("signtool", Path("sample.exe"), thumbprint, "https://tsa.example")
        self.assertEqual(run.call_args_list, [
            call(["signtool", "sign", "/sha1", thumbprint, "/fd", "SHA256",
                  "/tr", "https://tsa.example", "/td", "SHA256", "sample.exe"], check=True),
            call(["signtool", "verify", "/pa", "/tw", "/v", "sample.exe"], check=True),
        ])

    def test_failed_verification_preserves_previous_exe(self):
        def run(cmd, **kwargs):
            if "PyInstaller" in cmd:
                staging = Path(cmd[cmd.index("--distpath") + 1])
                (staging / old.name).write_bytes(b"candidate")
            elif "verify" in cmd:
                raise subprocess.CalledProcessError(1, cmd)

        with TemporaryDirectory() as tmp:
            name, version = build.read_version()
            old = Path(tmp) / "dist" / f"{name}_v{version}.exe"
            old.parent.mkdir()
            old.write_bytes(b"previous")
            with (
                patch.object(build, "ROOT", Path(tmp)),
                patch.object(sys, "platform", "win32"),
                patch.object(sys, "argv", ["build.py", "--sign", "AB" * 20]),
                patch("shutil.which", return_value="signtool.exe"),
                patch("build.prepare_tools", return_value=Path(tmp) / "audio"),
                patch("subprocess.run", side_effect=run),
            ):
                self.assertEqual(build.main(), 1)
            self.assertEqual(old.read_bytes(), b"previous")

    @unittest.skipUnless(os.getenv("CHECK_WINDOWS_EXE"), "需要先打包 Windows EXE")
    def test_embedded_icons(self):
        import pefile  # Windows 上 PyInstaller 的依赖

        name, version = build.read_version()
        exe = build.ROOT / "dist" / f"{name}_v{version}.exe"
        ico = build.ICON.read_bytes()
        count = struct.unpack_from("<H", ico, 4)[0]
        expected = []
        for index in range(count):
            size, offset = struct.unpack_from("<II", ico, 6 + index * 16 + 8)
            expected.append(ico[offset:offset + size])
        with pefile.PE(str(exe)) as pe:
            types = {entry.id: entry.directory.entries for entry in pe.DIRECTORY_ENTRY_RESOURCE.entries}
            self.assertIn(pefile.RESOURCE_TYPE["RT_GROUP_ICON"], types)
            actual = []
            for entry in types[pefile.RESOURCE_TYPE["RT_ICON"]]:
                data = entry.directory.entries[0].data.struct
                actual.append(pe.get_data(data.OffsetToData, data.Size))
            self.assertCountEqual(actual, expected)


@unittest.skipUnless(sys.platform == "win32", "需要 Windows 桌面")
class DesktopTests(unittest.TestCase):
    def test_app(self):
        import gui_app
        import ui_theme as ui

        with (
            TemporaryDirectory() as tmp,
            patch("gui_app.get_app_dir", return_value=Path(tmp)),
            patch("app_config.get_app_dir", return_value=Path(tmp)),
            patch("gui_app.messagebox.showerror", side_effect=AssertionError),
        ):
            app = gui_app.MusicLibraryApp()
            try:
                for key in ("organize", "search", "settings"):
                    app._show_page(key)
                    app.update()
                    self.assertTrue(app.pages[key].winfo_ismapped())
                    self.assertEqual(app.nav_buttons[key].cget("fg_color"), ui.SELECTED)
                    if os.getenv("CAPTURE_UI"):
                        from PIL import ImageGrab

                        folder = build.ROOT / "build" / "screenshots"
                        folder.mkdir(parents=True, exist_ok=True)
                        ImageGrab.grab(window=app.winfo_id()).save(folder / f"{key}.png")

                app._show_page("organize")
                app.var_org_save_source.set(True)
                app._on_toggle_quick_options()
                self.assertEqual(app.ent_org_library.cget("state"), "disabled")
                self.assertEqual(app.sw_artist_folder.cget("state"), "disabled")
                self.assertEqual(app.chk_compress.cget("state"), "disabled")
                app.var_org_save_source.set(False)
                app._on_toggle_quick_options()
                self.assertEqual(app.ent_org_library.cget("state"), "normal")
                self.assertEqual(app.quick_bitrate.get(), "320 kbps")
                self.assertEqual(app.quick_bitrate.cget("state"), "disabled")
                self.assertTrue(app.chk_split_cue.get())
                self.assertIn(".ape", app.var_exts.get())
                app.chk_split_cue.toggle()
                self.assertFalse(app.sw_split_cue.get())
                app.chk_artist_folder.toggle()
                app.chk_compress.toggle()
                app.update()
                self.assertTrue(app.sw_artist_folder.get())
                self.assertIn("陈小春", app.lbl_naming_preview.cget("text"))
                self.assertTrue(app.sw_compress.get())
                self.assertEqual(app.sw_save_to_source.cget("state"), "disabled")
                for switch in (app.sw_move_source, app.sw_move_unmatched):
                    self.assertFalse(switch.get())
                    self.assertEqual(switch.cget("state"), "disabled")
                app.settings_bitrate.set("192 kbps")
                self.assertEqual(app.opt_workers.get(), str(gui_app.DEFAULT_SCRAPE_WORKERS))
                app.opt_workers.set("4")
                app._auto_save_switch_change()
                self.assertEqual(app.quick_bitrate.get(), "192 kbps")
                saved, _ = gui_app.load_or_init_config(app.cfg_path)
                self.assertTrue(saved["naming"]["artist_folder"])
                self.assertEqual(saved["organize"]["bitrate_kbps"], 192)
                self.assertEqual(saved["organize"]["scrape_workers"], 4)
                self.assertTrue(saved["organize"]["compress_audio"])
                self.assertFalse(saved["organize"]["split_cue"])
                app.sw_split_cue.toggle()
                self.assertTrue(app.chk_split_cue.get())
                self.assertFalse(saved["organize"]["move_source"])
                app.sw_compress.toggle()
                self.assertFalse(app.chk_compress.get())
                self.assertEqual(app.chk_source.cget("state"), "normal")
                app._append_log("success", "测试日志")
                for choice in ("浅色", "深色"):
                    app._on_change_theme(choice)
                    app.update()
                    self.assertEqual(app.log_box.tag_cget("success", "foreground"), ui.color(ui.GOLD))
                    self.assertEqual(app.tree_style.lookup("Treeview", "background"), ui.color(ui.PANEL))
                app._clear_log()
                app.update()
                self.assertTrue(app.log_empty.winfo_ismapped())
                self.assertTrue((Path(tmp) / "config.yaml").exists())
            finally:
                app.destroy()
