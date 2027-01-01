"""Synthetic accounts only; never use an installed user's stores."""
import asyncio
import json
from importlib.util import find_spec
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from garmin_mcp_cn import cli, paths, server
from garmin_mcp_cn.approval import approve

ARCHIVE = find_spec("garmin_fit_sdk") is not None


class Profiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = patch.object(Path, "home", return_value=Path(tmp.name).resolve())
        home.start()
        self.addCleanup(home.stop)
        self.root = paths.profile_dir("first")
        self.api = Mock(profile_id=12)
        self.api.get_devices.return_value = [{"deviceId": 7}, {"deviceId": 8}]

    def test_traversal(self):
        for name in ["", "..", "../second", "/tmp", "a\\b", "A"]:
            with self.assertRaises(ValueError):
                paths.profile_dir(name)

    def test_login_mfa(self):
        with patch("garminconnect.Garmin", return_value=self.api) as factory, \
                patch("sys.stdin.isatty", return_value=True), \
                patch("builtins.input", side_effect=["global", "test@example.invalid", "2"]), \
                patch("getpass.getpass", side_effect=["dummy", "123"]):
            cli.setup(self.root)
            self.assertFalse(factory.call_args.kwargs["is_cn"])
            self.assertEqual(factory.call_args.kwargs["prompt_mfa"](), "123")
            self.assertFalse(Path(self.api.login.call_args.args[0]).exists())
            self.assertEqual(paths.read(self.root / "自建课程登记.json")["device_id"], 8)
            cli.connect(self.root)
            self.api.profile_id = 15
            with self.assertRaises(ValueError):
                cli.connect(self.root)

    def test_isolated(self):
        cli.initialize(self.root, "cn", self.api, (7, "A"))
        for region, pk in [("global", 12), ("cn", 13)]:
            with self.assertRaises(ValueError):
                cli.initialize(self.root, region, Mock(profile_id=pk), (8, "B"))
        second = paths.profile_dir("second")
        cli.initialize(second, "global", Mock(profile_id=13), (8, "B"))
        self.assertNotEqual(paths.read(second / "profile.json"), paths.read(self.root / "profile.json"))
        self.assertEqual(paths.read(self.root / "自建课程登记.json")["device_id"], 7)

    def test_watch_removed(self):
        cli.set_watch(self.root, (7, "A"))
        cli.verify_watch(self.root, self.api)
        self.api.get_devices.return_value = []
        with self.assertRaises(ValueError):
            cli.verify_watch(self.root, self.api)

    def test_junction_rejected(self):
        with patch.object(Path, "is_junction", return_value=True):
            with self.assertRaises(ValueError):
                paths.private(self.root / "tokens")

    def test_linked_token_rejected_before_saving(self):
        from garminconnect.client import token_file_path
        target = self.root / "sentinel"
        target.write_text("keep")
        token = token_file_path(str(paths.private(self.root / "tokens")))
        try:
            token.symlink_to(target)
        except OSError:
            self.skipTest("OS does not allow symlinks")
        with self.assertRaises(ValueError):
            cli.initialize(self.root, "cn", self.api, (7, "A"))
        self.api.client.dump.assert_not_called()
        self.assertFalse((self.root / "profile.json").exists())
        self.assertEqual(target.read_text(), "keep")

    def test_password_echo_fails_closed(self):
        import getpass
        import warnings
        def fallback(prompt):
            warnings.warn("echo", getpass.GetPassWarning)
            self.fail("should refuse unmasked entry")
        with patch("getpass.getpass", side_effect=fallback), self.assertRaises(getpass.GetPassWarning):
            cli.secret("Input:")

    def test_missing_extra(self):
        from argparse import Namespace
        with patch.object(cli, "find_spec", return_value=None), patch.object(cli, "connect") as connect:
            self.assertEqual(cli.run(Namespace(command="serve", archive=True)), 1)
            connect.assert_not_called()

    def test_lock(self):
        with paths.exclusive(self.root), self.assertRaises(OSError):
            with paths.exclusive(self.root):
                self.fail()

    def test_logout(self):
        from garminconnect.client import token_file_path
        from argparse import Namespace
        token = token_file_path(str(paths.private(self.root / "tokens")))
        paths.save(token, {"demo": True})
        cli.set_watch(self.root, (7, "A"))
        cli.run(Namespace(command="logout", profile="first"))
        self.assertFalse(token.exists())
        self.assertTrue((self.root / "自建课程登记.json").exists())


