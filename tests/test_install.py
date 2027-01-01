import asyncio
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from garmin_mcp_cn import cli, onboarding, paths
from garmin_mcp_cn.dialogs import Cancelled, Dialogs


class Onboarding(unittest.TestCase):
    def test_strideatlas_identity(self):
        from garmin_mcp_cn.server import build
        self.assertEqual(build(None).name, "StrideAtlas MCP")
        self.assertEqual(Dialogs.title, "StrideAtlas MCP · 本机登录")
        self.assertEqual(Path(onboarding.executable()).stem, "strideatlas-mcp")

    def test_windows_global_console_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            scripts = base / "Scripts"
            scripts.mkdir()
            exe = scripts / "strideatlas-mcp.exe"
            exe.touch()
            fake_os = SimpleNamespace(name="nt")
            fake_sysconfig = SimpleNamespace(get_path=lambda key: str(scripts))
            with patch.object(onboarding, "os", fake_os), \
                    patch.object(onboarding, "sysconfig", fake_sysconfig), \
                    patch.object(onboarding.sys, "executable", str(base / "python.exe")):
                self.assertEqual(Path(onboarding.executable()), exe)

    def test_read_session_lifetime(self):
        from garmin_mcp_cn.server import build
        with tempfile.TemporaryDirectory() as home, patch.object(cli, "connect") as connect:
            root = Path(home)
            connect.return_value.get_devices.return_value = []
            apps = [build(None, read_session=lambda: cli.read_session(root)) for _ in range(2)]
            connect.assert_not_called()
            for app in apps:
                self.assertEqual(asyncio.run(app.call_tool("get_devices", {}))[0].text, "[]")
                with paths.exclusive(root):
                    pass
            self.assertEqual(connect.call_count, 2)
            connect.side_effect = FileNotFoundError()
            self.assertIn("FileNotFoundError", asyncio.run(apps[0].call_tool("get_devices", {}))[0].text)
            with self.assertRaises(ValueError):
                build(None, write=True, read_session=lambda: cli.read_session(root))

    def test_config(self):
        with patch.object(onboarding, "executable", return_value="C:/测试 User/garmin.exe"):
            for client in ("cursor", "claude-desktop", "codex", "vscode", "claude-code", "generic", "opencode"):
                with self.subTest(client=client):
                    result = onboarding.config(client, "runner")
                    raw = json.dumps(result, ensure_ascii=False)
                    self.assertIn("C:/测试 User/garmin.exe", raw)
                    self.assertIn('"--profile", "runner", "serve"', raw)
                    self.assertNotIn("--allow-write", raw)
                    self.assertNotIn("--archive", raw)
                    self.assertNotIn("password", raw)
                    if client == "opencode":
                        server = result["mcp"]["servers"]["garmin"]
                        self.assertEqual(server["protocol"], "legacy")
                        self.assertNotIn("enabled", server)
                        self.assertEqual(server["command"][-1], "serve")
        for client, profile in [("bad", "runner"), ("codex", "--help"), ("cursor", "../danger")]:
            with self.assertRaises(ValueError):
                onboarding.config(client, profile)

    def test_verify(self):
        result = asyncio.run(onboarding.verify("default", False))
        self.assertEqual(result["source"], "synthetic")
        self.assertEqual(result["read_tools"], 40)
        self.assertNotIn("deviceId", result)

    def test_cancel(self):
        with tempfile.TemporaryDirectory() as home, patch("garminconnect.Garmin") as api:
            dialogs = Mock()
            dialogs.region.return_value = "cn"
            dialogs.password.side_effect = Cancelled()
            with self.assertRaises(Cancelled):
                cli.setup(Path(home), dialogs)
            api.assert_not_called()
            self.assertFalse(list(Path(home).iterdir()))

    def test_synthetic_gui(self):
        with tempfile.TemporaryDirectory() as home, patch("garminconnect.Garmin") as factory:
            # macOS may expose its temporary directory via the /var symlink.
            root = Path(home).resolve()
            dialogs = Mock()
            dialogs.region.return_value = "cn"
            dialogs.ask.return_value = "demo@example.invalid"
            dialogs.password.side_effect = ["demo-password", "demo-code"]
            dialogs.watch.return_value = (8, "Watch")
            api = factory.return_value
            api.profile_id = 9
            api.get_devices.return_value = [{"deviceId": 8}]
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                cli.setup(root, dialogs)
            self.assertTrue(factory.call_args.kwargs["is_cn"])
            self.assertEqual(factory.call_args.kwargs["prompt_mfa"](), "demo-code")
            self.assertNotIn("demo-", output.getvalue())
            self.assertEqual(paths.read(root / "自建课程登记.json")["device_id"], 8)
            dialogs.done.assert_called_once()

    def test_password_dialog(self):
        dlg = Dialogs()
        dlg.root = None
        with patch("subprocess.run", return_value=Mock(returncode=0, stdout="fake secret\n")) as run:
            self.assertEqual(dlg.password("Password"), "fake secret")
            self.assertNotIn("fake secret", str(run.call_args))
            self.assertIn("hidden answer", run.call_args.kwargs["input"])


