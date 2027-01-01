"""One-time terminal approval bound to a request, profile and server lifetime."""
import json
import re
import secrets
import sys
import time
from . import paths


def _canonical(value):
    # Python equality treats True and 1 as equal; approvals must distinguish them.
    return json.dumps(value, sort_keys=True, allow_nan=False)


def approve(root, code):
    if not sys.stdin.isatty() or not re.fullmatch("[0-9a-f]{16}", code):
        raise ValueError("Interactive approval required")
    request = paths.read(root / "pending.json")
    if request["code"] != code or request["expires"] <= time.time():
        raise ValueError("Request expired or replaced")
    # Escape terminal control characters, including those inside SDK text fields.
    print(json.dumps(request["change"], indent=2, ensure_ascii=True))
    if input("确认执行？输入 YES / Type YES to allow once: ") == "YES":
        paths.save(root / "approved.json", request)
        print("请重试完全相同的请求 / Retry the exact same call.")


class Approval:
    def __init__(self):
        self.root = paths.account_root()
        self.pending = None

    def check(self, tool, arguments):
        if arguments.get("dry_run") is True or (
            tool == "manage_custom_workout" and arguments.get("action") == "inspect"
        ):
            return
        if not str(arguments.get("operation_id", "")).strip():
            return {"status": "rejected", "reason": "operation_id_required"}
        change = {"tool": tool, "parameters": arguments,
                  "watch": paths.read(self.root / "自建课程登记.json")["device_id"]}
        grant = self.root / "approved.json"
        if (self.pending and _canonical(self.pending["change"]) == _canonical(change)
                and self.pending["expires"] > time.time()):
            if grant.exists() and _canonical(paths.read(grant)) == _canonical(self.pending):
                self.pending = None
                grant.unlink()
                (self.root / "pending.json").unlink(missing_ok=True)
                return
        else:
            self.pending = {"change": json.loads(_canonical(change)), "expires": time.time() + 300,
                            "code": secrets.token_hex(8)}
            paths.save(self.root / "pending.json", self.pending)
        return {"status": "approval_required", "code": self.pending["code"],
                "hint": "User must review locally using approve CODE within 5 min, then retry."}
