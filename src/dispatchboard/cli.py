"""``dispatch``: command-line interface for workers, managers and operators.

Exit codes: 0 success, 1 error (or, for ``simulate``, a safety violation), 2 usage error,
3 conflict (HTTP 409: claim rejected, write fenced, stale revision, invalid transition),
4 ``simulate`` could not complete the experiment (the result proves nothing either way).
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import struct
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, TextIO

from .auth import TokenRegistry, config_entry, demo_token_table, new_token
from .config import DEMO_DB, Settings, default_port, default_url
from .models import ExpiryPolicy, Role
from .textsafe import safe_text

EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_CONFLICT = 3
EXIT_INCOMPLETE = 4
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class _UsageError(Exception):
    """A combination of arguments argparse cannot express."""


def _enable_windows_ansi() -> None:  # pragma: no cover - Windows only
    if os.name != "nt":
        return
    try:
        import ctypes

        kernel32 = getattr(ctypes, "windll").kernel32  # noqa: B009 - attribute only on Windows
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def _use_color(choice: str, stream: TextIO) -> bool:
    if choice == "always":
        return True
    if choice == "never" or os.environ.get("NO_COLOR"):
        return False
    return hasattr(stream, "isatty") and stream.isatty()


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _fail(message: str, code: int = EXIT_ERROR) -> int:
    print(f"error: {safe_text(message)}", file=sys.stderr)
    return code


def _task_line(t: dict[str, Any]) -> str:
    lease = t.get("lease")
    owner = f"{lease['owner']} ({lease['seconds_left']:.0f}s)" if lease and lease["live"] else ""
    ack = " [needs ack]" if t.get("needs_ack") else ""
    return safe_text(
        f"#{t['id']:<5} {t['status']:<8} p{t['priority']:<2} gen {t['generation']:<3}"
        f" rev {t['revision']:<3} {owner:<22} {t['title']}{ack}"
    )


# ----------------------------------------------------------------------------------------
# database files: never touch what this project did not create


def _alias_problem(path: str) -> str | None:
    """A path that is a symbolic link or one of several hard links to a file, or that goes
    through a linked directory, is an alias: recreating it could destroy a file that lives (or
    is known) elsewhere."""
    p = Path(path)
    if p.is_symlink():
        return f"{path} is a symbolic link; refusing to recreate it (use the real path)"
    absolute = os.path.normcase(os.path.abspath(path))
    if os.path.normcase(os.path.realpath(path)) != absolute:
        return f"{path} goes through a linked directory; refusing to recreate it (use the real one)"

    if p.exists() and p.stat().st_nlink > 1:
        return f"{path} has other hard links; refusing to recreate it"
    for suffix in ("-wal", "-shm"):
        side = Path(path + suffix)
        if side.is_symlink() or (side.exists() and side.stat().st_nlink > 1):
            return f"{side} is a link; refusing to recreate {path}"
    return None


def _reset_problem(path: str) -> str | None:
    """Why ``path`` must not be deleted, or ``None``. Checked right before deleting."""
    from .storage.sqlite import has_board_markers, inspect_database

    if _alias_problem(path):
        return _alias_problem(path)
    if inspect_database(path) != "board":
        return f"{path} is not a dispatch board database; not deleting it"
    if not has_board_markers(path):
        return (
            f"{path} is a board database of the first release, which carries no ownership"
            " markers; it can be opened (and is migrated then) but is never reset. Delete it"
            " yourself if you really want a fresh one"
        )
    # A write-ahead log with content or a rollback journal holds data that may not belong to
    # this file (nothing in it names its database): never decide about it automatically.
    wal, journal = Path(path + "-wal"), Path(path + "-journal")
    if (wal.exists() and wal.stat().st_size > 0) or journal.exists():
        busy = wal if wal.exists() else journal
        return (
            f"{busy} exists (the board may be open, or the file is not ours); stop every"
            " process using the board and try again"
        )
    return None


def _shm_is_sqlite_index(shm: Path) -> bool:
    """``shm`` holds an initialized SQLite WAL index header: two identical 48-byte copies with
    SQLite's version, the initialized flag and a valid checksum. Leading magic bytes alone do
    not establish that; nothing less is taken as SQLite's own file next to the board."""
    with shm.open("rb", buffering=0) as fh:  # unbuffered: see storage.sqlite._sidecars_belong
        head = fh.read(96)
    if len(head) < 96 or head[:48] != head[48:96] or head[12] != 1:
        return False
    for order in ("<", ">"):
        words = struct.unpack(f"{order}12I", head[:48])
        if words[0] != 3007000:
            continue
        s1 = s2 = 0
        for i in range(0, 10, 2):
            s1 = (s1 + words[i] + s2) & 0xFFFFFFFF
            s2 = (s2 + words[i + 1] + s1) & 0xFFFFFFFF
        return (s1, s2) == words[10:12]
    return False


