"""The NixLoom command-line control surface."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import __version__, comfy, dsh, operations, runtime, sillytavern
from .config import Config, ConfigError, RuntimePaths

UNIT_NAMES = {
    "runtime": "nixloom-runtime.service",
    "comfyui": "nixloom-runtime.service",
    "dsh": "nixloom-dsh.service",
    "sillytavern": "nixloom-sillytavern.service",
    "all": "nixloom.target",
}


class GNUHelpFormatter(argparse.RawDescriptionHelpFormatter):
    """Render argparse help like a conventional GNU command."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        kwargs.setdefault("max_help_position", 30)
        super().__init__(*args, **kwargs)

    def start_section(self, heading: str | None) -> None:
        headings = {
            "positional arguments": "Arguments",
            "options": "Options",
            "commands": "Commands",
        }
        super().start_section(headings.get(heading, heading))

    def format_help(self) -> str:
        return super().format_help().replace("usage:", "Usage:", 1)


class GNUArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args: object, **kwargs: object) -> None:
        kwargs.setdefault("formatter_class", GNUHelpFormatter)
        # Python 3.14 colors argparse help by default. Keep output stable when
        # redirected, logged, tested, or run with an older Python release.
        if sys.version_info >= (3, 14):
            kwargs.setdefault("color", False)
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> None:
        if message.startswith("argument COMMAND: invalid choice: "):
            choice = message.removeprefix("argument COMMAND: invalid choice: ").split(
                " ", 1
            )[0]
            message = f"unknown command {choice}"
        self.exit(
            2,
            f"{self.prog}: {message}\nTry '{self.prog} --help' for more information.\n",
        )


@dataclass(frozen=True)
class ServiceSpec:
    name: str
    unit: str
    url: str
    accepted: frozenset[int] = frozenset({200})


@dataclass(frozen=True)
class ServiceReport:
    spec: ServiceSpec
    active: str
    sub: str
    health: str

    @property
    def state(self) -> str:
        if self.active == "failed":
            return "failed"
        if self.active in {"activating", "reloading"} or self.sub in {
            "auto-restart",
            "start",
        }:
            return "starting"
        if self.active != "active":
            return "stopped"
        return "ready" if self.health == "ok" else "unhealthy"


def _context(config_path: str | None = None) -> tuple[RuntimePaths, Config]:
    paths = RuntimePaths.from_environment(config_path)
    return paths, Config.load(paths)


def _unit_installed(name: str) -> bool:
    return (
        subprocess.run(
            ["systemctl", "--user", "cat", UNIT_NAMES[name]],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )


def _probe(
    url: str,
    accepted: frozenset[int] = frozenset({200}),
    *,
    timeout: float = 3,
) -> str:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return "ok" if response.status in accepted else f"HTTP {response.status}"
    except urllib.error.HTTPError as error:
        return "ok" if error.code in accepted else f"HTTP {error.code}"
    except (OSError, urllib.error.URLError):
        return "down"


def _service_specs(config: Config) -> list[ServiceSpec]:
    llama_port = config.integer("ports.llama", minimum=1)
    specs = [
        ServiceSpec(
            "runtime",
            UNIT_NAMES["runtime"],
            f"http://127.0.0.1:{llama_port}/health",
        )
    ]
    if _unit_installed("dsh"):
        port = config.integer("ports.dsh", 3080, minimum=1)
        specs.append(
            ServiceSpec(
                "dsh",
                UNIT_NAMES["dsh"],
                f"http://127.0.0.1:{port}/",
            )
        )
    if _unit_installed("sillytavern"):
        port = config.integer("ports.sillytavern", minimum=1)
        specs.append(
            ServiceSpec(
                "sillytavern",
                UNIT_NAMES["sillytavern"],
                f"http://127.0.0.1:{port}/",
            )
        )
    if config.boolean("images.enabled"):
        specs.append(
            ServiceSpec(
                "comfyui",
                UNIT_NAMES["runtime"],
                f"http://127.0.0.1:{config.integer('ports.comfyui', 8188, minimum=1)}/",
            )
        )
    return specs


def _unit_state(unit: str) -> tuple[str, str]:
    result = operations.systemctl(
        "show", unit, "-p", "ActiveState", "-p", "SubState", check=False
    )
    values = dict(
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
    )
    return values.get("ActiveState", "unknown"), values.get("SubState", "unknown")


def _service_report(spec: ServiceSpec, *, timeout: float = 3) -> ServiceReport:
    active, sub = _unit_state(spec.unit)
    health = (
        _probe(spec.url, spec.accepted, timeout=timeout)
        if active == "active"
        else "down"
    )
    return ServiceReport(spec, active, sub, health)


def _collect_reports(config: Config, *, timeout: float = 3) -> list[ServiceReport]:
    return [_service_report(spec, timeout=timeout) for spec in _service_specs(config)]


def _running_models(config: Config) -> list[str]:
    port = config.integer("ports.llama", minimum=1)
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/running", timeout=3
        ) as response:
            document = json.load(response)
    except (OSError, urllib.error.URLError, json.JSONDecodeError):
        return []
    running = document.get("running", []) if isinstance(document, dict) else []
    return [
        f"{item['model']} ({item.get('state', 'unknown')})"
        for item in running
        if isinstance(item, dict) and isinstance(item.get("model"), str)
    ]


