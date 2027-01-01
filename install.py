"""AI-friendly local installer. No Garmin login, client edits or global pip installs."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def emit(status, **info):
    print(json.dumps(dict(status=status, **info), ensure_ascii=True))


def execute(command, stage, env, timeout=240):
    try:
        result = subprocess.run(command, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError(stage) from None
    if result.returncode:
        # pip output can include private indexes, proxy credentials and local paths.
        raise RuntimeError(stage)
    return result.stdout


def main():
    parser = argparse.ArgumentParser(description="Plan or install a private Python environment")
    parser.add_argument("--apply", action="store_true", help="actually install (default: preview)")
    parser.add_argument("--offline", type=Path, metavar="WHEELHOUSE")
    args = parser.parse_args()
    if sys.version_info < (3, 12):
        emit("python_required", minimum="3.12")
        return 2
    import tomllib
    source = Path(__file__).resolve().parent
    try:
        project = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf8"))["project"]
        tag = project["version"]
        if (project["name"] != "strideatlas-mcp" or not isinstance(tag, str)
                or not tag.replace(".", "").isalnum()):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        emit("invalid_source")
        return 2
    base = Path.home() / ".garmin-mcp-cn"
    folder = base / ("runtime-" + tag)
    windows = os.name == "nt"
    binary = folder / ("Scripts" if windows else "bin")
    python = binary / ("python.exe" if windows else "python")
    app = binary / ("strideatlas-mcp.exe" if windows else "strideatlas-mcp")
    info = dict(version=tag, executable=str(app), client_changes=False,
                access="read-only", offline=bool(args.offline))
    if (any(p.is_symlink() or p.is_junction() for p in (base, folder, binary, app))
            or (folder.exists() and not app.is_file())):
        emit("unsafe_or_incomplete_target", **info)
        return 2
    profile = base / "profile-default"
    token = profile / "tokens" / "garmin_tokens.json"
    config = profile / "profile.json"
    if any(p.is_symlink() or p.is_junction() for p in (profile, config, token.parent, token)):
        emit("unsafe_profile", **info)
        return 2
    if ((profile.exists() and not profile.is_dir()) or
            (config.exists() and not config.is_file()) or
            (token.parent.exists() and not token.parent.is_dir()) or
            (token.exists() and not (token.is_file() and config.is_file()))):
        emit("incomplete_profile", **info)
        return 2
    if not args.apply:
        emit("installed" if app.is_file() else "plan", **info)
        return 0
    if args.offline and not app.is_file() and not args.offline.is_dir():
        emit("missing_wheelhouse")
        return 2
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GARMIN", "PYTHON", "PIP_TARGET", "PIP_PREFIX", "PIP_USER"))}
    env.update(PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INPUT="1", PYTHONUTF8="1")
    if args.offline:
        # Ignore configured package sources even in pip's isolated build subprocess.
        env = {k: v for k, v in env.items() if not k.upper().startswith("PIP_")}
        env.update(PIP_CONFIG_FILE=os.devnull, PIP_NO_INDEX="1", PIP_NO_INPUT="1",
                   PIP_DISABLE_PIP_VERSION_CHECK="1")
    created = False
    try:
        if not app.is_file():
            base.mkdir(exist_ok=True, mode=0o700)
            folder.mkdir(mode=0o700)
            created = True
            execute([sys.executable, "-I", "-m", "venv", str(folder)], "venv_failed", env)
            options = ["--only-binary=:all:", "--retries", "2", "--timeout", "30"]
            if args.offline:
                options += ["--no-index", "--find-links", str(args.offline.resolve())]
            # Build only from the reviewed project files, leaving the checkout unchanged.
            with tempfile.TemporaryDirectory() as build:
                for file in ("README.md", "LICENSE", "NOTICE.md", "pyproject.toml"):
                    shutil.copyfile(source / file, Path(build) / file)
                package = Path("src/garmin_mcp_cn")
                (Path(build) / package).mkdir(parents=True)
                for file in (source / package).glob("*.py"):
                    shutil.copyfile(file, Path(build) / package / file.name)
                execute([python, "-I", "-m", "pip", "install", *options, build], "install_failed", env)
        execute([python, "-I", "-m", "pip", "check"], "dependency_error", env)
        report = json.loads(execute([app, "verify"], "handshake_failed", env, 60))
        expected = dict(status="ok", version=tag, read_tools=40,
                        source="synthetic", transport="stdio")
        if report != expected:
            raise RuntimeError("unexpected_install")
    except (Exception, KeyboardInterrupt) as exc:
        if created:
            shutil.rmtree(folder, ignore_errors=True)
        emit(str(exc) if type(exc) is RuntimeError else "failed", **info)
        return 1
    emit("ready", **info, checked=report,
         next_step="verify --online" if token.is_file() else "setup --gui")
    return 0


if __name__ == "__main__":
    sys.exit(main())
