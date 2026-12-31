"""Run with MoviePilot v3 dependencies and plugins.v3 on PYTHONPATH."""

import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import Mock, patch

from app.plugins.episodefill import engine, library
from app.plugins.episodefill.movies import inspect_movie, lookup


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.video = self.root / "film.mkv"
        self.video.touch()
        self.side = self.video.with_suffix(".nfo")
        self.raw = b"<movie><tmdbid>1</tmdbid><title>Original</title><plot /></movie>"
        self.side.write_bytes(self.raw)
        self.x = {
            "Id": "1",
            "Path": "/movies/film.mkv",
            "Type": "Movie",
            "Name": "Title",
            "Overview": "A & B",
            "ProviderIds": {"Tmdb": "1"},
        }

    def test_unique(self):
        row = {"name": "film", "library_path": str(self.root)}
        self.assertEqual(len(library.directories([row, row])), 1)

    def test_empty(self):
        with self.assertRaises(ValueError):
            library.scopes([], "", {})

    def test_scope(self):
        sub = self.root / "nested"
        sub.mkdir()
        self.assertEqual(
            library.scopes([], str(sub) + "\n" + str(self.root), {}), [self.root]
        )
        self.assertIsNone(
            library.translate(self.x["Path"], Path("/movies"), self.root, sub)
        )

    def test_traversal(self):
        self.assertIsNone(
            library.translate(
                "/movies/../film.mkv", Path("/movies"), self.root, self.root
            )
        )

    def test_ambiguous(self):
        remote = {"CollectionType": "movies", "Locations": ["/media/films"]}
        self.assertFalse(
            list(
                library.bindings([remote], ["/a/films", "/b/films"], [Path("/a/films")])
            )
        )

    def test_lock(self):
        self.assertIsNone(inspect_movie(dict(self.x, LockData=True), self.video))

    def test_wrong_id(self):
        self.assertIsNone(
            inspect_movie(dict(self.x, ProviderIds={"Tmdb": "2"}), self.video)
        )

    def test_episode_number(self):
        self.side.write_text(
            "<episodedetails><episode>3</episode><season>1</season><tmdbid>1</tmdbid></episodedetails>"
        )
        self.assertIsNone(
            engine.inspect_episode(
                dict(self.x, IndexNumber=1, ParentIndexNumber=1), self.video
            )
        )

    def test_backup(self):
        api = Mock(return_value=[self.x])
        f, raw, missing = inspect_movie(self.x, self.video)
        updates = lookup(self.x, missing)
        self.assertEqual(updates, {"plot": "A & B"})
        with patch.object(engine.time, "sleep"):
            engine.commit(self.root, api, self.x, f, raw, updates, None, self.video)
        self.assertEqual(next(self.root.glob("backup/*/*.nfo")).read_bytes(), self.raw)
        self.assertEqual(ET.parse(f).findtext("plot"), "A & B")
        self.assertEqual(ET.parse(f).findtext("title"), "Original")
        self.assertFalse(inspect_movie(self.x, self.video)[2])
        self.assertEqual(api.call_args.args, ("Items/1/Refresh", "POST"))

    def test_concurrent_change(self):
        self.side.write_bytes(self.raw.replace(b"Original", b"Edited"))
        with self.assertRaises(ValueError):
            engine.commit(
                self.root,
                Mock(return_value=[self.x]),
                self.x,
                self.side,
                self.raw,
                {"plot": "test"},
                None,
                self.video,
            )
        self.assertEqual(ET.parse(self.side).findtext("title"), "Edited")


if __name__ == "__main__":
    unittest.main()
