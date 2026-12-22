import unittest

from renef_mcp.lua import normalize_hex_pattern, quote


class QuoteTests(unittest.TestCase):
    def test_plain_string_unchanged(self):
        self.assertEqual(quote("libc.so"), '"libc.so"')

    def test_escapes_quotes_backslashes_and_controls(self):
        out = quote('a"b\\c\nd\te\x01')
        self.assertEqual(out, '"a\\"b\\\\c\\nd\\te\\001"')

    def test_single_quotes_are_safe_inside_double_quotes(self):
        self.assertEqual(quote("O'Reilly"), '"O\'Reilly"')

    def test_unicode_passes_through(self):
        self.assertIn("café", quote("café"))


class PatternTests(unittest.TestCase):
    def test_spaced_hex(self):
        self.assertEqual(normalize_hex_pattern("7F 45 4C 46", wildcards=False), "7f 45 4c 46")

    def test_compact_hex_is_split_into_byte_tokens(self):
        self.assertEqual(normalize_hex_pattern("7f454c46", wildcards=False), "7f 45 4c 46")

    def test_zero_x_tokens(self):
        self.assertEqual(normalize_hex_pattern("0x7F 0x45", wildcards=True), "7f 45")

    def test_mixed_chunk_sizes(self):
        self.assertEqual(normalize_hex_pattern("7f45 4c", wildcards=False), "7f 45 4c")

    def test_wildcards(self):
        self.assertEqual(normalize_hex_pattern("CA FE ?? BE", wildcards=True), "ca fe ?? be")

    def test_wildcards_rejected_without_module(self):
        with self.assertRaises(ValueError) as ctx:
            normalize_hex_pattern("CA FE ?? BE", wildcards=False)
        self.assertIn("module", str(ctx.exception))

    def test_odd_nibble_count_rejected(self):
        with self.assertRaises(ValueError):
            normalize_hex_pattern("7f4", wildcards=False)

    def test_garbage_rejected(self):
        for bad in ("ZZ", "7g", "?? ??", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_hex_pattern(bad, wildcards=False)

    def test_wildcards_accepted_when_allowed(self):
        self.assertEqual(normalize_hex_pattern("?? ??", wildcards=True), "?? ??")


if __name__ == "__main__":
    unittest.main()
