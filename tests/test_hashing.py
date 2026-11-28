import unittest

from qdvc_tileserver.hashing import HashInputError, HashJob, parse_b3sum_output, parse_expected_hash

FULL = "a925846f17cb29eebc893211d1e0b4011990e7710b461b11297849eebd8bb2c4"
ROW = "20261128.pmtiles\t4,5\t4.15.2\t130.27 GiB\tmd5:a52ab90b b3:d78ac30a"  # copied from the builds page


class ParseExpectedHashTests(unittest.TestCase):
    def test_accepted_forms(self):
        cases = {
            FULL: FULL,
            FULL.upper(): FULL,
            FULL + "  20261127.pmtiles": FULL,          # b3sum output
            "b3:d78ac30a": "d78ac30a",                  # the builds page's b3: value
            "B3: D78AC30A": "d78ac30a",
            ROW: "d78ac30a",                            # the whole table row
            "md5:a52ab90b b3:d78ac30a": "d78ac30a",
            "d78ac30a": "d78ac30a",                     # bare short hash
            "  b3:" + FULL + "\n": FULL,
        }
        for text, expected in cases.items():
            self.assertEqual(parse_expected_hash(text), expected, text)

    def test_rejected_forms(self):
        cases = {
            "": "Paste the BLAKE3 hash",
            "md5:a52ab90b": "MD5",
            "b3:d78ac3": "too short",
            "d78ac3": "exactly one",
            "a52ab90b d78ac30a": "exactly one",
            "b3:" + FULL + "ab": "longer than",
            "not-a-hash": "exactly one",
        }
        for text, message in cases.items():
            with self.assertRaises(HashInputError, msg=text) as ctx:
                parse_expected_hash(text)
            self.assertIn(message, str(ctx.exception), text)


class MatchTests(unittest.TestCase):
    def job(self, expected, computed):
        j = HashJob("x.pmtiles", "/x", expected, total=1)
        j.computed = computed
        return j

    def test_full_and_prefix(self):
        self.assertTrue(self.job(FULL, FULL).matched)
        self.assertFalse(self.job(FULL, FULL).partial)
        self.assertTrue(self.job("a925846f", FULL).matched)
        self.assertTrue(self.job("a925846f", FULL).partial)
        self.assertFalse(self.job("d78ac30a", FULL).matched)
        self.assertFalse(self.job("a925846f", None).matched)

    def test_b3sum_output_must_be_full(self):
        self.assertEqual(parse_b3sum_output(FULL + "  -\n"), FULL)
        self.assertIsNone(parse_b3sum_output("a925846f  -"))
        self.assertIsNone(parse_b3sum_output(""))


if __name__ == "__main__":
    unittest.main()