def _shm_problem(path: str) -> str | None:
    """A nonempty ``-shm`` that is not an SQLite index. Checked before anything opens ``path``:
    nothing in such a file names its database, and opening the board would let SQLite rewrite
    it."""
    shm = Path(path + "-shm")
    if shm.exists() and (
        not shm.is_file() or (shm.stat().st_size > 0 and not _shm_is_sqlite_index(shm))
    ):
        return (
            f"{shm} is not an SQLite index (nothing in it names its database); refusing to"
            " reset the board. Move that file away yourself if it is not needed"
        )
    return None


def _remove_board_db(path: str) -> None:
    """Delete a board database. Only after :func:`_reset_problem` found nothing."""
    problem = _reset_problem(path) or _shm_problem(path)
    if problem:
        raise RuntimeError(problem)
    for suffix in ("", "-wal", "-shm"):  # the sidecars are empty or an index (see above)
        candidate = Path(path + suffix)
        if candidate.exists():
            candidate.unlink()


DbPlan = Literal["fresh", "existing"]


def _prepare_db(path: str, *, reset: bool) -> tuple[DbPlan, str | None]:
    """Decide what to do with ``path`` before seeding: ``("fresh", None)`` to seed a new
    database, ``("existing", None)`` for a board database that is kept as it is, or an error.

    Nothing that exists is ever deleted or recreated unless ``reset`` is given **and** the file
    is a board database carrying the application id and the ``board_meta`` owner row, with no
    sidecar files and no path alias. The schema fingerprint only decides whether an existing
    file may be opened (and migrated); it never authorizes a deletion.
    """
    from .storage.sqlite import inspect_database

    alias = _alias_problem(path)
    if alias:
        return "fresh", alias
    if reset and _shm_problem(path):  # before anything opens the file
        return "fresh", _shm_problem(path)
    kind = inspect_database(path)
    if kind in {"missing", "empty"}:
        return "fresh", None
    if kind == "foreign":
        return "fresh", (
            f"{path} (or a -wal/-shm file next to it) exists and is not a dispatch board"
            " database; refusing to touch it (choose another --db path)"
        )
    if not reset:
        return "existing", None
    problem = _reset_problem(path)
    if problem:
        return "fresh", problem
    try:
        _remove_board_db(path)
    except PermissionError as exc:  # Windows refuses to delete a file another process has open
        return "fresh", (
            f"{exc.filename or path} is in use (the board may be open in another process); stop"
            " every process using the board and try again"
        )
    return "fresh", None


def _open_service(db: str) -> Any:
    from .service import DispatchService
    from .storage.sqlite import SqliteRepository

    return DispatchService(SqliteRepository(db))


def _seed_db(db: str, tasks: int, seed: int, out: TextIO) -> str:
    from .clock import FakeClock
    from .seed import HISTORY_START, generate_history, summarize
    from .service import DispatchService
    from .storage.sqlite import SqliteRepository

    repo = SqliteRepository(db)
    try:
        clock = FakeClock(HISTORY_START)
        service = DispatchService(repo, clock)
        summary = generate_history(service, clock, n_tasks=tasks, seed=seed)
    finally:
        repo.close()
    text = summarize(summary)
    out.write(text + "\n")
    return text


