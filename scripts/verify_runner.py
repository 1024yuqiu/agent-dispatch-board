"""Run trusted unittest checks and write a structured result (used by agent_experiment.py).

    python -I -B verify_runner.py list <module>                # print the test ids as JSON
    python -I -B verify_runner.py run <module> <result.json>   # run them, write the outcomes

It runs in the verification directory (its working directory is put first on the import path,
since ``-I`` leaves it out) and needs nothing but the standard library. ``run`` exits 0 only if
every test passed; the result file lists every test id with ``passed``, ``failed``, ``error`` or
``skipped``, so the caller can require that exactly the expected tests ran and passed. Only a plain
success is ``passed``: an expected failure and an unexpected success are ``failed``.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from collections.abc import Iterator


def _ids(suite: unittest.TestSuite) -> Iterator[str]:
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _ids(item)
        else:
            yield item.id()


def main(argv: list[str]) -> int:
    sys.path.insert(0, os.getcwd())
    command, module = argv[0], argv[1]
    suite = unittest.defaultTestLoader.loadTestsFromName(module)
    if command == "list":
        print(json.dumps(sorted(_ids(suite))))
        return 0
    outcomes: dict[str, str] = dict.fromkeys(_ids(suite), "passed")
    result = unittest.TextTestRunner(stream=sys.stderr, verbosity=2).run(suite)
    for test, _ in result.failures:
        outcomes[test.id()] = "failed"
    for test, _ in result.errors:
        outcomes[test.id()] = "error"
    for test, _ in result.skipped:
        outcomes[test.id()] = "skipped"
    for test in getattr(result, "unexpectedSuccesses", []):
        outcomes[test.id()] = "failed"
    for test, _ in getattr(result, "expectedFailures", []):  # a failure, even if expected
        outcomes[test.id()] = "failed"
    report = {"tests": [{"id": k, "outcome": v} for k, v in sorted(outcomes.items())]}
    with open(argv[2], "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
    return 0 if all(v == "passed" for v in outcomes.values()) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
