"""Cross-platform project tasks. Used by the Makefile and by Windows."""

from __future__ import annotations

import argparse
import shutil
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOK_SOURCE = ROOT / "scripts" / "hooks" / "pre-commit"
HOOK_TARGET = ROOT / ".git" / "hooks" / "pre-commit"


def run(command: list[str]) -> None:
    print("+", " ".join(command), flush=True)
    completed = subprocess.run(command, cwd=ROOT)
    if completed.returncode != 0:
        raise SystemExit(completed.returncode)


def install_git_hook() -> None:
    if not HOOK_SOURCE.is_file():
        raise SystemExit(f"Missing hook source: {HOOK_SOURCE}")
    if not (ROOT / ".git").is_dir():
        raise SystemExit("No local git directory. Initialize the repository first.")
    HOOK_TARGET.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(HOOK_SOURCE, HOOK_TARGET)
    HOOK_TARGET.chmod(HOOK_TARGET.stat().st_mode | stat.S_IEXEC)
    print(f"Installed {HOOK_TARGET}")


def install() -> None:
    run(["uv", "sync", "--all-groups", "--frozen"])
    install_git_hook()


def dev() -> None:
    run(
        [
            "uv",
            "run",
            "uvicorn",
            "app.main:create_app",
            "--factory",
            "--reload",
            "--host",
            "127.0.0.1",
            "--port",
            "8000",
        ]
    )


def test() -> None:
    run(["uv", "run", "pytest"])


def lint() -> None:
    run(["uv", "run", "ruff", "check", "app", "tests", "scripts", "tools"])
    run(["uv", "run", "ruff", "format", "--check", "app", "tests", "scripts", "tools"])
    run(["uv", "run", "mypy"])


def build() -> None:
    run(["uv", "sync", "--frozen", "--no-dev"])


def serve() -> None:
    run(["uv", "run", "python", "-m", "app"])


def check() -> None:
    lint()
    run(["uv", "run", "pytest", "--cov", "--cov-report=term-missing"])


def precommit() -> None:
    lint()
    test()


TASKS = {
    "install": install,
    "dev": dev,
    "test": test,
    "lint": lint,
    "build": build,
    "run": serve,
    "check": check,
    "precommit": precommit,
}


def main() -> None:
    parser = argparse.ArgumentParser(description="IRHub backend tasks")
    parser.add_argument("task", choices=sorted(TASKS))
    args = parser.parse_args()
    TASKS[args.task]()


if __name__ == "__main__":
    main()
