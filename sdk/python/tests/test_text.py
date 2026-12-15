import unittest

from anvil.text import page_window, slugify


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


class PageWindowTests(unittest.TestCase):
    def test_first_page(self) -> None:
        self.assertEqual(page_window(10, 1, 3), (0, 3))

    def test_last_page_is_partial(self) -> None:
        self.assertEqual(page_window(10, 4, 3), (9, 10))

    def test_page_past_the_end_is_empty_at_total(self) -> None:
        self.assertEqual(page_window(10, 5, 3), (10, 10))

    def test_last_page_exactly_full(self) -> None:
        self.assertEqual(page_window(9, 3, 3), (6, 9))

    def test_zero_total_gives_empty_window(self) -> None:
        self.assertEqual(page_window(0, 1, 3), (0, 0))

    def test_page_zero_raises(self) -> None:
        with self.assertRaises(ValueError):
            page_window(10, 0, 3)

    def test_size_zero_raises(self) -> None:
        with self.assertRaises(ValueError):
            page_window(10, 1, 0)

    def test_negative_arguments_raise(self) -> None:
        for args in ((-1, 1, 3), (10, -1, 3), (10, 1, -3)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                page_window(*args)


if __name__ == "__main__":
    unittest.main()