class Service(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        paths.bind(cls.root)
        cli.set_watch(cls.root, (7, "Watch"))

    def setUp(self):
        self.api = Mock(profile_id=12)
        self.app = server.build(self.api, ARCHIVE, True)

    def call(self, name, **kwargs):
        result = asyncio.run(self.app.call_tool(name, kwargs))
        return json.loads(result[0].text)

    def test_permissions(self):
        for archive, write, total in [(False, False, 40), (True, False, 44),
                                      (False, True, 44), (True, True, 48)]:
            if archive and not ARCHIVE:
                continue
            tools = asyncio.run(server.build(self.api, archive, write).list_tools())
            names = {t.name for t in tools}
            self.assertEqual(len(names), total)
            self.assertEqual("manage_custom_workout" in names, write)
            self.assertEqual("archive_activity_original" in names, archive)
            if not archive and not write:
                self.assertTrue(all(t.annotations.readOnlyHint for t in tools))

    def test_date(self):
        self.api.get_hrv_data.return_value = {"value": 73}
        self.assertEqual(self.call("get_hrv_data", date="2025-01-01"), {"value": 73})
        self.api.get_hrv_data.assert_called_once_with("2025-01-01")

    def test_redaction(self):
        self.api.get_devices.side_effect = RuntimeError("PRIVATE")
        self.assertNotIn("PRIVATE", str(self.call("get_devices")))

    def test_read_sdk_contracts(self):
        from garminconnect import Garmin
        from unittest.mock import create_autospec
        api = create_autospec(Garmin, instance=True)
        api.profile_id = 42
        self.app = server.build(api)
        for tool in asyncio.run(self.app.list_tools()):
            if tool.name == "get_daily_training_snapshot":
                continue
            fields = tool.inputSchema.get("required", [])
            values = {"year": 2025, "month": 1, "workout_id": 23, "activity_id": 45}
            for name in dir(Garmin):
                if name.startswith("get_"):
                    getattr(api, name).return_value = {}
            api.get_scheduled_workouts.return_value = {"calendarItems": []}
            api.get_gear.return_value = []
            api.get_activities_by_date.return_value = []
            api.get_workouts.return_value = []
            api.query_garmin_graphql.return_value = {"data": {"trainingPlanScalar": {}}}
            result = self.call(tool.name, **{k: values.get(k, "2025-01-01") for k in fields})
            self.assertNotIn("error", str(result), tool.name)

    @unittest.skipUnless(ARCHIVE, "Requires archive extra")
    def test_archive_isolation(self):
        self.api.get_activity.return_value = {"activityId": 45}
        result = self.call("save_activity_raw", activity_id=45, dataset="summary")
        self.assertEqual(result["status"], "ok")
        self.assertTrue(Path(result["path"]).is_relative_to(self.root))

    def test_snapshot_unavailable(self):
        self.app = server.build(object())
        result = self.call("get_daily_training_snapshot", date="2025-01-01")
        self.assertNotEqual(result["status"], "ok")

    def test_write_gate_all(self):
        cases = {
            "manage_custom_workout": {"action": "delete", "workout_id": 23},
            "manage_running_shoes": {"action": "assign", "activity_id": 42},
            "schedule_custom_workout": {"workout_id": 23, "calendar_date": "2025-01-01"},
            "edit_activity_metadata": {"activity_id": 23, "fields": {"name": "demo"}},
        }
        for name, values in cases.items():
            with self.subTest(name=name):
                request = self.call(name, dry_run=False, operation_id="test", **values)
                self.assertEqual(request["status"], "approval_required")
                self.assertEqual(self.call(name, dry_run=False, **values)["status"], "rejected")
        self.assertFalse(self.api.mock_calls)

    @unittest.skipUnless(ARCHIVE, "Requires archive extra")
    def test_archive_reject_invalid(self):
        for name, kwargs in [
            ("archive_daily_health_history", {"start_date": "invalid", "end_date": "invalid"}),
            ("save_activity_raw", {"activity_id": 1, "dataset": "../invalid"}),
            ("archive_activity_original", {"activity_id": -1}),
            ("sync_garmin_incremental", {"max_pages": -1}),
        ]:
            with self.subTest(name=name):
                self.assertNotEqual(self.call(name, **kwargs).get("status"), "ok")
        self.assertFalse(self.api.mock_calls)

    def test_read_failures(self):
        class Offline:
            profile_id = 5
            def __getattr__(self, name):
                raise self.error("PRIVATE")
        offline = Offline()
        self.app = server.build(offline)
        for tool in asyncio.run(self.app.list_tools()):
            if tool.name in ("get_daily_training_snapshot", "get_wellness_trend"):
                continue
            values = {"year": 2025, "month": 1, "workout_id": 123, "activity_id": 123}
            params = {k: values.get(k, "2025-01-01") for k in tool.inputSchema.get("required", [])}
            for exc in [TimeoutError, ConnectionError, PermissionError, ValueError]:
                with self.subTest(tool=tool.name, error=exc.__name__):
                    offline.error = exc
                    result = self.call(tool.name, **params)
                    self.assertEqual(result, {"status": "error", "type": exc.__name__})

    def test_expired_or_changed_approval(self):
        from garmin_mcp_cn.approval import Approval
        gate = Approval()
        request = dict(dry_run=False, operation_id="example", spec={"seconds": 1})
        first = gate.check("manage_custom_workout", request)
        paths.save(self.root / "approved.json", gate.pending)
        request["spec"]["seconds"] = True
        changed = gate.check("manage_custom_workout", request)
        self.assertNotEqual(first["code"], changed["code"])
        paths.save(self.root / "approved.json", gate.pending)
        with patch("time.time", return_value=gate.pending["expires"]):
            self.assertNotEqual(changed["code"], gate.check("manage_custom_workout", request)["code"])

    def test_approval(self):
        params = dict(action="create", spec={"name": "Example", "steps": [
            {"kind": "interval", "seconds": 600, "hr": [110, 130]}]})
        def call(**opts):
            return self.call("manage_custom_workout", **params, **opts)
        self.assertEqual(call()["status"], "preview")
        self.assertEqual(call(dry_run=False)["status"], "rejected")
        params.update(dry_run=False, operation_id="test-1")
        pending = call()
        self.assertEqual(pending["status"], "approval_required")
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value="YES"):
            approve(self.root, pending["code"])
            params["spec"]["name"] = "Changed"
            changed = call()
            self.assertNotEqual(changed["code"], pending["code"])
            approve(self.root, changed["code"])
        self.api.upload_workout.assert_not_called()
        self.api.upload_workout.side_effect = lambda obj: {**obj, "workoutId": 55}
        self.api.get_workout_by_id.side_effect = lambda wid: self.api.upload_workout.call_args.args[0]
        self.assertEqual(call()["status"], "created")
        self.assertEqual(call()["status"], "approval_required")
        self.api.upload_workout.assert_called_once()


class Protocol(unittest.IsolatedAsyncioTestCase):
    async def test_stdio(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        source = """
from garmin_mcp_cn.server import build
class Fake:
    def get_devices(self):
        return [{"deviceId": 77}]
build(Fake()).run(transport="stdio")
"""
        params = StdioServerParameters(command=sys.executable, args=["-c", source])
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            self.assertEqual(len((await session.list_tools()).tools), 40)
            result = await session.call_tool("get_devices", {})
            self.assertEqual(json.loads(result.content[0].text), [{"deviceId": 77}])
