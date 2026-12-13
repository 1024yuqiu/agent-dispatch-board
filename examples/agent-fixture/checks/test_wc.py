import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from fixture.wc import main


def run(*args: str) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        main(list(args))
    return out.getvalue()


class WordCountTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.mkdtemp()
        self.path = Path(folder) / "sample.txt"
        self.path.write_text("one two\nthree\n", encoding="utf-8")

    def test_plain_output_is_unchanged(self) -> None:
        self.assertEqual(run(str(self.path)), "2 3 14\n")

    def test_json_output(self) -> None:
        self.assertEqual(
            json.loads(run(str(self.path), "--json")), {"lines": 2, "words": 3, "chars": 14}
        )


if __name__ == "__main__":
    unittest.main()