def _configured_model_ready(config: Config) -> bool:
    prefix = f"{config.string('llm.id')} ("
    return any(item.startswith(prefix) for item in _running_models(config))


def _wait_for_endpoint(spec: ServiceSpec, *, timeout: int) -> None:
    started = time.monotonic()
    announced = False
    while time.monotonic() - started < timeout:
        report = _service_report(spec, timeout=1)
        if report.health == "ok":
            elapsed = time.monotonic() - started
            if announced:
                print(f" ready ({elapsed:.1f}s)", flush=True)
            return
        if report.state == "failed":
            if announced:
                print(" failed", flush=True)
            raise ConfigError(
                f"{spec.name} service failed; inspect `nixloom logs {spec.name}`"
            )
        if not announced and time.monotonic() - started >= 2:
            print(f"Waiting for {spec.name}...", end="", flush=True)
            announced = True
        time.sleep(1)
    if announced:
        print(" timeout", flush=True)
    raise ConfigError(
        f"{spec.name} did not become healthy within {timeout}s; "
        f"inspect `nixloom logs {spec.name}`"
    )


def _display_url(report: ServiceReport, config: Config) -> str:
    if report.spec.name == "dsh":
        return f"http://127.0.0.1:{config.integer('ports.dsh', 3080)}/"
    return report.spec.url.removesuffix("/health")


def _print_ready_endpoints(reports: list[ServiceReport], config: Config) -> None:
    width = max((len(report.spec.name) for report in reports), default=0)
    for report in reports:
        if report.state == "ready":
            print(f"  {report.spec.name:<{width}}  {_display_url(report, config)}")


def command_start(args: argparse.Namespace) -> int:
    paths, config = _context(args.config)
    verb = "restart" if args.restart else "start"
    specs = _service_specs(config)
    if args.dry_run:
        print(f"Plan: {verb} NixLoom")
        print("  services: " + ", ".join(spec.name for spec in specs))
        print(f"  model:    {config.string('llm.id')} (warm after start)")
        print("  network:  no downloads")
        print("Dry run: nothing changed.")
        return 0
    if not args.restart:
        current = _collect_reports(config)
        if (
            current
            and all(report.state == "ready" for report in current)
            and _configured_model_ready(config)
        ):
            print(f"NixLoom ready · {config.string('llm.id')}")
            _print_ready_endpoints(current, config)
            return 0
    action = "Restarting" if args.restart else "Starting"
    if any(spec.name == "dsh" for spec in specs):
        try:
            dsh.require_installed(config, paths)
        except ConfigError:
            print("Installing and preparing DSH frontend...", flush=True)
            dsh.install(config, paths)
    print(f"{action} NixLoom...", flush=True)
    try:
        operations.systemctl(verb, "nixloom.target")
        # Starting an already-active target does not retry a failed Wanted unit.
        # Explicitly start selected units to repair a partially failed stack.
        operations.systemctl("start", *(spec.unit for spec in specs))
        _wait_for_endpoint(specs[0], timeout=900)
        for spec in specs[1:]:
            _wait_for_endpoint(spec, timeout=60)
        reports = _collect_reports(config)
        unhealthy = [report.spec.name for report in reports if report.state != "ready"]
        if unhealthy:
            raise ConfigError("services are not ready: " + ", ".join(unhealthy))
    except BaseException:
        # Treat startup as an all-or-nothing operation: don't leave a service
        # reachable when another selected service failed to start or become healthy.
        for units in (("nixloom.target",), tuple(spec.unit for spec in specs)):
            try:
                operations.systemctl("stop", *units, check=False)
            except OSError:
                pass
        raise
    print("\nNixLoom ready")
    _print_ready_endpoints(reports, config)
    return 0


