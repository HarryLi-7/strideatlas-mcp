"""Interactive login is deliberately separate from the MCP stdio process."""
import argparse
import getpass
import hashlib
import json
import logging
import os
import sys
import tempfile
import warnings
from contextlib import contextmanager
from importlib.util import find_spec
from importlib.metadata import version

from . import paths


def identity(api, region):
    if region not in ("cn", "global") or type(api.profile_id) is not int or api.profile_id <= 0:
        raise ValueError("Invalid account")
    return hashlib.sha256(f"{region}:{api.profile_id}".encode()).hexdigest()


def devices(api):
    result = {}
    for row in api.get_devices() or []:
        key = str(row.get("deviceId", ""))
        if key.isdecimal() and int(key) > 0:
            label = row.get("displayName") or row.get("productDisplayName") or "Garmin"
            result[int(key)] = "".join(c for c in str(label) if c.isprintable())[:90]
    return result


def choose(api):
    items = list(devices(api).items())
    if not items:
        return None, None
    for i, (key, name) in enumerate(items, 1):
        print(f"{i}. {name} (…{str(key)[-4:]})")
    while True:
        text = input("目标手表 / Watch [0 = skip]: ").strip() or "0"
        if text == "0":
            return None, None
        if text.isdecimal() and 1 <= int(text) <= len(items):
            return items[int(text)-1]
        print("请输入列表中的编号 / Choose a listed number.")


def set_watch(root, watch):
    file = root / "自建课程登记.json"
    record = paths.read(file) if file.exists() else {"schema_version": 1, "workouts": {}}
    record.update(device_id=watch[0], device_name=watch[1])
    paths.save(file, record)


def token_store(root):
    from garminconnect.client import token_file_path
    folder = paths.private(root / "tokens")
    token = token_file_path(str(folder))
    if token.is_symlink() or token.is_junction():
        raise ValueError("Unsafe token file")
    return folder


def initialize(root, region, api, watch):
    key = identity(api, region)
    config = root / "profile.json"
    value = {"region": region, "identity": key}
    if config.exists() and paths.read(config) != value:
        raise ValueError("Use another profile")
    store = token_store(root)
    paths.save(config, value)
    set_watch(root, watch)
    api.client.dump(str(store))


def setup(root, dialogs=None):
    from garminconnect import Garmin
    if not dialogs and not sys.stdin.isatty():
        raise ValueError("Interactive terminal required")
    ask = dialogs.ask if dialogs else input
    password_field = dialogs.password if dialogs else secret
    region = dialogs.region() if dialogs else input("地区 / Region [cn/global] (cn): ").strip().lower() or "cn"
    if region not in ("cn", "global"):
        raise ValueError("Invalid region")
    email = ask("佳明账号 / Email: ").strip()
    password = password_field("密码 / Password: ")
    if not email or not password:
        raise ValueError("Empty credentials")
    # Use a fresh store. Never fall back to tokens from another application.
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        api = Garmin(email, password, is_cn=region == "cn",
                     prompt_mfa=lambda: password_field("验证码 / MFA: ").strip())
        api.login(tmp)
        watch = dialogs.watch(devices(api)) if dialogs else choose(api)
        initialize(root, region, api, watch)
    if dialogs:
        dialogs.done()
    print("初始化完成 / Ready. Run doctor --online to verify.")


def secret(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt)


def connect(root):
    from garminconnect import Garmin
    config = paths.read(root / "profile.json")
    region = config["region"]
    if region not in ("cn", "global"):
        raise ValueError("Invalid region")
    api = Garmin(is_cn=region == "cn")
    api.login(str(token_store(root)))
    if identity(api, region) != config["identity"]:
        raise ValueError("Account mismatch")
    return api


def verify_watch(root, api):
    key = paths.read(root / "自建课程登记.json")["device_id"]
    if not key or key not in devices(api):
        raise ValueError("Run device first")


@contextmanager
def read_session(root):
    # A directory-specific OpenCode server can stay idle for hours. Serialize
    # SDK login, refresh and the complete query, never an idle stdio process.
    with paths.exclusive(root, wait=20):
        yield connect(root)


