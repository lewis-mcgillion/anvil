import unittest

from anvil.text import slugify


class SlugifyTests(unittest.TestCase):
    def test_punctuation_becomes_one_hyphen(self) -> None:
        self.assertEqual(slugify("Hello, World!"), "hello-world")

    def test_runs_of_spaces_collapse_and_ends_are_trimmed(self) -> None:
        self.assertEqual(slugify("  Many   spaces "), "many-spaces")

    def test_empty_title_gives_empty_slug(self) -> None:
        self.assertEqual(slugify(""), "")

    def test_digits_are_kept(self) -> None:
        self.assertEqual(slugify("Run 42 / v2"), "run-42-v2")

    def test_non_ascii_letters_are_separators(self) -> None:
        self.assertEqual(slugify("café_au lait"), "caf-au-lait")

    def test_only_separators_gives_empty_slug(self) -> None:
        self.assertEqual(slugify("--!!  "), "")


if __name__ == "__main__":
    unittest.main()
