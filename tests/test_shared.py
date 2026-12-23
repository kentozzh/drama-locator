"""Offline regression checks for shared storage and independent input folders."""

import csv
import json
import shutil
import sys
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import run
from locator import bank, media, pipeline, shared


def data(value):
    return {
        "duration": np.array([6.0]),
        "audio": np.full((24, 32), value, "f"),
        "video": np.full((24, 100), value, "f"),
    }


class SharedTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).parent / "work" / uuid4().hex
        self.root.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.root)
        self.cache = self.root / ".cache" / "drama-locator"
        self.count = 0
        self.assets = self.root / "media"
        self.assets.mkdir()
        for n in (1, 2, 3):
            (self.assets / f"{n}.mp4").write_bytes(bytes([n]))
        self.fake = patch.object(
            media.engine,
            "extract",
            side_effect=lambda file, **kw: data(int(Path(file).read_bytes()[0]) * 0.1),
        )
        self.extract = self.fake.start()
        self.addCleanup(self.fake.stop)

    def go(self, *args):
        with patch.object(run, "storage_root", return_value=self.root):
            return run.execute(run.parser().parse_args([str(x) for x in args]))

    def build(self, shows, refs=(), *opts):
        self.count += 1
        home = self.root / str(self.count)
        home.mkdir()
        query = home / "input.csv"
        query.write_text(
            "剧名,原帖链接\n" + "".join(f"{s},https://facebook.com/reel/12345\n" for s in shows),
            encoding="utf8",
        )
        self.out = home / "result"
        args = ["sources", "--input", query, "--out", self.out, "--offline", "--no-discovery", *opts]
        if refs:
            src = home / "sources.csv"
            with src.open("w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["剧名", "集数", "原片地址"])
                for title, n, key in refs:
                    writer.writerow([title, n, self.assets / f"{key}.mp4"])
            args.extend(["--sources", src])
        return self.go(*args)

    def test_incremental_reuse_and_export(self):
        self.assertEqual(self.build(["A", "B"], [("A", 1, 1), ("B", 1, 2)])["updated_episodes"], 2)
        self.assertFalse((self.out / "reference.dli").exists())
        stamps = {p: p.stat().st_mtime_ns for p in self.cache.glob("*.npz")}
        self.assertEqual(len(stamps), 2)
        result = self.build(["A"], [("A", 2, 3)])
        self.assertEqual((result["indexed"], result["updated_episodes"]), (2, 1))
        self.assertEqual(len(list(self.cache.glob("*.npz"))), 3)
        self.assertEqual(self.build(["A", "B"])["updated_episodes"], 0)
        db = self.cache / "episodes.sqlite3"
        before = db.stat().st_mtime_ns
        self.assertEqual(self.build(["A", "B"])["indexed"], 3)
        self.assertEqual(before, db.stat().st_mtime_ns)
        self.assertEqual(self.extract.call_count, 3)
        self.assertTrue(all(p.stat().st_mtime_ns == t for p, t in stamps.items()))
        self.assertFalse(list(self.root.rglob("*.dli")))
        self.build(["B"], [], "--export-index")
        with zipfile.ZipFile(self.out / "reference.dli") as z:
            doc = json.loads(z.read("catalog.json"))
            self.assertEqual([s["title"] for s in doc["shows"]], ["B"])
        self.assertEqual(self.build(["A", "B"], [], "--cache", self.root / "separate")["indexed"], 0)

    def test_same_content_under_multiple_paths_is_one_object(self):
        (self.assets / "2.mp4").write_bytes(bytes([1]))
        self.build(["A", "B"], [("A", 1, 1), ("B", 1, 2)])
        self.assertEqual(len(list(self.cache.glob("*.npz"))), 1)
        self.assertEqual(self.build(["B", "A"])["indexed"], 2)

    def test_failed_update_does_not_erase_and_legacy_migration(self):
        self.build(["A"], [("A", 1, 1)], "--export-index")
        job = self.out
        doc = pipeline.read(job / "job.json")
        doc.pop("storage")
        doc.update(cache=str(self.root / "new"), sources="")
        pipeline.save(job / "job.json", doc)
        self.assertEqual(self.go("resume", "--job", job)["indexed"], 1)
        (job / "reference.dli").unlink()
        self.assertEqual(self.go("resume", "--job", job)["indexed"], 1)
        self.extract.side_effect = ValueError("bad media")
        self.build(["A"], [("A", 1, 2)])
        self.assertEqual(self.build(["A"])["indexed"], 1)

    def test_version_ambiguity_and_unrelated_editions(self):
        self.cache.mkdir(parents=True)
        f = data(0.2)
        k = bank._digest(bank._fingerprint(f))
        np.savez(self.cache / (k + ".npz"), **f)
        for version in ("English", "French"):
            g = dict(
                key="demo",
                title="Drama",
                version=version,
                episodes=[dict(ep=1, cache_key=k, duration=6, indexed=True)],
            )
            shared.publish(self.cache, g, None)
        with self.assertRaisesRegex(ValueError, "多个版本"):
            shared.lookup(self.cache, [dict(key="other", title="Drama")])
        self.assertEqual(
            shared.lookup(self.cache, [dict(key="other", title="Drama", version="Third")]), {}
        )

    def test_parallel_update_does_not_lose_prior_episodes(self):
        self.cache.mkdir(parents=True)
        for n in (1, 2):
            f = data(0.2 * n)
            k = bank._digest(bank._fingerprint(f))
            np.savez(self.cache / (k + ".npz"), **f)
            g = dict(
                key="demo", title="Drama", episodes=[dict(ep=n, cache_key=k, duration=6, indexed=True)]
            )
            shared.publish(self.cache, g, None)
        self.assertEqual(len(shared.lookup(self.cache, [g])["demo"]["items"]), 2)
        g["episodes"][0]["ep"] = 1
        with self.assertRaisesRegex(ValueError, "另一任务"):
            shared.publish(self.cache, g, None)

    def test_corruption_is_not_matched(self):
        self.build(["A"], [("A", 1, 1)])
        np.savez(next(self.cache.glob("*.npz")), **data(0.3))
        self.assertEqual(self.build(["A"])["indexed"], 0)
