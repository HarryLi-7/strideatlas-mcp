"""No real credentials or remote services. Exercise OS locks and MCP failures."""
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

from garmin_mcp_cn import cli, onboarding, paths, server


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_no_login_does_not_create_profile(self):
        with patch.object(Path, "home", return_value=self.root):
            result = asyncio.run(onboarding.verify("default", True))
        self.assertEqual(result, {"status": "error", "reason": "sign_in_required"})
        self.assertFalse(list(self.root.iterdir()))

    def test_failures_then_success_same_service(self):
        from garminconnect import GarminConnectAuthenticationError, GarminConnectTooManyRequestsError
        failures = [(ConnectionError, "connection_failed"), (TimeoutError, "timeout"),
                    (GarminConnectAuthenticationError, "sign_in_required"),
                    (GarminConnectTooManyRequestsError, "rate_limited")]
        api = Mock()
        api.get_devices.return_value = []
        app = server.build(None, read_session=lambda: cli.read_session(self.root))
        with patch.object(cli, "connect", side_effect=[
                *(kind("PRIVATE") for kind, _ in failures), api]) as connect:
            for expected in [reason for _, reason in failures] + [None]:
                content = asyncio.run(app.call_tool("get_devices", {}))
                self.assertNotIn("PRIVATE", str(content))
                result = SimpleNamespace(isError=False, content=content)
                self.assertEqual(onboarding.device_error(result), expected)
                with paths.exclusive(self.root):
                    pass
            self.assertEqual(connect.call_count, 5)
        api.get_devices.assert_called_once()

    def test_malformed_device_results(self):
        for payload in ('["PRIVATE"]', '{"type":"PRIVATE"}', 'PRIVATE', 'null'):
            result = SimpleNamespace(isError=False, content=[SimpleNamespace(text=payload)])
            self.assertEqual(onboarding.device_error(result), "device_query_failed")

    def test_transport_failure_cli_redaction(self):
        args = SimpleNamespace(command="verify", profile="default", online=True)
        for error, reason in [(TimeoutError, "timeout"), (RuntimeError, "handshake_failed")]:
            out = io.StringIO()
            with patch.object(onboarding, "verify", side_effect=error("PRIVATE")), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(cli.run(args), 1)
            self.assertEqual(json.loads(out.getvalue()), {"status": "error", "reason": reason})

    def test_process_lock_and_abrupt_exit(self):
        code = """
import sys
from pathlib import Path
from garmin_mcp_cn import paths
with paths.exclusive(Path(sys.argv[1])):
    print("locked", flush=True)
    sys.stdin.readline()
"""
        with subprocess.Popen([sys.executable, "-I", "-B", "-c", code, str(self.root)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as p:
            try:
                self.assertEqual(p.stdout.readline().strip(), "locked")
                with self.assertRaises(BlockingIOError):
                    with paths.exclusive(self.root, wait=0.1):
                        self.fail("overlapping sessions")
                with paths.exclusive(paths.private(self.root / "other")):
                    pass
            finally:
                p.kill()
                p.wait(timeout=10)
        with paths.exclusive(self.root, wait=1):
            pass