# ----------------------------------------------------------------------------------------
# server-side commands


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .api import create_app
    from .storage.sqlite import ForeignDatabaseError

    settings = Settings.from_env()
    if args.host:
        settings.host = args.host
    if args.port:
        settings.port = args.port
    if args.reaper_interval is not None:
        settings.reaper_interval = args.reaper_interval
    if args.expiry_policy:
        settings.expiry_policy = ExpiryPolicy(args.expiry_policy)
    if args.tokens_file:
        settings.tokens = TokenRegistry.from_file(args.tokens_file)
    if args.demo or args.demo_tokens:
        if settings.host not in LOOPBACK_HOSTS and not args.allow_remote_demo:
            return _fail(
                f"demo tokens are public; refusing to bind {settings.host}. Demo mode listens on"
                " loopback only unless you pass --allow-remote-demo",
                EXIT_USAGE,
            )
        settings.tokens = TokenRegistry.demo()
        settings.demo = True
    if args.demo:
        settings.public_read = True
        settings.demo_live = not args.no_live
        settings.db_path = args.db or DEMO_DB
        plan, problem = _prepare_db(settings.db_path, reset=args.reset)
        if problem:
            return _fail(problem)
        if plan == "existing":
            print(
                f"using the existing demo database {settings.db_path} (pass --reset to start"
                " from a freshly seeded one)"
            )
        elif args.seed_tasks > 0:
            print(f"seeding demo history ({args.seed_tasks} tasks, seed {args.seed}) ...")
            _seed_db(settings.db_path, args.seed_tasks, args.seed, sys.stdout)
    elif args.db:
        settings.db_path = args.db
    if args.public_read:
        settings.public_read = True
    if len(settings.tokens) == 0 and not args.quiet:
        print(
            "warning: no API tokens configured (set DISPATCH_TOKENS_FILE); only reads will work",
            file=sys.stderr,
        )

    shown = "127.0.0.1" if settings.host in {"0.0.0.0", "::"} else settings.host
    url = f"http://{shown}:{settings.port}"
    try:
        app = create_app(settings)
    except ForeignDatabaseError as exc:
        return _fail(str(exc))
    if not args.quiet:
        print()
        print("agent-dispatch-board")
        print(f"  board    {url}/")
        print(f"  api docs {url}/docs")
        print(f"  database {settings.db_path}")
        if settings.demo:
            # The CLI never prints a token, not even the public demo ones: only who they are.
            agents = ", ".join(f"{agent} ({role})" for agent, role, _ in demo_token_table())
            print(f"  demo agents {agents}")
            print("  their fake tokens are demo-<agent>-token-not-secret (README, Quickstart)")
            print()
            print(f"  try: export DISPATCH_URL={url} DISPATCH_TOKEN=<a demo token>")
            print("       uv run dispatch list")
            print(f"       uv run dispatch simulate --scenario chaos --url {url}")
        print()
        sys.stdout.flush()
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level="warning",
        access_log=False,
        timeout_graceful_shutdown=2,
    )
    return 0


def cmd_seed(args: argparse.Namespace) -> int:
    db = args.db or DEMO_DB
    plan, problem = _prepare_db(db, reset=args.reset)
    if problem:
        return _fail(problem)
    if plan == "existing":
        return _fail(f"{db} already holds a board database; pass --reset to replace it")
    _seed_db(db, args.tasks, args.seed, sys.stdout)
    print(f"database: {db}")
    return 0


def cmd_eval(args: argparse.Namespace) -> int:
    from .evals import compute_metrics, report_from_dict, to_json, to_markdown
    from .storage.sqlite import ForeignDatabaseError, inspect_database

    if args.url:
        from .client import DispatchClient

        with DispatchClient(args.url, args.token or os.environ.get("DISPATCH_TOKEN")) as client:
            report = report_from_dict(client.metrics())
    else:
        db = args.db or os.environ.get("DISPATCH_DB") or DEMO_DB
        kind = inspect_database(db)
        if kind == "missing":
            if not args.demo_data:
                return _fail(
                    f"database {db} does not exist (start the demo with `dispatch serve --demo`,"
                    " or pass --demo-data to generate a synthetic history there)"
                )
            print(f"{db} not found; generating a synthetic history (seed 42)", file=sys.stderr)
            _seed_db(db, 2000, 42, sys.stderr)
        elif kind == "foreign":
            return _fail(f"{db} is not a dispatch board database")
        try:
            service = _open_service(db)
        except ForeignDatabaseError as exc:  # pragma: no cover - raced with the check above
            return _fail(str(exc))
        try:
            report = compute_metrics(
                service.repo.iter_events(),
                legacy_through=service.repo.event_formats().second_through,
            )
        finally:
            service.repo.close()
    text = to_markdown(report) if args.format == "md" else to_json(report)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"wrote {args.output}")
    else:
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
    return 0


