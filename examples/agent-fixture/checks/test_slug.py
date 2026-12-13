import unittest

from fixture.slug import slugify


class SlugifyTest(unittest.TestCase):
    def test_examples(self) -> None:
        self.assertEqual(slugify("Hello, World!"), "hello-world")
        self.assertEqual(slugify("  many   spaces  "), "many-spaces")
        self.assertEqual(slugify("v2.0 -- release_notes"), "v2-0-release-notes")
        self.assertEqual(slugify("Ünïcode café"), "n-code-caf")
        self.assertEqual(slugify("---"), "")
        self.assertEqual(slugify(""), "")


if __name__ == "__main__":
    unittest.main()