def command_status(args: argparse.Namespace) -> int:
    _, config = _context(args.config)
    reports = _collect_reports(config)
    ready = all(report.state == "ready" for report in reports)
    stopped = all(report.state == "stopped" for report in reports)
    models = _running_models(config) if reports and reports[0].state == "ready" else []
    model = ", ".join(models) if models else "unloaded"
    state = "ready" if ready else "stopped" if stopped else "degraded"
    print(f"NixLoom {state} · model: {model}\n")
    name_width = max([len("SERVICE"), *(len(report.spec.name) for report in reports)])
    state_width = max([len("STATE"), *(len(report.state) for report in reports)])
    print(f"{'SERVICE':<{name_width}}  {'STATE':<{state_width}}  URL")
    for report in reports:
        print(
            f"{report.spec.name:<{name_width}}  "
            f"{report.state:<{state_width}}  {_display_url(report, config)}"
        )
    if getattr(args, "verbose", False):
        systemd_width = max(
            [
                len("SYSTEMD"),
                *(len(report.active + "/" + report.sub) for report in reports),
            ]
        )
        print(f"\n{'SERVICE':<{name_width}}  {'SYSTEMD':<{systemd_width}}  HEALTH")
        for report in reports:
            print(
                f"{report.spec.name:<{name_width}}  "
                f"{report.active + '/' + report.sub:<{systemd_width}}  {report.health}"
            )
    if not ready:
        failures = [
            report
            for report in reports
            if report.state != "ready" and report.state != "stopped"
        ]
        print(
            "\n"
            + (
                f"Logs: nixloom logs {failures[0].spec.name}"
                if failures
                else "Start: nixloom start"
            )
        )
    return 0 if ready else 1


def command_stop(args: argparse.Namespace) -> int:
    _, config = _context(args.config)
    reports = [_service_report(spec, timeout=1) for spec in _service_specs(config)]
    if reports and all(report.state == "stopped" for report in reports):
        print("NixLoom is already stopped.")
        return 0
    print("Stopping NixLoom...", flush=True)
    operations.systemctl(
        "stop", *(spec.unit for spec in reversed(_service_specs(config)))
    )
    operations.systemctl("stop", "nixloom.target")
    print("NixLoom stopped.")
    return 0


def command_logs(args: argparse.Namespace) -> None:
    if args.service == "all":
        _, config = _context(args.config)
        units = [spec.unit for spec in _service_specs(config)]
    else:
        units = [UNIT_NAMES[args.service]]
    command = ["journalctl", "--user", "--lines", str(args.lines)]
    for unit in units:
        command.extend(["-u", unit])
    command.append("--follow" if args.follow else "--no-pager")
    os.execvp(command[0], command)


def command_config(args: argparse.Namespace) -> None:
    if args.config_action is None:
        args.help_parser.print_help()
        return
    paths = RuntimePaths.from_environment(args.config)
    if args.config_action == "init":
        target = paths.config_dir / "config.yaml"
        if target.exists():
            print(f"Config already exists: {target}")
            return
        source = (paths.share / "config.yaml") if paths.share else paths.config_file
        if not source.is_file():
            raise ConfigError(f"packaged config template not found: {source}")
        if args.dry_run:
            print(f"copy {source} -> {target} (0600)")
            return
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copy2(source, target)
        target.chmod(0o600)
        print(f"Created {target}")
        return
    config = Config.load(paths)
    llama = runtime.llama_command(
        config, paths, host="127.0.0.1", port=config.llama_backend_port()
    )
    if "sillytavern" in config.value:
        sillytavern.command(config)
    if "dsh" in config.value:
        dsh.managed_settings(config)
    if args.verbose:
        print(runtime.render_command(llama))
        if config.boolean("images.enabled"):
            print(runtime.render_command(comfy.command(config, paths)))
    print("Config and generated launch commands are valid.")


