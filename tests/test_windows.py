"""使用临时配置验证图标、界面及可选签名，不接触用户的曲库和证书。"""

import argparse
import csv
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


@unittest.skipUnless(sys.platform == "win32" or os.getenv("DISPLAY"), "需要桌面环境")
class DesktopTests(unittest.TestCase):
    def test_app(self):
        import gui_app
        import ui_theme as ui

        with (
            TemporaryDirectory() as tmp,
            patch("gui_app.get_app_dir", return_value=Path(tmp)),
            patch("app_config.get_app_dir", return_value=Path(tmp)),
            patch("gui_app.messagebox.showerror", side_effect=AssertionError),
            patch("qq_credentials.using_environment", return_value=False),
            patch("qq_credentials.load_credentials", return_value=None),
            patch("qq_credentials.store_credentials", side_effect=AssertionError),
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

                prefs = app.preferences
                size = app.winfo_geometry().split("+")[0]
                for group, button in app.sub_buttons.items():
                    button.invoke()
                    app.update()
                    self.assertEqual(app.current_page, "settings")
                    self.assertEqual(prefs.group, group)
                    self.assertEqual(app.winfo_geometry().split("+")[0], size)
                    self.assertEqual(button.cget("fg_color"), ui.SELECTED)
                self._check_qq_settings(app, size)
                app._show_page("organize")
                quick = app.quick_checks
                quick["save_to_source_dir"].toggle()
                self.assertEqual(app.ent_org_library.cget("state"), "disabled")
                self.assertEqual(prefs._mode_buttons["artist"].cget("state"), "disabled")
                self.assertEqual(quick["compress_audio"].cget("state"), "disabled")
                quick["save_to_source_dir"].toggle()
                self.assertEqual(app.ent_org_library.cget("state"), "normal")
                self.assertEqual(prefs.v["bitrate_kbps"].get(), "320 kbps")
                self.assertEqual(prefs._controls["bitrate_kbps"].cget("state"), "disabled")
                self.assertTrue(quick["split_cue"].get())
                self.assertIn(".ape", prefs.v["supported_extensions"].get())
                quick["split_cue"].toggle()
                self.assertFalse(prefs.v["split_cue"].get())
                app.shortcuts["archive"].invoke()
                prefs._mode_buttons["artist"].invoke()
                self.assertTrue(prefs.dirty)
                self.assertEqual(prefs.to_config()["naming"]["archive_mode"], "artist")
                self.assertTrue(prefs.preview_tree.get_children())
                app._show_page("organize")
                quick["compress_audio"].toggle()
                app.update()
                self.assertTrue(prefs.v["compress_audio"].get())
                self.assertEqual(prefs._controls["save_to_source_dir"].cget("state"), "disabled")
                for key in ("move_source", "move_unmatched"):
                    self.assertFalse(prefs.v[key].get())
                    self.assertEqual(prefs._controls[key].cget("state"), "disabled")
                prefs.v["bitrate_kbps"].set("192 kbps")
                from app_config import DEFAULT_SCRAPE_WORKERS
                self.assertEqual(prefs.v["scrape_workers"].get(), str(DEFAULT_SCRAPE_WORKERS))
                prefs.v["audio_workers"].set("8")
                prefs.v["parallel_sources"].set(False)
                with patch("app_config.os.cpu_count", return_value=16):
                    prefs.recommend.invoke()
                self.assertEqual(prefs.v["scrape_workers"].get(), "32")
                self.assertTrue(prefs.v["parallel_sources"].get())
                self.assertEqual(prefs.v["audio_workers"].get(), "自动")
                prefs.v["audio_workers"].set("12")
                prefs.v["parallel_sources"].set(False)
                prefs.v["scrape_workers"].set("4")
                saved, _ = gui_app.load_or_init_config(app.cfg_path)
                self.assertFalse(saved["naming"]["artist_folder"])
                self.assertTrue(prefs.save())
                self.assertFalse(prefs.dirty)
                self.assertIn("192 kbps", app.shortcuts["audio"].cget("text"))
                saved, _ = gui_app.load_or_init_config(app.cfg_path)
                self.assertTrue(saved["naming"]["artist_folder"])
                self.assertEqual(saved["organize"]["bitrate_kbps"], 192)
                self.assertEqual(saved["organize"]["scrape_workers"], 4)
                self.assertEqual(saved["organize"]["audio_workers"], 12)
                self.assertFalse(saved["organize"]["parallel_sources"])
                self.assertTrue(saved["organize"]["compress_audio"])
                self.assertFalse(saved["organize"]["split_cue"])
                self.assertFalse(saved["organize"]["move_source"])
                app._open_settings("archive", "naming")
                prefs._mode_buttons["smart"].invoke()
                prefs.v["upgrade_mode"].set("自动升级")
                prefs.v["artist_threshold"].set("1")
                with patch("preferences.messagebox.showerror") as error:
                    self.assertFalse(prefs.save())
                    error.assert_called_once()
                prefs.v["artist_threshold"].set("6")
                self.assertEqual(prefs.to_config()["naming"]["upgrade_mode"], "auto")
                prefs.v["upgrade_mode"].set("手动升级")
                prefs.simulate.invoke()
                app.update()
                self.assertTrue(prefs.sim_upgrade.winfo_ismapped())
                prefs.sim_upgrade.invoke()
                app.update()
                self.assertFalse(prefs.sim_upgrade.winfo_ismapped())
                prefs.revert()
                self.assertEqual(prefs.v["archive_mode"].get(), "artist")
                self.assertFalse(prefs.dirty)
                prefs._controls["split_cue"].toggle()
                prefs._controls["compress_audio"].toggle()
                self.assertTrue(prefs.save())
                self.assertTrue(quick["split_cue"].get())
                self.assertFalse(quick["compress_audio"].get())
                self.assertEqual(quick["save_to_source_dir"].cget("state"), "normal")
                prefs.sources._move(0, 1)
                self.assertTrue(prefs.dirty)
                self.assertTrue(prefs.save())
                saved, _ = gui_app.load_or_init_config(app.cfg_path)
                self.assertEqual(saved["organize"]["scrape_sources"][0]["kind"], "kg")
                prefs.v["pattern"].set("{title}")
                with patch("gui_app.os.replace", side_effect=PermissionError("read only")), \
                        patch("preferences.messagebox.showerror") as error:
                    self.assertFalse(prefs.save())
                    error.assert_called_once()
                self.assertTrue(prefs.dirty)
                self.assertEqual(gui_app.load_or_init_config(app.cfg_path)[0], saved)
                prefs.revert()
                app._show_page("organize")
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
                self._check_queue(app)
                self._check_issues(app, Path(tmp))
            finally:
                app._search_request.set()
                for timer in app.tk.call("after", "info"):
                    app.tk.call("after", "cancel", timer)
                app.destroy()

    def _check_qq_settings(self, app, size):
        prefs = app.preferences
        app._open_settings("scrape", "sources")
        prefs.sources.qq_link.invoke()
        app.update()
        self.assertEqual(prefs.opened["scrape"], "qq")
        self.assertEqual(app.winfo_geometry().split("+")[0], size)
        self.assertTrue(prefs._qq_entries[1].cget("show"))
        self.assertFalse(prefs.qq_switch.get())
        vault = [None]
        with (patch("qq_credentials.load_credentials", side_effect=lambda: vault[0]),
              patch("qq_credentials.store_credentials", side_effect=lambda value: vault.__setitem__(0, value)),
              patch("preferences.messagebox.showerror") as error):
            prefs.qq_switch.toggle()
            self.assertFalse(prefs.save())
            self.assertIsNone(vault[0])
            prefs.qq_app_id.set("20000001")
            prefs.qq_app_key.set("synthetic-test-value")
            self.assertFalse(prefs.save())
            prefs.qq_client_ip.set("1.2.3.4")
            previous_sources = prefs.sources.get_sources()
            prefs.qq_preset.invoke()
            self.assertEqual([s["key"] for s in prefs.sources.get_sources()][:5], ["qq", "ne", "kg", "lr", "it"])
            self.assertTrue(prefs.v["parallel_sources"].get())
            self.assertTrue(prefs.save())
            self.assertEqual(prefs.to_config()["organize"]["scrape_sources"][0]["kind"], "qq")
            # 后续的手动交换顺序测试沿用预设之前的来源顺序。
            prefs.sources.set_sources(previous_sources)
            prefs.changed()
            self.assertTrue(prefs.save())
            first = vault[0]
            self.assertEqual(first.app_key, "synthetic-test-value")
            self.assertEqual(prefs.qq_app_key.get(), "")
            for private in (first.app_key, first.app_id, first.device_id, first.client_ip):
                self.assertNotIn(private, app.cfg_path.read_text(encoding="utf-8"))
                self.assertNotIn(private, repr(prefs.to_config()))
            prefs.qq_client_ip.set("1.2.3.5")
            self.assertTrue(prefs.save())
            self.assertEqual(vault[0].device_id, first.device_id)
            self.assertEqual(vault[0].app_key, first.app_key)
            self.assertEqual(vault[0].client_ip, "1.2.3.5")
            prefs.qq_app_id.set("20000002")
            self.assertFalse(prefs.save())
            self.assertEqual(vault[0].app_id, first.app_id)
            prefs.revert()
            prefs.qq_app_key.set("synthetic-new-value")
            app._commit_quick(app.cfg, ["recursive_scan"])
            self.assertEqual(prefs.qq_app_key.get(), "synthetic-new-value")
            self.assertEqual(vault[0].app_key, first.app_key)
            with patch("gui_app.os.replace", side_effect=PermissionError("read only")):
                self.assertFalse(prefs.save())
            self.assertEqual(vault[0].app_key, first.app_key)
            self.assertNotIn("synthetic", repr(error.call_args_list))
            self.assertTrue(prefs.save())
            self.assertEqual(vault[0].app_key, "synthetic-new-value")
            prefs.qq_clear.invoke()
            self.assertFalse(prefs.qq_switch.get())
            self.assertIsNotNone(vault[0])
            prefs.revert()
            self.assertTrue(prefs.qq_switch.get())
            self.assertEqual(prefs.qq_app_key.get(), "")
            prefs.qq_clear.invoke()
            self.assertTrue(prefs.save())
            self.assertIsNone(vault[0])
            self.assertFalse(prefs.qq_switch.get())
        editor = prefs.sources
        editor._edit()
        self.assertNotIn("QQ音乐", editor._kind.cget("values"))
        editor._cancel()
        editor._edit(next(i for i, s in enumerate(editor.get_sources()) if s["kind"] == "qq"))
        self.assertEqual(editor._url.cget("state"), "disabled")
        editor._finish()
        self.assertFalse(editor.editing)
        prefs.revert()

    def _check_queue(self, app):
        app._set_running_state(True)
        lines = [f"本地核实 {i}" for i in range(300)]
        app.ui_queue.put(("queue", lines))
        for i, line in enumerate(lines, 1):
            app.ui_queue.put(("log", ("info", line)))
            app.ui_queue.put(("progress", (i, len(lines), line)))
        app.ui_queue.put(("log", ("success", "结束")))
        app.ui_queue.put(("done", {"total": len(lines), "skipped": len(lines)}))
        with patch.object(app, "after"):
            with (patch.object(app.log_box, "insert", wraps=app.log_box.insert) as insert,
                  patch.object(app.progress_bar, "set", wraps=app.progress_bar.set) as progress):
                app._poll_ui_queue()
                insert.assert_called_once()
                progress.assert_called_once()
                self.assertTrue(app.is_running)
            while not app.ui_queue.empty():
                app._poll_ui_queue()
            self.assertEqual(app.log_box.get("1.0", "end-1c").splitlines(), lines + ["结束"])
            self.assertIn("success", app.log_box.tag_names("301.0"))
            self.assertFalse(app.is_running)
            self.assertEqual(app.lbl_percent.cget("text"), "100%")
            app.queue_tab.invoke()
            self.assertIn(lines[-1], app.queue_box.get("1.0", "end"))
            self.assertEqual(len(app.queue_box.get("1.0", "end-1c").splitlines()), 100)
            app._render_queue(-1)
            self.assertIn(lines[101], app.queue_box.get("1.0", "end"))
            self.assertNotIn(lines[-1], app.queue_box.get("1.0", "end"))

            app._set_running_state(True)
            app._stop_organize()
            app.ui_queue.put(("progress", (1, 4, "已处理")))
            app.ui_queue.put(("done", {"total": 4, "stopped": True}))
            app._poll_ui_queue()
            self.assertFalse(app.is_running)
            self.assertEqual(app.lbl_percent.cget("text"), "25%")
            self.assertEqual(app.lbl_progress.cget("text"), "整理已停止")

    def _check_issues(self, app, root):
        app.stop_event.clear()
        app._set_running_state(True)
        database = app.cfg["paths"]["database"]
        path = root / "未匹配 (2).mp3"
        path.write_bytes(b"sample")
        issues = [
            {"orig": "未匹配.mp3", "status": "未命中", "reason": "未找到匹配结果", "path": str(path)},
            {"orig": "=1+1.mp3", "status": "网络异常", "reason": "超时, 请重试", "path": str(root / "=1+1.mp3")},
        ]
        with patch.object(app, "after"):
            for n in (1234, 1235):
                app.ui_queue.put(("library_count", (database, n)))
            app.ui_queue.put(("library_count", ("another.db", 0)))
            app.ui_queue.put(("issue", issues[0]))
            app._poll_ui_queue()
            self.assertTrue(app.is_running)
            self.assertEqual(app.lbl_total_songs.cget("text"), "1,235 首")
            self.assertEqual(app.batch_issues, issues[:1])
            self.assertEqual(app.issues_tab.cget("state"), "normal")
            app.ui_queue.put(("issue", issues[1]))
            app.ui_queue.put(("done", {"total": 3, "ok": 1, "missed": 1, "errors": 1, "issues": issues}))
            app._poll_ui_queue()
        app.update()
        self.assertTrue(app.issue_tree.winfo_ismapped())
        self.assertEqual(len(app.issue_tree.get_children()), 2)
        self.assertIn(str(path), app.issue_detail.get("1.0", "end"))
        with patch("gui_app.subprocess.Popen") as launch:
            app._locate_issue()
            launch.assert_called_once_with(["explorer", f"/select,{path}"])
        target = root / "待处理.csv"
        with patch("gui_app.filedialog.asksaveasfilename", return_value=str(target)):
            app._export_issues()
        with target.open(encoding="utf-8-sig", newline="") as f:
            header, first, second = csv.reader(f)
        self.assertEqual(header, ["歌曲或文件", "状态", "原因", "文件位置"])
        self.assertEqual(first[-1], str(path))
        self.assertEqual(second[:3], ["'=1+1.mp3", "网络异常", "超时, 请重试"])
        app.log_tab.invoke()
        app._clear_log()
        self.assertEqual(app.batch_issues, issues)
        app._set_running_state(True)
        self.assertFalse(app.batch_issues)
        self.assertFalse(app.issue_tree.get_children())
        self.assertEqual(app.issues_tab.cget("state"), "disabled")
        app._set_running_state(False)
