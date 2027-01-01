"""Generate configuration fragments and probe a separate stdio process."""
import asyncio
import json
import os
from importlib.metadata import version
from pathlib import Path
import sys
import sysconfig


def executable():
    name = "strideatlas-mcp.exe" if os.name == "nt" else "strideatlas-mcp"
    local = Path(sys.executable).with_name(name)
    if os.name == "nt":
        # A system-wide Windows Python keeps console scripts in Scripts/, not
        # beside python.exe; virtual environments still resolve to their own.
        scripts = sysconfig.get_path("scripts")
        if scripts:
            candidate = Path(scripts) / name
            if candidate.is_file():
                return str(candidate)
    # Keep the virtual environment's own launch path, even for symlinked Python.
    return str(local)


def config(client, profile):
    from .paths import validate
    validate(profile)
    exe = executable()
    args = ["--profile", profile, "serve"]
    item = {"command": exe, "args": args}
    if client == "vscode":
        return {"servers": {"garmin": {"type": "stdio", **item}}}
    if client == "opencode":
        return {"mcp": {"servers": {"garmin": {
            "type": "local", "command": [exe, *args], "protocol": "legacy",
            "timeout": {"startup": 90000},
        }}}}
    if client == "codex":
        return {"argv": ["codex", "mcp", "add", "garmin", "--", exe, *args]}
    if client == "claude-code":
        return {"argv": ["claude", "mcp", "add", "--scope", "local", "--transport", "stdio",
                         "garmin", "--", exe, *args]}
    if client not in ("cursor", "claude-desktop", "generic"):
        raise ValueError("Unknown client")
    return {"mcpServers": {"garmin": item}}


def device_error(result):
    """Only fixed categories may cross the verification boundary."""
    if result.isError or not result.content:
        return "device_query_failed"
    try:
        data = json.loads(result.content[0].text)
    except (AttributeError, ValueError, TypeError):
        return "device_query_failed"
    if isinstance(data, list) and all(isinstance(row, dict) for row in data):
        return None
    errors = {
        "GarminConnectAuthenticationError": "sign_in_required",
        "FileNotFoundError": "sign_in_required",
        "GarminConnectTooManyRequestsError": "rate_limited",
        "GarminConnectConnectionError": "connection_failed",
        "TimeoutError": "timeout",
        "ConnectionError": "connection_failed",
        "BlockingIOError": "profile_busy",
    }
    kind = data.get("type") if isinstance(data, dict) else None
    return errors.get(kind, "device_query_failed") if isinstance(kind, str) else "device_query_failed"


async def verify(profile, online):
    from .paths import validate
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    validate(profile)
    if online:
        from garminconnect.client import token_file_path
        root = Path.home() / ".garmin-mcp-cn" / ("profile-" + profile)
        if not (root / "profile.json").is_file() or not token_file_path(str(root / "tokens")).is_file():
            return {"status": "error", "reason": "sign_in_required"}
    args = ["--profile", profile, "serve"] if online else ["demo", "--stdio"]
    env = {"PYTHONUTF8": "1"}
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "SYSTEMROOT"):
        if key in os.environ:
            env[key] = os.environ[key]
    params = StdioServerParameters(command=executable(), args=args, env=env)
    async with asyncio.timeout(90 if online else 30):
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            names = {t.name for t in tools}
            required = {"get_devices", "get_running_totals", "get_shoe_mileage",
                        "get_wellness_trend", "get_training_day", "get_daily_training_snapshot"}
            if len(tools) != 40 or len(names) != 40 or not required <= names or not all(
                    t.annotations and t.annotations.readOnlyHint for t in tools):
                return {"status": "error", "reason": "unexpected_tool_permissions"}
            result = await session.call_tool("get_devices", {})
            reason = device_error(result)
            if reason:
                return {"status": "error", "reason": reason}
    return {"status": "ok", "version": version("strideatlas-mcp"), "read_tools": len(tools),
            "source": "account" if online else "synthetic", "transport": "stdio"}