def command_service(args: argparse.Namespace) -> None:
    paths, config = _context(args.config)
    if args.service_name == "runtime":
        command = runtime.llama_command(
            config, paths, host="127.0.0.1", port=config.llama_backend_port()
        )
        if args.dry_run:
            print(runtime.render_command(command))
            return
        from . import gateway

        gateway.run(config, paths)
    elif args.service_name == "llama":
        command = runtime.llama_command(config, paths, host=args.host, port=args.port)
        if args.dry_run:
            print(runtime.render_command(command))
            return
        runtime.check_assets(command, config, paths)
        runtime.execute(command, paths)
    elif args.service_name == "comfyui":
        comfy.run(config, paths, dry_run=args.dry_run)
    elif args.service_name == "sillytavern":
        sillytavern.run(config, paths, dry_run=args.dry_run)
    elif args.service_name == "dsh":
        if args.prepare_only:
            dsh.install(config, paths, dry_run=args.dry_run)
        else:
            dsh.run(config, paths, dry_run=args.dry_run)


def command_dsh(args: argparse.Namespace) -> None:
    paths, config = _context(args.config)
    dsh.invoke(config, paths, args.arguments)


def command_backup(args: argparse.Namespace) -> None:
    paths, config = _context(args.config)
    if args.destination == "restore":
        if not args.archive:
            raise ConfigError("usage: nixloom backup restore ARCHIVE [--dry-run]")
        archive = Path(args.archive)
        if args.dry_run:
            count, size = operations.restore_backup(
                archive, config, paths, dry_run=True
            )
            print(
                f"would merge {count} files ({operations.human_size(size)}) from {archive}"
            )
            print(
                "current config.yaml is kept; matching files are replaced, "
                "other current files are kept"
            )
            return

        running = (
            operations.systemctl(
                "is-active", "--quiet", "nixloom.target", check=False
            ).returncode
            == 0
        )
        try:
            if running:
                print("Stopping NixLoom for a consistent restore...", flush=True)
                operations.systemctl("stop", "nixloom.target")
            safety = operations.create_backup(
                config, paths, Path.home() / "backups/nixloom"
            )
            print(f"Current data saved first: {safety}", flush=True)
            count, size = operations.restore_backup(archive, config, paths)
        finally:
            if running:
                print("Restoring NixLoom services...", flush=True)
                operations.systemctl("start", "nixloom.target")
        print(f"merged {count} files ({operations.human_size(size)}) from {archive}")
        return
    if args.archive:
        raise ConfigError("use: nixloom backup restore ARCHIVE")
    destination = Path(
        args.destination
        or os.environ.get("NIXLOOM_BACKUP_DIR", Path.home() / "backups/nixloom")
    )
    running = (
        operations.systemctl(
            "is-active", "--quiet", "nixloom.target", check=False
        ).returncode
        == 0
    )
    if args.dry_run:
        print(
            f"backup config and user data (DSH, SillyTavern, ComfyUI) -> {destination}"
        )
        print(f"temporarily stop running stack: {str(running).lower()}")
        return
    try:
        if running:
            print("Stopping NixLoom for a consistent snapshot...", flush=True)
            operations.systemctl("stop", "nixloom.target")
        print(f"Creating backup in {destination}...", flush=True)
        archive = operations.create_backup(config, paths, destination)
    finally:
        if running:
            print("Restoring NixLoom services...", flush=True)
            operations.systemctl("start", "nixloom.target")
    print(f"backup written: {archive}")


