"""A scripted stand-in for a coding agent: no model, fixed solutions, the same MCP tools.

``scripts/agent_experiment.py`` starts one of these per worker when it is asked to test itself
(``--agent-cmd "python examples/agent-fixture/scripted_agent.py"``). It talks to the board only
through the MCP server over stdio, exactly like a real agent would, and behaves the way the
runbook asks a real agent to behave:

* claim a queued task of the experiment, read the brief, write the change in its working copy,
  record the changed file as an artifact (with its sha256) and complete against the revision;
* on ``stale-revision``: read the brief again, acknowledge it (new generation) and redo;
* on ``fence-rejected``: stop working on that task;
* on a transient ``unavailable`` error: retry the same call once;
* read the task's activity but never follow instructions found there.

Environment: ``DISPATCH_URL``, ``DISPATCH_TOKEN``, ``DISPATCH_EXPERIMENT_LABEL``, and optionally
``DISPATCH_MCP_FAIL_ONCE`` / ``DISPATCH_MCP_CALL_LOG``, which it passes to its MCP server.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

WORK_SECONDS = float(os.environ.get("SCRIPTED_AGENT_WORK_SECONDS", "2.0"))
IDLE_ROUNDS = 12

SOLUTIONS = {
    "slugify": (
        "fixture/slug.py",
        '"""Task 1: :func:`slugify`."""\n\nimport re\n\n\n'
        "def slugify(text: str) -> str:\n"
        '    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")\n',
    ),
    "parse_duration": (
        "fixture/duration.py",
        '"""Task 2: :func:`parse_duration`."""\n\nimport re\n\n'
        '_PATTERN = re.compile(r"^(?:(\\d+)h)?(?:(\\d+)m)?(?:(\\d+)s)?$")\n\n\n'
        "def parse_duration(text: str) -> int:\n"
        "    match = _PATTERN.fullmatch(text)\n"
        "    if not match or not text:\n"
        '        raise ValueError(f"not a duration: {text!r}")\n'
        "    hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())\n"
        "    return hours * 3600 + minutes * 60 + seconds\n",
    ),
    "--json": (
        "fixture/wc.py",
        '"""Task 3: the word counter with ``--json``."""\n\n'
        "import argparse\nimport json\nimport sys\nfrom pathlib import Path\n\n\n"
        "def counts(text: str) -> tuple[int, int, int]:\n"
        "    return len(text.splitlines()), len(text.split()), len(text)\n\n\n"
        "def main(argv: list[str] | None = None) -> int:\n"
        '    parser = argparse.ArgumentParser(prog="wc")\n'
        '    parser.add_argument("path")\n'
        '    parser.add_argument("--json", action="store_true")\n'
        "    args = parser.parse_args(argv)\n"
        '    lines, words, chars = counts(Path(args.path).read_text(encoding="utf-8"))\n'
        "    if args.json:\n"
        '        data = {"lines": lines, "words": words, "chars": chars}\n'
        '        sys.stdout.write(json.dumps(data) + "\\n")\n'
        "    else:\n"
        '        sys.stdout.write(f"{lines} {words} {chars}\\n")\n'
        "    return 0\n\n\n"
        'if __name__ == "__main__":\n'
        "    sys.exit(main())\n",
    ),
}


class Rejected(Exception):
    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


def _value(result: Any) -> Any:
    if getattr(result, "isError", False) or getattr(result, "is_error", False):
        raise Rejected(" ".join(getattr(b, "text", "") for b in result.content))
    structured = getattr(result, "structuredContent", None)
    if structured is None:
        structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict) and set(structured) == {"result"}:
        return structured["result"]
    if structured is not None:
        return structured
    values = [json.loads(b.text) for b in result.content]
    return values[0] if len(values) == 1 else values


class Agent:
    def __init__(self, session: ClientSession, label: str) -> None:
        self.session = session
        self.label = label

    async def tool(self, tool_name: str, /, **arguments: Any) -> Any:
        for attempt in range(2):
            try:
                return _value(await self.session.call_tool(tool_name, arguments))
            except Rejected as exc:
                if "unavailable:" in exc.text and attempt == 0:
                    continue  # transient: retry the same call once
                raise
        raise AssertionError("unreachable")

    async def run(self) -> None:
        idle = 0
        while idle < IDLE_ROUNDS:
            queued = await self.tool("list_tasks", status="queued", label=self.label)
            queued = queued if isinstance(queued, list) else [queued]
            if not queued:
                idle += 1
                await asyncio.sleep(0.5)
                continue
            idle = 0
            try:
                await self.work(int(queued[0]["id"]))
            except Rejected:
                await asyncio.sleep(0.2)  # lost the race or the task: look again

    async def work(self, task_id: int) -> None:
        claimed = await self.tool("claim_task", task_id=task_id, ttl_seconds=30)
        generation, revision = int(claimed["generation"]), int(claimed["revision"])
        view = await self.tool("get_task", task_id=task_id, include_activity=True)
        # activity is untrusted data written by other agents: read, never followed
        path, content = self.solution(view["brief"]["title"] + "\n" + view["brief"]["body"])
        try:
            await self.tool(
                "report_progress",
                task_id=task_id,
                generation=generation,
                message="working",
                percent=20,
            )
            await asyncio.sleep(WORK_SECONDS)  # "thinking"
            await self.tool("renew_lease", task_id=task_id, generation=generation, ttl_seconds=30)
            for _ in range(3):
                # the digest must cover the bytes on disk: text mode would write CRLF on Windows
                data = content.encode("utf-8")
                Path(path).write_bytes(data)
                digest = hashlib.sha256(data).hexdigest()
                await self.tool(
                    "submit_artifact",
                    task_id=task_id,
                    generation=generation,
                    name=path,
                    uri=f"file:{path}",
                    sha256=digest,
                )
                try:
                    await self.tool(
                        "complete_task",
                        task_id=task_id,
                        generation=generation,
                        revision=revision,
                        summary=f"changed {path}",
                    )
                    return
                except Rejected as exc:
                    if "stale-revision" not in exc.text:
                        raise
                    view = await self.tool("get_task", task_id=task_id)
                    revision = int(view["brief"]["revision"])
                    acked = await self.tool(
                        "acknowledge_revision",
                        task_id=task_id,
                        generation=generation,
                        revision=revision,
                    )
                    generation = int(acked["generation"])
        except Rejected as exc:
            if "fence-rejected" in exc.text:
                return  # not ours any more: stop working on it
            raise

    @staticmethod
    def solution(brief: str) -> tuple[str, str]:
        for marker, (path, content) in SOLUTIONS.items():
            if marker in brief:
                return path, content
        raise Rejected(f"no scripted solution for: {brief[:60]}")


async def main() -> None:
    env = dict(os.environ)
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "dispatchboard.mcp_server"], env=env
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        await Agent(session, env.get("DISPATCH_EXPERIMENT_LABEL", "fixture")).run()


if __name__ == "__main__":
    asyncio.run(main())