def cmd_simulate(args: argparse.Namespace) -> int:
    _enable_windows_ansi()
    color = _use_color(args.color, sys.stdout)
    if args.compare:
        from .sim.compare import print_comparison, run_comparison

        comparison = run_comparison(trials=args.trials, seed=args.seed)
        print_comparison(comparison, sys.stdout, color=color)
        return 0 if comparison.fencing_protected else EXIT_ERROR

    from .sim.chaos import ChaosConfig, ensure_server, run_chaos

    url = args.url or default_url()
    try:
        with ensure_server(url, spawn=not args.no_spawn) as live_url:
            cfg = ChaosConfig(
                url=live_url,
                agents=args.agents,
                tasks=args.tasks,
                ttl=args.ttl,
                pause=args.pause,
                pace=args.pace,
                seed=args.seed,
                color=color,
            )
            result = run_chaos(cfg)
    except ValueError as exc:
        return _fail(str(exc), EXIT_USAGE)
    except RuntimeError as exc:
        return _fail(str(exc))
    if result.outcome == "ok":
        return 0
    return EXIT_ERROR if result.outcome == "safety_violation" else EXIT_INCOMPLETE


def cmd_mcp(_: argparse.Namespace) -> int:
    from .mcp_server import main as mcp_main

    mcp_main()
    return 0


def _read_secret(prompt: str) -> str:
    """Read a secret without putting it on the command line (hidden prompt or stdin)."""
    if sys.stdin.isatty():
        return getpass.getpass(prompt)
    return sys.stdin.readline().strip()


def cmd_token(args: argparse.Namespace) -> int:
    if args.token_cmd == "new":
        # The token goes into a new file readable by its owner only, never to the terminal
        # (scrollback, logs and screen sharing keep what is printed).
        target = Path(args.out or f"{args.agent}.token")
        if target.exists() or target.is_symlink():
            return _fail(f"{target} already exists; choose another --out", EXIT_USAGE)
        token = new_token()
        entry = config_entry(args.agent, Role(args.role), token)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token + "\n")
        print(f"token for {args.agent} written to {target} (only its owner may read it)")
        print("config entry for DISPATCH_TOKENS_FILE (it holds only the token's sha256):")
        print(json.dumps(entry))
        return 0
    from .auth import hash_token

    secret = _read_secret("token to hash: ")
    if not secret:
        return _fail("no token given on stdin", EXIT_USAGE)
    print(hash_token(secret))
    return 0


# ----------------------------------------------------------------------------------------
# API client commands


def _api_token(args: argparse.Namespace) -> str | None:
    """--token-stdin, else --token (visible in process listings), else DISPATCH_TOKEN."""
    if getattr(args, "token_stdin", False):
        line = sys.stdin.readline().strip()
        if not line:
            raise _UsageError("--token-stdin: no token on stdin")
        return line
    token: str | None = args.token or os.environ.get("DISPATCH_TOKEN")
    return token


def _client(args: argparse.Namespace) -> Any:
    from .client import DispatchClient

    return DispatchClient(args.url or default_url(), _api_token(args))