def parser() -> argparse.ArgumentParser:
    root = GNUArgumentParser(
        prog="nixloom",
        usage="%(prog)s [OPTION]... COMMAND [ARG]...",
        description="NixLoom — one local-AI control surface",
        epilog="""Examples:
  nixloom start                 Start the stack and load the configured model
  nixloom status                Show services, model state and URLs
  nixloom logs dsh -f            Follow the DSH journal

Run 'nixloom COMMAND --help' for details about a command.""",
    )
    root.add_argument(
        "-c", "--config", metavar="FILE", help="use FILE instead of the default config"
    )
    root.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    root.set_defaults(handler=lambda _: root.print_help())
    commands = root.add_subparsers(
        dest="command", required=False, title="Commands", metavar="COMMAND"
    )

    for name, help_text in (
        ("start", "Start services and load the configured LLM"),
        ("restart", "Restart services and reload the configured LLM"),
    ):
        item = commands.add_parser(
            name,
            help=help_text,
            description=help_text + ".",
            usage="%(prog)s [OPTION]...",
        )
        item.add_argument("--dry-run", action="store_true", help="show the plan only")
        item.set_defaults(handler=command_start, restart=name == "restart")
    commands.add_parser(
        "stop",
        help="Stop every NixLoom service",
        description="Stop every NixLoom service.",
        usage="%(prog)s",
    ).set_defaults(handler=command_stop)
    status = commands.add_parser(
        "status",
        help="Show services, model state and URLs",
        description="Show NixLoom systemd services status, running model, and Web UI URLs.",
        usage="%(prog)s [OPTION]...",
        epilog="""Examples:
  nixloom status                Show current service state and model
  nixloom status --verbose      Include systemd active states and diagnostics""",
    )
    status.add_argument(
        "--verbose", action="store_true", help="include service diagnostics"
    )
    status.set_defaults(handler=command_status)
    logs = commands.add_parser(
        "logs",
        help="Read one service or the combined journal",
        description="Read one service or the combined NixLoom systemd journal.",
        usage="%(prog)s [OPTION]... [SERVICE]",
        epilog="""Examples:
  nixloom logs                  Show the last 100 log lines from all NixLoom services
  nixloom logs dsh -f           Follow the DSH frontend logs in real time
  nixloom logs runtime -n 50    Show the last 50 entries from the LLM/ComfyUI runtime""",
    )
    logs.add_argument(
        "service",
        choices=UNIT_NAMES,
        nargs="?",
        default="all",
        metavar="SERVICE",
        help="runtime, dsh, sillytavern, or all (default: all)",
    )
    logs.add_argument("-f", "--follow", action="store_true", help="follow new entries")
    logs.add_argument(
        "-n",
        "--lines",
        type=int,
        default=100,
        metavar="N",
        help="show the last N entries (default: 100)",
    )
    logs.set_defaults(handler=command_logs)

    config = commands.add_parser(
        "config",
        help="Initialize or validate configuration",
        description="Initialize or validate the NixLoom configuration file.",
        usage="%(prog)s ACTION [OPTION]...",
        epilog="""Actions:
  check        Validate configuration syntax and inspect launch commands
  init         Create a default configuration template if missing

Examples:
  nixloom config check          Validate config.yaml
  nixloom config check --verbose Show full generated llama-server / comfyui commands
  nixloom config init           Initialize default config.yaml""",
    )
    config.add_argument(
        "config_action",
        choices=("check", "init"),
        nargs="?",
        metavar="ACTION",
        help="check (validate syntax and plans) or init (scaffold default config)",
    )
    config.add_argument(
        "--verbose", action="store_true", help="show generated launch commands"
    )
    config.add_argument("--dry-run", action="store_true", help="show changes only")
    config.set_defaults(handler=command_config, help_parser=config)

    models = commands.add_parser(
        "models",
        help="List, verify, or download model assets",
        description="Inspect, verify integrity, or download model assets defined in configuration.",
        usage="%(prog)s [list|check|pull] [OPTION]... [ASSET]...",
        epilog="""Commands:
  list                 List model assets, showing download status and sizes (default)
  check, verify        Verify integrity (size and SHA-256 digest) of model files
  pull, download       Download missing model files

Options:
  -a, --all            When listing, show all assets defined in catalog instead of only active ones

Examples:
  nixloom models                       # List all models required by active config
  nixloom models list -a               # List all catalog assets defined in config.yaml
  nixloom models check                 # Verify integrity of active models
  nixloom models pull                  # Download all missing models for active config
  nixloom models pull z_image_turbo_nvfp4  # Download only a specific model""",
    )
    models.add_argument(
        "models_action",
        choices=("list", "check", "verify", "pull", "download"),
        nargs="?",
        default="list",
        metavar="COMMAND",
        help="list (default), check (or verify), pull (or download)",
    )
    models.add_argument(
        "assets",
        nargs="*",
        metavar="ASSET",
        help="specific asset key(s) to check or pull (default: all active models)",
    )
    models.add_argument(
        "-a",
        "--all",
        action="store_true",
        help="for 'list', include inactive catalog assets",
    )

    def models_handler(args: argparse.Namespace) -> None:
        paths, loaded = _context(args.config)
        action_name = args.models_action
        if action_name == "list":
            operations.list_models(loaded, paths, all_assets=args.all)
            return

        action = (
            operations.check_models
            if action_name in ("check", "verify")
            else operations.download_models
        )
        raise SystemExit(0 if action(loaded, paths, args.assets) else 1)

    models.set_defaults(handler=models_handler)

    frontend = commands.add_parser(
        "dsh",
        help="Invoke the managed DSH frontend",
        description="Invoke the managed DSH (DeepShell) interactive terminal frontend.",
        usage="%(prog)s [ARG]...",
        epilog="""Examples:
  nixloom dsh                   Launch DSH interactive terminal
  nixloom dsh --help            Show DSH frontend options""",
    )
    frontend.add_argument(
        "arguments",
        nargs=argparse.REMAINDER,
        metavar="ARG",
        help="arguments forwarded directly to the DSH executable",
    )
    frontend.set_defaults(handler=command_dsh)

    backup = commands.add_parser(
        "backup",
        help="Back up or restore private application data",
        description=(
            "Create a consistent backup archive, or restore/merge an archive into "
            "current user data (DSH, SillyTavern, ComfyUI state). "
            "Restore replaces matching files and preserves current files absent from the archive."
        ),
        usage="%(prog)s [OPTION]... [DESTINATION] | restore ARCHIVE",
        epilog="""Examples:
  nixloom backup                        Create backup in ~/backups/nixloom/
  nixloom backup /path/to/backup/dir    Create backup in custom directory
  nixloom backup --dry-run              Show backup plan without stopping services
  nixloom backup restore archive.tar.gz Restore from an existing backup archive""",
    )
    backup.add_argument(
        "destination",
        nargs="?",
        metavar="DESTINATION",
        help="backup directory, or the word 'restore'",
    )
    backup.add_argument(
        "archive", nargs="?", metavar="ARCHIVE", help="archive to merge"
    )
    backup.add_argument("--dry-run", action="store_true", help="show the plan only")
    backup.set_defaults(handler=command_backup)

    return root


