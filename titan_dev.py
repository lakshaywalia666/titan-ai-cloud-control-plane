"""Run the local TITAN APIs, deployment worker and portal on the host."""

from __future__ import annotations

import argparse
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent
STATE = ROOT / ".titan" / "dev"
PORTAL = ROOT / "portal"


def require_command(name: str, hint: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise RuntimeError(f"{name} is unavailable. {hint}")
    return path


def require_port(port: int) -> None:
    with socket.socket() as listener:
        try:
            listener.bind(("127.0.0.1", port))
        except OSError as error:
            raise RuntimeError(f"Port {port} is in use. Stop the other service or the existing TITAN stack.") from error


def admin_token() -> str:
    path = STATE / "admin-token"
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        token = path.read_text(encoding="ascii").strip()
        if len(token) < 24:
            raise RuntimeError(f"The admin token in {path} is invalid")
        return token
    token = secrets.token_urlsafe(36)
    with os.fdopen(descriptor, "w", encoding="ascii") as stream:
        stream.write(token + "\n")
    return token


def wait_ready(processes: dict[str, subprocess.Popen], endpoints: dict[str, str]) -> None:
    deadline = time.monotonic() + 60
    pending = dict(endpoints)
    while pending and time.monotonic() < deadline:
        check_processes(processes)
        for name, endpoint in tuple(pending.items()):
            try:
                with urlopen(endpoint, timeout=1) as response:
                    if response.status == 200:
                        pending.pop(name)
            except OSError:
                continue
        if pending:
            time.sleep(0.3)
    if pending:
        raise RuntimeError(f"Timed out waiting for {', '.join(pending)}. See logs in {STATE}.")


def check_processes(processes: dict[str, subprocess.Popen]) -> None:
    for name, process in processes.items():
        if process.poll() is not None:
            raise RuntimeError(f"{name} exited with code {process.returncode}. See {STATE / (name + '.log')}.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--simulation", action="store_true", help="Start without a Docker worker or sample image")
    parser.add_argument("--no-portal", action="store_true", help="Start the APIs and worker only")
    parser.add_argument("--kubernetes", action="store_true", help="Also enable the configured kubectl namespace")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.error("Python 3.11 or newer is required")
    processes: dict[str, subprocess.Popen] = {}
    try:
        services = {
            "control": ("titan_control.api_main", "http://127.0.0.1:8090/healthz"),
            "ai": ("titan_ai.api_main", "http://127.0.0.1:8100/readyz"),
            "launchpad": ("titan_launchpad.api_main", "http://127.0.0.1:8300/healthz"),
            "controller": ("titan_control.controller", ""),
        }
        for port in (8090, 8100, 8300) if args.no_portal else (8090, 8100, 8300, 3000):
            require_port(port)
        targets: list[str] = []
        if not args.simulation:
            docker = require_command("docker", "Install and start Docker with a local engine.")
            print("Checking Docker and building the starter service…", flush=True)
            subprocess.run([docker, "info", "--format", "{{.ServerVersion}}"], check=True, timeout=20)
            subprocess.run([docker, "build", "--tag", "titan-sample:local", str(ROOT / "examples" / "http-service")], check=True)
            targets.append("docker")
        if args.kubernetes:
            kubectl = require_command("kubectl", "Configure a namespace-scoped context for the TitanService operator.")
            namespace = os.environ.get("TITAN_KUBE_NAMESPACE", "titan-system")
            subprocess.run([kubectl, "--namespace", namespace, "--request-timeout=10s", "get", "titanservices", "-o", "name"], check=True, timeout=15)
            targets.append("kubernetes")

        STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        env = {
            **os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONUNBUFFERED": "1",
            "TITAN_ADMIN_TOKEN": admin_token(), "TITAN_DEPLOY_TARGETS": ",".join(targets),
            "TITAN_DATABASE": str(STATE / "control.db"), "TITAN_TEAM_DATABASE": str(STATE / "control.db"),
            "TITAN_KNOWLEDGE_DATABASE": str(STATE / "knowledge.db"), "TITAN_AI_USAGE_DATABASE": str(STATE / "usage.db"),
            "TITAN_LAUNCHPAD_DATABASE": str(STATE / "launchpad.db"),
            "TITAN_CONTROL_HOST": "127.0.0.1", "TITAN_CONTROL_PORT": "8090",
            "TITAN_AI_HOST": "127.0.0.1", "TITAN_AI_PORT": "8100",
            "TITAN_LAUNCHPAD_HOST": "127.0.0.1", "TITAN_LAUNCHPAD_PORT": "8300",
            "NODE_DISABLE_COMPILE_CACHE": "1",
        }
        env.setdefault("TITAN_AI_ALLOWED_MODELS_JSON", '{"*":["titan-offline"]}')
        env.setdefault("TITAN_AI_TOKEN_BUDGETS_JSON", '{"*":100000}')
        if not args.no_portal:
            node = require_command("node", "Install the Node.js version documented in portal/package.json.")
            pnpm = require_command("pnpm", "Install the pnpm version documented in portal/package.json.")
            print("Checking portal dependencies…", flush=True)
            subprocess.run(
                [pnpm, "install", "--frozen-lockfile", "--store-dir", str(PORTAL / ".pnpm-store"),
                 "--cache-dir", str(PORTAL / ".pnpm-cache")],
                cwd=PORTAL, env=env, check=True,
            )

        endpoints = {name: endpoint for name, (_, endpoint) in services.items() if endpoint}
        commands = {name: ([sys.executable, "-m", module], ROOT) for name, (module, _) in services.items()}
        if not args.no_portal:
            commands["portal"] = ([node, str(PORTAL / "node_modules" / "vinext" / "dist" / "cli.js"), "dev", "--hostname", "127.0.0.1", "--port", "3000"], PORTAL)
            endpoints["portal"] = "http://127.0.0.1:3000"
        for name, (command, directory) in commands.items():
            with (STATE / f"{name}.log").open("w", encoding="utf-8") as log:
                processes[name] = subprocess.Popen(command, cwd=directory, env=env, stdout=log, stderr=subprocess.STDOUT)
        wait_ready(processes, endpoints)
        print("TITAN is ready at " + endpoints.get("portal", endpoints["control"]), flush=True)
        print(f"Connect with the admin token in {STATE / 'admin-token'}. Press Ctrl+C to stop the local stack.", flush=True)
        while True:
            check_processes(processes)
            time.sleep(0.5)
    except KeyboardInterrupt:
        return 0
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"TITAN startup stopped. {error}", file=sys.stderr)
        return 1
    finally:
        for process in reversed(tuple(processes.values())):
            if process.poll() is None:
                process.terminate()
        for process in processes.values():
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    raise SystemExit(main())
