import os
import random
import tempfile
import unittest

from qdvc_tileserver import pmtiles

from helpers import sample_tiles
from pmtiles_writer import write_pmtiles


class TileIdTests(unittest.TestCase):
    def test_known_values(self):
        # From the PMTiles v3 specification and reference test suites.
        self.assertEqual(pmtiles.zxy_to_tile_id(0, 0, 0), 0)
        self.assertEqual(pmtiles.zxy_to_tile_id(1, 0, 0), 1)
        self.assertEqual(pmtiles.zxy_to_tile_id(1, 0, 1), 2)
        self.assertEqual(pmtiles.zxy_to_tile_id(1, 1, 1), 3)
        self.assertEqual(pmtiles.zxy_to_tile_id(1, 1, 0), 4)
        self.assertEqual(pmtiles.zxy_to_tile_id(2, 0, 0), 5)

    def test_ids_are_unique_and_contiguous_per_zoom(self):
        for z in range(0, 6):
            n = 1 << z
            ids = sorted(pmtiles.zxy_to_tile_id(z, x, y) for x in range(n) for y in range(n))
            first = (4 ** z - 1) // 3
            self.assertEqual(ids, list(range(first, first + n * n)))

    def test_rejects_out_of_range(self):
        with self.assertRaises(ValueError):
            pmtiles.zxy_to_tile_id(2, 4, 0)
        with self.assertRaises(ValueError):
            pmtiles.zxy_to_tile_id(32, 0, 0)


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def _roundtrip(self, **kwargs):
        tiles = sample_tiles(6)
        path = write_pmtiles(os.path.join(self.dir, "t.pmtiles"), tiles, {"version": "4.0.1"}, **kwargs)
        reader = pmtiles.PMTilesReader(path, leaf_cache_size=4)
        self.addCleanup(reader.close)
        import gzip
        for (z, x, y), data in tiles.items():
            self.assertEqual(gzip.decompress(reader.get_tile(z, x, y)), data)
        rng = random.Random(1)
        for _ in range(500):
            z = rng.randint(0, 6)
            x, y = rng.randrange(1 << z), rng.randrange(1 << z)
            if (z, x, y) not in tiles:
                self.assertIsNone(reader.get_tile(z, x, y))
        self.assertEqual(reader.metadata["version"], "4.0.1")
        return reader

    def test_root_only(self):
        reader = self._roundtrip()
        self.assertEqual(reader.header.leaf_dirs_length, 0)

    def test_with_leaf_directories(self):
        reader = self._roundtrip(force_leaves=True, leaf_size=64)
        self.assertGreater(reader.header.leaf_dirs_length, 0)
        self.assertLessEqual(len(reader._leaf_cache), 4)

    def test_run_length_entries(self):
        tiles = {(4, x, y): b"ocean" for x in range(16) for y in range(16)}
        path = write_pmtiles(os.path.join(self.dir, "rle.pmtiles"), tiles)
        reader = pmtiles.PMTilesReader(path)
        self.addCleanup(reader.close)
        self.assertEqual(reader.header.tile_entries, 1)  # one run covers all 256 tiles
        self.assertIsNotNone(reader.get_tile(4, 15, 15))

    def test_summary(self):
        path = write_pmtiles(os.path.join(self.dir, "s.pmtiles"), sample_tiles(2),
                             {"version": "4.3.0", "planetiler:osm:osmosisreplicationtime": "2026-11-27T05:00:00Z"})
        summary = pmtiles.inspect(path)
        self.assertEqual(summary["basemap_version"], "4.3.0")
        self.assertEqual(summary["tile_type"], "mvt")
        self.assertEqual((summary["min_zoom"], summary["max_zoom"]), (0, 2))

    def test_rejects_bad_files(self):
        cases = {
            "empty": b"",
            "garbage": b"x" * 200,
            "v2": b"PM\x02\x00" + b"\x00" * 200,
        }
        for name, content in cases.items():
            path = os.path.join(self.dir, name)
            with open(path, "wb") as f:
                f.write(content)
            with self.assertRaises(pmtiles.PMTilesError, msg=name):
                pmtiles.PMTilesReader(path)

    def test_rejects_truncated_file(self):
        path = write_pmtiles(os.path.join(self.dir, "full.pmtiles"), sample_tiles(4))
        with open(path, "rb") as f:
            data = f.read()
        cut = os.path.join(self.dir, "cut.pmtiles")
        with open(cut, "wb") as f:
            f.write(data[: len(data) // 2])
        with self.assertRaisesRegex(pmtiles.PMTilesError, "truncated or still uploading"):
            pmtiles.PMTilesReader(cut)


if __name__ == "__main__":
    unittest.main()