class Installer(unittest.TestCase):
    def setUp(self):
        import importlib.util
        file = Path(__file__).resolve().parents[1] / "install.py"
        spec = importlib.util.spec_from_file_location("bootstrap", file)
        self.script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.script)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        home = patch.object(Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)

    def invoke(self, *args):
        output = io.StringIO()
        with patch.object(sys, "argv", ["install.py", *args]), contextlib.redirect_stdout(output):
            code = self.script.main()
        return code, json.loads(output.getvalue())

    def test_preview(self):
        self.assertEqual(self.invoke()[1]["status"], "plan")
        self.assertFalse(list(self.home.iterdir()))

    def test_upgrade_does_not_prompt_for_new_login(self):
        plan = self.invoke()[1]
        app = Path(plan["executable"])
        app.parent.mkdir(parents=True)
        app.touch()
        profile = self.home / ".garmin-mcp-cn/profile-default/profile.json"
        profile.parent.mkdir()
        profile.write_text("{}")
        from garminconnect.client import token_file_path
        folder = profile.parent / "tokens"
        folder.mkdir()
        token = token_file_path(str(folder.resolve()))
        token.write_text("synthetic")
        report = dict(version=plan["version"], read_tools=40, status="ok",
                      source="synthetic", transport="stdio")
        with patch.object(self.script, "execute", return_value=json.dumps(report)):
            self.assertEqual(self.invoke("--apply")[1]["next_step"], "verify --online")
            token.unlink()
            self.assertEqual(self.invoke("--apply")[1]["next_step"], "setup --gui")

    def test_orphan_token_preserved(self):
        folder = self.home / ".garmin-mcp-cn/profile-default/tokens"
        folder.mkdir(parents=True)
        token = folder / "garmin_tokens.json"
        token.write_text("PRIVATE")
        with patch.object(self.script, "execute") as execute:
            code, result = self.invoke("--apply")
        execute.assert_not_called()
        self.assertEqual((code, result["status"]), (2, "incomplete_profile"))
        self.assertNotIn("PRIVATE", str(result))
        self.assertEqual(token.read_text(), "PRIVATE")

    def test_incomplete_checkout(self):
        with patch.object(self.script, "__file__", str(self.home / "install.py")):
            self.assertEqual(self.invoke("--apply"), (2, {"status": "invalid_source"}))

    def test_unexpected_handshake_preserves_existing_install(self):
        plan = self.invoke()[1]
        app = Path(plan["executable"])
        app.parent.mkdir(parents=True)
        app.touch()
        for extra in ({"source": "account"}, {"transport": "http"}, {"private": "PRIVATE"}):
            report = dict(version=plan["version"], read_tools=40, status="ok",
                          source="synthetic", transport="stdio")
            report.update(extra)
            with patch.object(self.script, "execute", return_value=json.dumps(report)):
                code, result = self.invoke("--apply")
            self.assertEqual((code, result["status"]), (1, "unexpected_install"))
            self.assertNotIn("PRIVATE", str(result))
            self.assertTrue(app.exists())

    def test_staged_install_includes_license_and_notice(self):
        plan = self.invoke()[1]
        seen = {}
        def run(command, stage, env, timeout=240):
            if command[-3:] == ["-m", "pip", "install"] or "install" in command:
                build = Path(command[-1])
                if build.is_dir():
                    seen.update({name: (build / name).is_file() for name in
                                 ("LICENSE", "NOTICE.md", "README.md", "pyproject.toml")})
                    seen["source"] = (build / "src/garmin_mcp_cn/cli.py").is_file()
            if command[-1] == "verify":
                return json.dumps(dict(status="ok", version=plan["version"], read_tools=40,
                                       source="synthetic", transport="stdio"))
            return ""
        with patch.object(self.script, "execute", side_effect=run):
            code, result = self.invoke("--apply")
        self.assertEqual((code, result["status"]), (0, "ready"))
        self.assertEqual(seen, {"LICENSE": True, "NOTICE.md": True, "README.md": True,
                                "pyproject.toml": True, "source": True})

    def test_offline_ignores_pip_sources(self):
        with patch.dict("os.environ", {"PIP_FIND_LINKS": "https://example.invalid",
                                       "PIP_EXTRA_INDEX_URL": "https://example.invalid"}), \
                patch.object(self.script, "execute", side_effect=RuntimeError("venv_failed")) as run:
            self.invoke("--apply", "--offline", str(self.home))
        env = run.call_args.args[2]
        self.assertEqual(env["PIP_NO_INDEX"], "1")
        self.assertNotIn("PIP_FIND_LINKS", env)
        self.assertNotIn("PIP_EXTRA_INDEX_URL", env)

    def test_incomplete(self):
        folder = Path(self.invoke()[1]["executable"]).parents[1]
        folder.mkdir(parents=True)
        marker = folder / "keep"
        marker.touch()
        self.assertEqual(self.invoke("--apply")[1]["status"], "unsafe_or_incomplete_target")
        self.assertTrue(marker.exists())

    def test_rollback(self):
        sentinel = self.home / ".garmin-mcp-cn/profile-example"
        sentinel.mkdir(parents=True)
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("secret", 1)):
            code, value = self.invoke("--apply")
        self.assertNotEqual(code, 0)
        self.assertNotIn("secret", str(value))
        self.assertFalse(Path(value["executable"]).parents[1].exists())
        self.assertTrue(sentinel.exists())
