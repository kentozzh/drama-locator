import csv
import shutil
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "scripts")
)
import run
from locator import intake, media, pipeline
from test_engine import clip, video


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(__file__).parent / "work" / uuid4().hex
        self.enterContext(patch.object(run, "storage_root", return_value=self.tmp))
        self.tmp.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp)
        self.csv = self.tmp / "clips.csv"
        self.refs = self.tmp / "refs.csv"
        self.out = self.tmp / "job"

    def go(self, *args):
        return run.execute(run.parser().parse_args(list(map(str, args))))

    def sheet(self, p, rows):
        with p.open("w", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerows(rows)

    def test_xlsx_hyperlinks_and_dedup(self):
        p = self.tmp / "a.xlsx"
        wb = Workbook()
        s = wb.active
        s.title = "清单"
        s.append(["请粘贴"])
        s.append(["剧名", "Facebook 视频链接", "版本备注", "累计播放"])
        s.append(["A", "点击", "", 100])
        s["B3"].hyperlink = "https://www.facebook.com/reel/12345?x=y"
        s.append(["A", "https://facebook.com/watch?v=12345", "", 120])
        s.append(["A", "https://facebook.com/reel/12345", "中文配音", 100])
        wb.save(p)
        groups, total = intake.ingest(p)
        self.assertEqual((total, len(groups)), (3, 2))
        self.assertEqual(groups[0]["videos"][0]["views"], 120)
        self.assertEqual(groups[0]["videos"][0]["rows"], "清单!3,清单!4")
        self.assertEqual(groups[0]["videos"][0]["id"], "12345")

    def test_missing_reference_does_not_download(self):
        self.sheet(
            self.csv,
            [
                ["剧名", "素材视频地址", "原帖链接", "累计播放", "外部剧ID"],
                [
                    "无来源",
                    "https://example.com/x.mp4?sig=confidential",
                    "https://facebook.com/reel/66",
                    77,
                    "1234567890123456789",
                ],
            ],
        )
        with patch.object(
            media, "features", side_effect=AssertionError("must skip missing source")
        ) as f:
            summary = self.go("run", "--input", self.csv, "--out", self.out, "--no-discovery")
            f.assert_not_called()
        self.assertEqual(summary["statuses"], {"missing_source": 1})
        self.assertEqual(summary["curves"], 0)
        state = (self.out / "results.json").read_text(encoding="utf8")
        self.assertNotIn("confidential", state)
        self.assertIn("1234567890123456789", state)

    def test_real_batch_resume_and_redraw(self):
        data = self.tmp / "episode.mp4"
        fragment = self.tmp / "query.mp4"
        video(data, 48)
        clip(data, fragment, 8, 4)
        self.sheet(
            self.csv,
            [
                ["剧名", "素材视频地址", "原帖链接", "累计播放", "剧场", "外部剧ID"],
                ["剧甲", fragment.name, "https://www.facebook.com/reel/12345", 100, "甲", "0123"],
                ["剧甲", fragment.name, "https://www.facebook.com/reel/12345?x", 100, "甲", "0123"],
                ["剧甲", "missing.mp4", "https://www.facebook.com/reel/4321", 22, "甲", "0123"],
            ],
        )
        self.sheet(
            self.refs,
            [
                ["剧名", "剧场", "外部剧ID", "集数", "原片地址", "时长秒"],
                ["剧甲", "甲", "0123", 1, data.name, 18],
                ["剧甲", "甲", "0123", 2, "", 30],
            ],
        )
        args = [
            "--input",
            self.csv,
            "--out",
            self.out,
            "--sources",
            self.refs,
            "--no-discovery",
            "--allow-local",
        ]
        r = self.go("run", *args)
        self.assertEqual(r["rows"], 3)
        self.assertEqual(r["unique_pairs"], 2)
        self.assertEqual(r["videos_with_matches"], 1)
        self.assertEqual(r["statuses"]["unavailable"], 1)
        self.assertEqual(len(ZipFile(self.out / "charts.zip").namelist()), 1)
        state = pipeline.read(self.out / "results.json")["groups"][0]
        self.assertAlmostEqual(state["matches"][0]["start"], 4, delta=0.5)
        self.assertAlmostEqual(state["matches"][0]["end"], 12, delta=0.5)
        with patch.object(media.engine, "extract", side_effect=AssertionError("cache miss")):
            r = self.go("resume", "--job", self.out)
            self.assertEqual(r["videos_with_matches"], 1)
            self.assertTrue(
                pipeline.read(self.out / "results.json")["groups"][0]["videos"][0]["resumed"]
            )
        with patch.object(media, "features", side_effect=AssertionError("must be offline")):
            r = self.go("report", "--job", self.out, "--bin-sec", 5)
        self.assertEqual(r["bin_sec"], 5)
        book = load_workbook(self.out / "results.xlsx")
        self.assertEqual([r[-1].value for r in book["区间统计"]][1:], [1, 1, 1, 0] + [None] * 6)
        book.close()

    def test_refuse_mismatched_duration(self):
        with patch.object(media, "features", return_value=({"duration": [15]}, False)):
            status, f, _ = pipeline.index_one(
                {"ep": 1, "url": "https://example.com/short.mp4", "duration": 99},
                self.tmp,
                False,
                False,
            )
        self.assertFalse(status["indexed"])
        self.assertIsNone(f)

    def test_no_local_paths_in_untrusted_input(self):
        with self.assertRaises(ValueError):
            media.features(self.tmp, str(self.csv))
        with self.assertRaises(ValueError):
            media.check_url("http://127.0.0.1/media")
        with self.assertRaises(ValueError):
            media.check_url("file:///private")

    def test_duplicate_reference_number(self):
        self.sheet(self.csv, [["剧名", "素材视频地址"], ["甲", "x.mp4"]])
        self.sheet(self.refs, [["剧名", "集数", "原片地址"], ["甲", 1, "a.mp4"], ["甲", 1, "b.mp4"]])
        with self.assertRaises(ValueError):
            intake.references(intake.ingest(self.csv)[0], self.refs)

    def test_no_implicit_version_choice(self):
        self.sheet(self.csv, [["剧名", "素材视频地址"], ["甲", "q.mp4"]])
        self.sheet(
            self.refs,
            [
                ["剧名", "版本备注", "集数", "原片地址"],
                ["甲", "英语", 1, "a.mp4"],
                ["甲", "汉语", 2, "b.mp4"],
            ],
        )
        with self.assertRaisesRegex(ValueError, "多个版本"):
            intake.references(intake.ingest(self.csv)[0], self.refs)

    def test_merge_preserves_durations(self):
        g = dict(key="a", title="甲", platform="dramabox", source="", external_id="110")
        declared = {
            "a": {
                1: dict(ep=1, url="video.mp4", duration=0, page=""),
                2: dict(ep=2, url="", duration=50, page=""),
            }
        }

        def lookup(*args):
            return dict(
                episodes=[
                    dict(ep=1, url="", duration=90, page=""),
                    dict(ep=2, url="", duration=0, page=""),
                ]
            )

        with patch("locator.catalog.discover", side_effect=lookup):
            info = pipeline.discover(g, declared, False)
            self.assertEqual([x["duration"] for x in info["episodes"]], [90, 50])
            declared["a"][1]["duration"] = 10
            self.assertIn("冲突", pipeline.discover(g, declared, False)["reason"])

    def test_source_xlsx_roundtrip(self):
        self.sheet(
            self.csv, [["剧名", "外部剧ID", "素材视频地址"], ["甲", "12345678901234567890", "a.mp4"]]
        )
        groups, _ = intake.ingest(self.csv)
        pipeline.source_table(groups, self.tmp)
        p = self.tmp / "source-check.xlsx"
        wb = load_workbook(p)
        self.assertEqual(wb.active["C2"].value, "12345678901234567890")
        wb.active["F2"] = 1
        wb.active["H2"] = "relative.mp4"
        wb.save(p)
        wb.close()
        sources = intake.references(groups, p)
        self.assertEqual(
            sources[groups[0]["key"]][1]["url"], str((self.tmp / "relative.mp4").resolve())
        )