def cmd_api(args: argparse.Namespace) -> int:
    import httpx

    from .client import ApiError, ConflictError

    try:
        with _client(args) as c:
            result = _dispatch_api(args, c)
    except _UsageError as exc:
        return _fail(str(exc), EXIT_USAGE)
    except ConflictError as exc:
        print(f"conflict: {safe_text(exc.problem.get('detail', exc))}", file=sys.stderr)
        if args.json:
            _print_json(exc.problem)
        return EXIT_CONFLICT
    except ApiError as exc:
        print(f"error {exc.status}: {safe_text(exc.problem.get('detail', exc))}", file=sys.stderr)
        return EXIT_ERROR
    except (httpx.TransportError, OSError) as exc:
        print(f"error: cannot reach the board ({safe_text(exc)})", file=sys.stderr)
        return EXIT_ERROR
    if args.json:
        _print_json(result)
    elif isinstance(result, dict) and "items" in result:
        for item in result["items"]:
            print(_task_line(item))
        print(f"({len(result['items'])} of {result['total']})")
    elif isinstance(result, dict) and "replay" in result and "status" not in result:
        replay = result["replay"]
        print(
            safe_text(
                f"replayed: this key was used at {replay['recorded_at']}, before outcomes were"
                " stored; its original outcome is not available. The task now:"
            )
        )
        print(_task_line(replay["current"]))
    elif isinstance(result, dict) and "status" in result and "title" in result:
        if result.get("replay"):
            print(
                safe_text(
                    f"replayed: the original outcome, recorded at {result['replay']['recorded_at']}"
                    " (nothing was done again):"
                )
            )
        print(_task_line(result))
        if result.get("replay"):
            print("the task now:")
            print(_task_line(result["replay"]["current"]))

        if args.command == "show":
            if result.get("completion_event_id") is not None:
                print(
                    safe_text(
                        f"completion {result['completion_event_id']} (revision"
                        f" {result['completed_revision']}); verdict"
                        f" {result.get('review_state') or 'none'}"
                        f" ({result.get('review_method') or '-'})"
                    )
                )
            print()
            print(safe_text(result["body"], multiline=True))
            print()
            for ev in result.get("events", [])[-15:]:
                data = json.dumps(ev["data"], ensure_ascii=False)[:90]
                print(safe_text(f"  {ev['ts'][:19]}  {ev['actor']:<10} {ev['type']:<15} {data}"))
    else:
        _print_json(result)
    return 0


def _body_arg(args: argparse.Namespace) -> str | None:
    if args.body_file:
        text: str = Path(args.body_file).read_text(encoding="utf-8")
        return text
    body: str | None = args.body
    return body


def _dispatch_api(args: argparse.Namespace, c: Any) -> Any:
    cmd = args.command
    if cmd == "whoami":
        return c.whoami()
    if cmd == "list":
        return c.list_tasks(
            status=args.status,
            label=args.label,
            owner=args.owner,
            order=args.order,
            limit=args.limit,
        )
    if cmd == "show":
        return c.get_task(args.task_id)
    if cmd == "create":
        return c.create_task(
            args.title,
            _body_arg(args) or "",
            priority=args.priority,
            labels=args.label,
            acceptance=args.acceptance,
            idempotency_key=args.idempotency_key,
        )
    if cmd == "revise":
        body = _body_arg(args)
        if args.idempotency_key and (
            args.expected_revision is None or args.title is None or body is None
        ):
            # A retry must send the same request: nothing may be read from the task, which the
            # first attempt may already have changed.
            raise _UsageError(
                "revise --idempotency-key needs --expected-revision, --title and --body (or"
                " --body-file): a keyed retry must not depend on the task's current state"
            )
        current: Any = {}
        if args.expected_revision is None or args.title is None or body is None:
            current = c.get_task(args.task_id, events_limit=1)
        return c.revise_task(
            args.task_id,
            args.title if args.title is not None else current["title"],
            body if body is not None else current["body"],
            expected_revision=args.expected_revision
            if args.expected_revision is not None
            else current["revision"],
            reopen=args.reopen,
            expected_completion=args.completion,
            expected_generation=args.expected_generation,
            idempotency_key=args.idempotency_key,
        )
    if cmd == "claim":
        return c.claim(
            args.task_id,
            ttl_seconds=args.ttl,
            force=args.force,
            expected_completion=args.completion,
        )
    if cmd == "renew":
        return c.renew(args.task_id, args.gen, ttl_seconds=args.ttl)
    if cmd == "ack":
        return c.acknowledge(args.task_id, args.gen, args.revision)
    if cmd == "progress":
        return c.progress(args.task_id, args.gen, percent=args.percent, message=args.message)
    if cmd in {"done", "fail", "block", "unblock"}:
        status = {"done": "done", "fail": "failed", "block": "blocked", "unblock": "running"}[cmd]
        revision = args.revision
        return c.set_status(args.task_id, args.gen, status, message=args.message, revision=revision)
    if cmd == "note":
        return c.note(args.task_id, args.gen, args.text)
    if cmd == "artifact":
        return c.artifact(args.task_id, args.gen, name=args.name, uri=args.uri, sha256=args.sha256)
    if cmd == "release":
        return c.release(args.task_id, args.gen, reason=args.reason)
    if cmd == "force":
        return c.force_takeover(
            args.task_id,
            args.reason,
            agent=args.agent,
            ttl_seconds=args.ttl,
            expected_completion=args.completion,
            idempotency_key=args.idempotency_key,
        )
    if cmd == "review":
        check = None
        if args.trusted_check:
            if args.artifact_sha256 is None or args.exit_code is None or not args.check_command:
                raise _UsageError(
                    "--trusted-check needs --artifact-sha256, --check-command and --exit-code"
                )
            check = {
                "name": args.trusted_check,
                "artifact_sha256": args.artifact_sha256,
                "command": args.check_command,
                "exit_code": args.exit_code,
                "output_sha256": args.output_sha256,
                "suite_sha256": args.suite_sha256,
            }
        return c.review(
            args.task_id,
            args.verdict,
            reason=args.reason,
            expected_completion=args.completion,
            reopen=not args.no_reopen,
            trusted_check=check,
            idempotency_key=args.idempotency_key,
        )
    if cmd == "check":
        return c.check(
            args.task_id,
            expected_completion=args.completion,
            reopen=not args.no_reopen,
            idempotency_key=args.idempotency_key,
        )
    if cmd == "metrics":
        return c.metrics()
    raise AssertionError(cmd)  # pragma: no cover