def run(args):
    from garminconnect.client import token_file_path
    if args.command in ("verify", "config"):
        import asyncio
        from .onboarding import config, verify
        if args.command == "config":
            result = config(args.client, args.profile)
        else:
            paths.validate(args.profile)
            try:
                result = asyncio.run(verify(args.profile, args.online))
            except TimeoutError:
                result = {"status": "error", "reason": "timeout"}
            except Exception:
                result = {"status": "error", "reason": "handshake_failed"}
        print(json.dumps(result, ensure_ascii=True))
        return 1 if result.get("status") == "error" else 0
    if args.command == "demo":
        from .server import build
        class Sample:
            def get_devices(self):
                return [{"deviceId": 1, "displayName": "Demo watch"}]

            def get_activities(self, start, limit):
                return [{"activityId": 1, "distance": 3000, "duration": 1200}][start:start+limit]
        import asyncio
        app = build(Sample())
        if args.stdio:
            return app.run(transport="stdio")
        async def example():
            print("离线模拟 / Simulated data. Read tools:", len(await app.list_tools()))
            for name in ("get_devices", "get_activities"):
                print(name, (await app.call_tool(name, {}))[0].text)
        return asyncio.run(example())
    if args.command == "serve" and args.archive and find_spec("garmin_fit_sdk") is None:
        print('缺少归档组件 / Install archive extra: python -m pip install ".[archive]"',
              file=sys.stderr)
        return 1
    root = paths.profile_dir(args.profile)
    if args.command == "approve":
        from .approval import approve
        return approve(root, args.code)
    if args.command == "serve" and not args.archive and not args.allow_write:
        from .server import build
        if not (root / "profile.json").is_file() or not token_file_path(str(root / "tokens")).is_file():
            raise FileNotFoundError("Run setup first")
        return build(None, read_session=lambda: read_session(root)).run(transport="stdio")
    with paths.exclusive(root):
        if args.command == "setup":
            if args.gui:
                from .dialogs import Dialogs
                with Dialogs() as dialogs:
                    return setup(root, dialogs)
            return setup(root)
        if args.command == "logout":
            token_file_path(str(token_store(root))).unlink(missing_ok=True)
            print("已移除本地令牌，保留个人记录 / Local tokens removed; data retained.")
            return
        if args.command == "doctor":
            for package in ("mcp", "garminconnect"):
                print(package, version(package))
            print("FIT (optional):", "installed" if find_spec("garmin_fit_sdk") else "absent")
            ok = (root / "profile.json").is_file() and token_file_path(str(root / "tokens")).is_file()
            print("配置 / Profile:", "present" if ok else "run setup")
            if not args.online:
                return
        api = connect(root)
        if args.command == "doctor":
            print("登录成功，设备数量 / Connected, devices:", len(devices(api)))
        elif args.command == "device":
            set_watch(root, choose(api))
            print("已保存 / Saved")
        else:
            from .server import build
            paths.bind(root)
            if args.allow_write:
                verify_watch(root, api)
            build(api, args.archive, args.allow_write).run(transport="stdio")


def main():
    parser = argparse.ArgumentParser(description="StrideAtlas MCP · 连接 Garmin Connect，复盘跑步、管理训练课程、归档运动记录。非官方项目，默认仅查询。")
    parser.add_argument("--profile", default="default", help="账号别名 / profile alias")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="无需账号的离线演示 / offline synthetic example").add_argument("--stdio", action="store_true")
    sub.add_parser("setup", help="登录 / sign in").add_argument("--gui", action="store_true")
    sub.add_parser("verify", help="验证 MCP 连接 / check stdio").add_argument("--online", action="store_true")
    sub.add_parser("config", help="只生成配置预览 / preview only").add_argument(
        "client", choices=["generic", "claude-desktop", "cursor", "vscode", "opencode", "codex", "claude-code"])
    for cmd, help_text in [("logout", "本地退出 / local logout"),
                           ("device", "选择手表 / select watch")]:
        sub.add_parser(cmd, help=help_text)
    doc = sub.add_parser("doctor", help="诊断 / diagnostics")
    sub.add_parser("approve", help="一次性批准 / confirm one change").add_argument("code")
    doc.add_argument("--online", action="store_true", help="验证登录 / verify login")
    serve = sub.add_parser("serve", help="启动本地 MCP / run via stdio")
    serve.add_argument("--archive", action="store_true", help="将活动文件和健康记录保存到本机 / enable local activity and health archives")
    serve.add_argument("--allow-write", action="store_true", help="管理课程、日历、跑鞋和活动信息，执行前需本人批准 / enable changes with terminal approval")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    if os.name != "nt":
        os.umask(0o077)
    try:
        return run(args) or 0
    except (Exception, KeyboardInterrupt) as exc:
        # SDK errors may include credentials, response bodies or request URLs.
        hint = {
            "Cancelled": "已取消登录 / Sign-in cancelled.",
            "TclError": "请在本机桌面运行 setup / Use a local desktop or terminal.",
            "ModuleNotFoundError": "请在本机终端运行 setup / Run setup in your local terminal.",
            "GarminConnectTooManyRequestsError": "稍后重试 / Rate limited; wait before retrying.",
            "BlockingIOError": "请先关闭当前服务 / Close the active server first.",
            "GarminConnectAuthenticationError": "请检查地区并重新登录 / Check region and run setup.",
            "FileNotFoundError": "请先运行 setup / Run setup first.",
            "ValueError": "检查账号别名、地区或手表选择 / Check profile, region and device.",
        }.get(type(exc).__name__, "请检查配置与网络 / Check configuration and network.")
        print(type(exc).__name__, hint, file=sys.stderr)
        return 1
    return 0
