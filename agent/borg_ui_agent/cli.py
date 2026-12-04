from __future__ import annotations

import argparse
import shlex
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import truststore

from agent.borg_ui_agent import __version__
from agent.borg_ui_agent.borg import detect_borg_binaries, detect_platform
from agent.borg_ui_agent.children import default_children_dir
from agent.borg_ui_agent.client import AgentClient, AgentClientError
from agent.borg_ui_agent.config import (
    AgentConfig,
    delete_config,
    load_config,
    save_config,
)
from agent.borg_ui_agent.runtime import AgentRuntime, get_capabilities
from agent.borg_ui_agent.scripts import wait_for_left_output
from agent.borg_ui_agent.self_upgrade import move_recorded_server, recorded_server
from agent.borg_ui_agent.service_setup import (
    DEFAULT_SERVICE_CONFIG,
    DEFAULT_SERVICE_EXECUTABLE,
    DEFAULT_SERVICE_GROUP,
    DEFAULT_SERVICE_USER,
    ServiceSetupError,
    validate_service_setup,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="borg-ui-agent")
    parser.add_argument("--config", type=Path, default=None)
    subparsers = parser.add_subparsers(dest="command", required=True)

    register = subparsers.add_parser("register")
    register.add_argument("--server", required=True)
    register.add_argument("--token", required=True)
    register.add_argument("--name", required=True)

    subparsers.add_parser("status")
    subparsers.add_parser("once")
    subparsers.add_parser("unregister")

    set_server = subparsers.add_parser("set-server")
    set_server.add_argument("url")

    run = subparsers.add_parser("run")
    run.add_argument(
        "--poll-interval",
        type=int,
        default=15,
        help="Compatibility polling interval used by the once command path",
    )
    run.add_argument("--initial-backoff", type=float, default=1)
    run.add_argument("--max-backoff", type=float, default=60)
    run.add_argument("--max-iterations", type=int, default=None)

    service_check = subparsers.add_parser("service-check")
    service_check.add_argument("--user", default=DEFAULT_SERVICE_USER)
    service_check.add_argument("--group", default=DEFAULT_SERVICE_GROUP)
    service_check.add_argument(
        "--exec",
        dest="executable",
        type=Path,
        default=DEFAULT_SERVICE_EXECUTABLE,
    )
    service_check.add_argument(
        "--config",
        dest="service_config",
        type=Path,
        default=DEFAULT_SERVICE_CONFIG,
    )

    return parser


def _register(args: argparse.Namespace) -> int:
    machine = detect_platform()
    borg_versions = [binary.to_api_payload() for binary in detect_borg_binaries()]
    client = AgentClient(args.server)
    response = client.register(
        enrollment_token=args.token,
        name=args.name,
        hostname=machine["hostname"],
        os_name=machine["os"],
        arch=machine["arch"],
        agent_version=__version__,
        borg_versions=borg_versions,
        capabilities=get_capabilities(),
        timezone=machine.get("timezone"),
    )
    config_path = save_config(
        AgentConfig(
            server_url=args.server,
            agent_id=response["agent_id"],
            agent_token=response["agent_token"],
            name=args.name,
        ),
        args.config,
    )
    print(f"Registered {response['agent_id']}")
    print(f"Config: {config_path}")
    return 0


def _status(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    print(f"Server: {config.server_url}")
    print(f"Agent ID: {config.agent_id}")
    if config.name:
        print(f"Name: {config.name}")

    borg_versions = detect_borg_binaries()
    if not borg_versions:
        print("Borg: not found")
    else:
        for binary in borg_versions:
            print(f"Borg {binary.major}: {binary.version} ({binary.path})")
    return 0


def _once(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    result = AgentRuntime(config).run_once()
    # Flushed: the wait below may be long, and the result is known now.
    if result.job_id is None:
        print(result.message, flush=True)
    else:
        print(f"Job {result.job_id}: {result.status}", flush=True)
    # A script's background process may still write to a pipe this process
    # holds; exiting now would close it. The wait is bounded and says so.
    wait_for_left_output(lambda message: print(message, file=sys.stderr, flush=True))
    return 0


def _unregister(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    AgentClient.from_config(config).unregister()
    config_path = delete_config(args.config)
    print(f"Unregistered {config.agent_id}")
    print(f"Removed config: {config_path}")
    return 0


def _set_server(args: argparse.Namespace) -> int:
    """Point this endpoint at a different Borg UI server.

    Only `server_url` moves. The agent id, its credential and its name are
    rewritten unchanged, so the endpoint keeps its identity and its history on
    the new address instead of enrolling a second time.
    """
    parsed = urlparse(args.url)
    # hostname, not netloc: "http://user@" and "http://:8083" both carry a
    # truthy netloc with no host to connect to, and writing one strands the
    # endpoint exactly as the wrong address did. Matches the check
    # isSafeServerUrlForCommand makes before rendering the command.
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(
            f"invalid server URL: {args.url!r} (expected http:// or https:// and a host)"
        )
    config = load_config(args.config)
    server_url = args.url.rstrip("/")
    config_path = save_config(
        AgentConfig(
            server_url=server_url,
            agent_id=config.agent_id,
            agent_token=config.agent_token,
            name=config.name,
        ),
        args.config,
    )
    print(f"Server: {server_url}")
    print(f"Config: {config_path}")
    print("Restart the service for this to take effect.")
    # Only an https server can serve a remote upgrade at all.
    if server_url.startswith("https://") and _record_names_another_server(server_url):
        # As the record's owner (root on Linux, the user on macOS) the move
        # takes the record along; otherwise only a reinstall can.
        if move_recorded_server(server_url):
            print("Upgrade record: moved to the new server.")
            return 0
        print(
            "Remote upgrade is off until this endpoint is reinstalled once with "
            f"--server {shlex.quote(server_url)} --reinstall."
        )
    return 0


def _record_names_another_server(server_url: str) -> bool:
    try:
        recorded = recorded_server()
    except (OSError, ValueError):
        # The move itself is done; an upgrade record that cannot be read, or
        # is not text, is not its error.
        return False
    return bool(recorded) and recorded.removesuffix("/") != server_url


def _run(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    AgentRuntime(config, children_dir=default_children_dir(args.config)).run_forever(
        poll_interval_seconds=args.poll_interval,
        max_iterations=args.max_iterations,
        initial_backoff_seconds=args.initial_backoff,
        max_backoff_seconds=args.max_backoff,
    )
    return 0


def _service_check(args: argparse.Namespace) -> int:
    validate_service_setup(
        user=args.user,
        group=args.group,
        executable_path=args.executable,
        config_path=args.service_config,
    )
    print(
        "borg-ui-agent service setup OK: "
        f"user={args.user} group={args.group} "
        f"exec={args.executable} config={args.service_config}"
    )
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    # requests verifies against certifi's bundle, so a self-signed server
    # certificate installed in the machine's trust store satisfied curl and the
    # websocket session but not registration or any other HTTP call (#1272).
    # Route every ssl context through the system store instead, before the
    # first request is made. certifi's bundle stays loaded on top.
    truststore.inject_into_ssl()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "register":
            return _register(args)
        if args.command == "status":
            return _status(args)
        if args.command == "once":
            return _once(args)
        if args.command == "unregister":
            return _unregister(args)
        if args.command == "set-server":
            return _set_server(args)
        if args.command == "run":
            return _run(args)
        if args.command == "service-check":
            return _service_check(args)
    except (
        AgentClientError,
        OSError,
        KeyError,
        ServiceSetupError,
        ValueError,
    ) as exc:
        parser.exit(1, f"borg-ui-agent: {exc}\n")
    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