# ----------------------------------------------------------------------------------------
# parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dispatch",
        description="Shared task board for AI coding agents (leases + fencing tokens).",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def api_parser(name: str, help_text: str, *, keyed: bool = False) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text)
        if keyed:
            p.add_argument(
                "--idempotency-key",
                help="run this command at most once: repeating it with the same key (for example"
                " after a timeout) returns the original outcome instead of acting again",
            )
        p.add_argument("--url", help="board URL (env DISPATCH_URL)")
        p.add_argument(
            "--token",
            help="API token (prefer DISPATCH_TOKEN or --token-stdin: arguments are visible in"
            " shell history and process listings)",
        )
        p.add_argument(
            "--token-stdin",
            action="store_true",
            help="read the API token from the first line of stdin",
        )
        p.add_argument("--json", action="store_true", help="print raw JSON")
        p.set_defaults(func=cmd_api)
        return p

    p = sub.add_parser("serve", help="run the API server and web UI")
    p.add_argument("--host", help="bind address (default 127.0.0.1)")
    p.add_argument("--port", type=int, help=f"port (default {default_port()}, env DISPATCH_PORT)")
    p.add_argument("--db", help="SQLite database path (env DISPATCH_DB)")
    p.add_argument(
        "--demo",
        action="store_true",
        help=f"seed a demo database (default {DEMO_DB}) unless one is there, run a live crew,"
        " accept the fake demo tokens",
    )
    p.add_argument(
        "--reset",
        action="store_true",
        help="with --demo: replace an existing board database (only one carrying this"
        " project's markers) with a freshly seeded one; without it an existing one is reused",
    )
    p.add_argument("--demo-tokens", action="store_true", help="accept the fake demo tokens")
    p.add_argument(
        "--allow-remote-demo",
        action="store_true",
        help="let demo mode (public fake tokens) bind a non-loopback address",
    )
    p.add_argument("--seed-tasks", type=int, default=2000, help="demo history size")
    p.add_argument("--seed", type=int, default=42, help="demo history seed")
    p.add_argument("--no-live", action="store_true", help="demo without the live crew")
    p.add_argument("--public-read", action="store_true", help="allow unauthenticated reads")
    p.add_argument("--reaper-interval", type=float, help="seconds between reaper scans")
    p.add_argument("--expiry-policy", choices=[e.value for e in ExpiryPolicy])
    p.add_argument("--tokens-file", help="token config file (env DISPATCH_TOKENS_FILE)")
    p.add_argument("--quiet", action="store_true", help="no banner")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("seed", help="generate a synthetic history through the domain service")
    p.add_argument("--tasks", type=int, default=2000)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--db", help=f"database path (default {DEMO_DB})")
    p.add_argument("--reset", action="store_true", help="replace an existing board database")
    p.set_defaults(func=cmd_seed)

    p = sub.add_parser("eval", help="per-agent metrics from the event log")
    p.add_argument("--format", choices=["json", "md"], default="json")
    p.add_argument("--db", help=f"database path (default {DEMO_DB}, env DISPATCH_DB)")
    p.add_argument(
        "--demo-data",
        action="store_true",
        help="if the database does not exist, generate a synthetic history there first",
    )
    p.add_argument("--url", help="read metrics from a running board instead of a database")
    p.add_argument("--token", help="API token when using --url (prefer DISPATCH_TOKEN)")
    p.add_argument("--output", "-o", help="write to a file")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("simulate", help="run the multi-process failure simulator")
    p.add_argument("--scenario", choices=["chaos"], default="chaos")
    p.add_argument(
        "--compare",
        action="store_true",
        help="run the scripted paused-worker scenario with and without fencing (isolated,"
        " in-process, no server) and print a comparison table",
    )
    p.add_argument("--trials", type=int, default=40, help="with --compare: repetitions")
    p.add_argument("--url", help="board URL; a private server is started if none answers")
    p.add_argument("--no-spawn", action="store_true", help="never start a private server")
    p.add_argument("--agents", type=int, default=5)
    p.add_argument("--tasks", type=int, default=8)
    p.add_argument("--ttl", type=float, default=2.0, help="lease TTL of the pausing agent (s)")
    p.add_argument("--pause", type=float, default=5.0, help="length of the pause (s)")
    p.add_argument(
        "--pace", type=float, default=1.0, help="scale every duration, TTLs included (x)"
    )
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--color", choices=["auto", "always", "never"], default="auto")
    p.set_defaults(func=cmd_simulate)

    p = sub.add_parser("mcp", help="run the MCP server on stdio")
    p.set_defaults(func=cmd_mcp)

    p = sub.add_parser("token", help="create or hash API tokens")
    tsub = p.add_subparsers(dest="token_cmd", required=True)
    t = tsub.add_parser("new", help="create a random token and its config entry")
    t.add_argument("--agent", required=True)
    t.add_argument("--role", choices=[r.value for r in Role], default="worker")
    t.add_argument("--out", help="file to write the new token to (default: <agent>.token)")
    tsub.add_parser(
        "hash", help="print the sha256 of a token read from a hidden prompt or from stdin"
    )
    p.set_defaults(func=cmd_token)

    api_parser("whoami", "show who the token belongs to")
    p = api_parser("list", "list tasks")
    p.add_argument("--status", action="append", help="filter by status (repeatable)")
    p.add_argument("--label")
    p.add_argument("--owner")
    p.add_argument("--order", choices=["updated", "queue", "id"], default="updated")
    p.add_argument("--limit", type=int, default=30)
    p = api_parser("show", "show a task with its latest events")
    p.add_argument("task_id", type=int)
    p = api_parser("create", "create a task (manager)", keyed=True)
    p.add_argument("--title", required=True)
    p.add_argument("--body", default="")
    p.add_argument("--body-file")
    p.add_argument("--priority", type=int, default=0)
    p.add_argument("--label", action="append", default=[])
    p.add_argument("--acceptance", help="'review', 'trusted:<check name>' or 'evidence:<id>'")
    p = api_parser("revise", "append a brief revision (manager)", keyed=True)
    p.add_argument("task_id", type=int)
    p.add_argument("--title")
    p.add_argument("--body")
    p.add_argument("--body-file")
    p.add_argument("--reopen", action="store_true")
    p.add_argument(
        "--expected-revision",
        type=int,
        help="revision your edit is based on (default: the one read just before)",
    )
    p.add_argument(
        "--completion",
        type=int,
        help="with --reopen on a done/failed task: the completion you reopen (see `show`)",
    )
    p.add_argument(
        "--expected-generation",
        type=int,
        help="with --reopen on blocked or requeued work: the generation you revoke (see `show`)",
    )
    p = api_parser("claim", "claim a task")
    p.add_argument("task_id", type=int)
    p.add_argument("--ttl", type=float, help="lease seconds")
    p.add_argument("--force", action="store_true", help="managers: claim a finished task")
    p.add_argument(
        "--completion", type=int, help="with --force on an accepted task: the completion it ends"
    )
    p = api_parser("renew", "renew a lease")
    p.add_argument("task_id", type=int)
    p.add_argument("--gen", type=int, required=True)
    p.add_argument("--ttl", type=float)
    p = api_parser("ack", "acknowledge the current brief revision of a task you hold")
    p.add_argument("task_id", type=int)
    p.add_argument("--gen", type=int, required=True)
    p.add_argument("--revision", type=int, required=True)
    p = api_parser("progress", "report progress")
    p.add_argument("task_id", type=int)
    p.add_argument("--gen", type=int, required=True)
    p.add_argument("--percent", type=int)
    p.add_argument("--message")
    for name, help_text in (
        ("done", "mark done"),
        ("fail", "mark failed"),
        ("block", "mark blocked"),
        ("unblock", "back to running"),
    ):
        p = api_parser(name, help_text)
        p.add_argument("task_id", type=int)
        p.add_argument("--gen", type=int, required=True)
        p.add_argument("--message")
        p.add_argument(
            "--revision",
            type=int,
            required=name in {"done", "fail"},
            help="brief revision you worked on (required for done and fail: for fail, the"
            " revision your grant is bound to)",
        )
    p = api_parser("note", "add a note")
    p.add_argument("task_id", type=int)
    p.add_argument("--gen", type=int)
    p.add_argument("--text", required=True)
    p = api_parser("artifact", "attach an artifact reference")
    p.add_argument("task_id", type=int)
    p.add_argument("--gen", type=int, required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--uri", required=True)
    p.add_argument("--sha256")
    p = api_parser("release", "give the lease back")
    p.add_argument("task_id", type=int)
    p.add_argument("--gen", type=int, required=True)
    p.add_argument("--reason")
    p = api_parser("force", "force a takeover (manager)", keyed=True)
    p.add_argument("task_id", type=int)
    p.add_argument("--reason", required=True)
    p.add_argument("--agent", help="new owner (default: you)")
    p.add_argument("--ttl", type=float)
    p.add_argument(
        "--completion", type=int, help="on a task whose completion was accepted: that completion"
    )
    p = api_parser("review", "accept or reject a done task (manager)", keyed=True)
    p.add_argument("task_id", type=int)
    p.add_argument("--verdict", choices=["accepted", "rejected"], required=True)
    p.add_argument(
        "--completion",
        type=int,
        required=True,
        help="the completion you judge: the task's completion_event_id (see `show`)",
    )
    p.add_argument("--reason", required=True)
    p.add_argument("--no-reopen", action="store_true", help="on rejection, leave it done")
    p.add_argument(
        "--trusted-check",
        metavar="NAME",
        help="record the result of a check you ran outside the worker's copy",
    )
    p.add_argument("--artifact-sha256", help="with --trusted-check: the pinned result's sha256")
    p.add_argument("--check-command", help="with --trusted-check: the command you ran")
    p.add_argument("--exit-code", type=int, help="with --trusted-check: its exit code")
    p.add_argument("--output-sha256", help="with --trusted-check: sha256 of its output")
    p.add_argument(
        "--suite-sha256", help="with --trusted-check: digest of the exact set of checks that ran"
    )
    p = api_parser(
        "check", "run the task's evidence check and record the result (manager)", keyed=True
    )
    p.add_argument("task_id", type=int)
    p.add_argument("--completion", type=int, required=True, help="the completion you check")
    p.add_argument("--no-reopen", action="store_true", help="on rejection, leave it done")
    api_parser("metrics", "per-agent metrics from the board")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")
    parser = build_parser()
    args = parser.parse_args(argv)
    code: int = args.func(args)
    return code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