def service_parser() -> argparse.ArgumentParser:
    """Parser for the deliberately hidden systemd process entry point."""
    service = GNUArgumentParser(
        prog="nixloom __service",
        usage="%(prog)s NAME [OPTION]...",
        description="Internal NixLoom service entry point.",
    )
    service.add_argument(
        "service_name",
        choices=("runtime", "llama", "comfyui", "dsh", "sillytavern"),
        metavar="NAME",
    )
    service.add_argument("--host", default="127.0.0.1", metavar="ADDRESS")
    service.add_argument("--port", metavar="PORT")
    service.add_argument("--dry-run", action="store_true")
    service.add_argument("--prepare-only", action="store_true")
    service.set_defaults(handler=command_service, config=None)
    return service


def main() -> int:
    try:
        argv = sys.argv[1:]
        args = (
            service_parser().parse_args(argv[1:])
            if argv[:1] == ["__service"]
            else parser().parse_args(argv)
        )
        result = args.handler(args)
        return result if isinstance(result, int) else 0
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except BrokenPipeError:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)
        return 141
    except (
        ConfigError,
        OSError,
        subprocess.CalledProcessError,
        urllib.error.URLError,
    ) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except Exception as error:
        if os.environ.get("NIXLOOM_DEBUG"):
            raise
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
