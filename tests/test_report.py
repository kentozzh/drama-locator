import sys
import unittest
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

from openpyxl import load_workbook
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from locator.report import _plot_range, aggregate, export


def sample():
    def segment(key, ep, a, b, status="confirmed"):
        return dict(
            id=key,
            ep=ep,
            start=a,
            end=b,
            q_start=0,
            q_end=b - a,
            method="audio",
            status=status,
            score=0.88,
            evidence="=2+2",
        )

    return dict(
        key="demo",
        title="A very long title / reserved characters? " * 3,
        platform="example",
        external_id="1234567890123456789",
        videos=[
            dict(
                id="A",
                views=10,
                rows="2,4",
                url="https://facebook.com/watch?v=123&token=priv",
                status="partial",
                reason="=1+1",
            ),
            dict(id="B", views=3, rows="3", url="https://facebook.com/post", status="confirmed"),
        ],
        episodes=[
            dict(ep=1, duration=25.54, indexed=True),
            dict(ep=2, duration=15, indexed=False),
            dict(ep=3, duration=10, indexed=True),
        ],
        matches=[
            segment("A", 1, 5, 20),
            segment("A", 1, 12, 18),
            segment("B", 1, 10, 25),
            segment("A", 1, 20, 25, "review"),
            segment("A", 3, 1, 4),
        ],
    )


class ReportTests(unittest.TestCase):
    def test_half_open_and_discontinuous_clips(self):
        data = aggregate(sample())
        self.assertEqual([r["count"] for r in data["bins"]], [1, 2, 1, None, None, 1])
        self.assertEqual(data["bins"][2]["end"], 25540)
        self.assertEqual(data["episodes"][3]["offset"], 40540)
        self.assertEqual(data["confirmed"], 2)
        self.assertEqual(data["peaks"][0]["count"], 2)
        self.assertEqual(data["peaks"][0]["start"], 10000)
        with self.assertRaises(ValueError):
            aggregate(sample(), 0)

    def test_missing_duration_and_missing_number(self):
        g = sample()
        g["episodes"][1]["duration"] = None
        self.assertIsNone(aggregate(g)["episodes"][3]["offset"])
        del g["episodes"][1]
        self.assertIsNone(aggregate(g)["episodes"][3]["offset"])

    def test_unsearched_intervals_are_blank(self):
        g = sample()
        g["matches"] = []
        for v in g["videos"]:
            v["status"] = "unavailable"
        self.assertTrue(all(b["count"] is None for b in aggregate(g)["bins"]))

    def test_long_unindexed_tail(self):
        g = sample()
        g["episodes"] = [dict(ep=i, duration=90, indexed=i <= 2) for i in range(1, 90)]
        g["matches"][-1]["ep"] = 2
        data = aggregate(g)
        visible, total, note = _plot_range(data)
        self.assertEqual(list(visible), [1, 2])
        self.assertEqual(total, 180000)
        self.assertIn("87 集未索引", note)
        self.assertEqual(len(data["bins"]), 89 * 9)
        self.assertTrue(all(b["count"] is None for b in data["bins"][18:]))

    def test_png_archive_workbook(self):
        out = Path(__file__).resolve().parents[1] / "work" / ("report-" + uuid4().hex)
        out.mkdir(parents=True)
        try:
            other = sample()
            other.update(key="unknown", title="=1+2", episodes=[], matches=[])
            for v in other["videos"]:
                v.update(status="missing_source", url="https://cdn.example/test?sig=secret")
            summary = export(out, [sample(), other])
            self.assertEqual(summary, dict(charts=2, curves=1, overviews=1))
            with ZipFile(out / "charts.zip") as archive:
                self.assertEqual(len(archive.namelist()), 2)
                for name in archive.namelist():
                    self.assertEqual(Path(name).name, name)
                    with Image.open(out / "charts" / name) as im:
                        self.assertEqual(im.size, (1920, 1080))
                        im.verify()
            book = load_workbook(out / "results.xlsx")
            self.assertEqual(len(book.sheetnames), 5)
            self.assertEqual(book["定位明细"]["I6"].value, 41.54)
            self.assertEqual(book["剧目汇总"]["D2"].value, "1234567890123456789")
            self.assertEqual(book["剧目汇总"]["A3"].data_type, "s")
            self.assertEqual(book["定位明细"]["N2"].data_type, "s")
            self.assertEqual(
                book["视频状态"]["H2"].hyperlink.target, "https://facebook.com/watch?v=123"
            )
            self.assertIsNone(book["视频状态"]["H4"].hyperlink)
            self.assertIsNone(book["区间统计"]["I5"].value)
            self.assertEqual(book["待处理"].max_row, 4)
            book.close()
        finally:
            for path in (out / "charts").glob("*.png"):
                path.unlink()
            if (out / "charts").exists():
                (out / "charts").rmdir()
            (out / "charts.zip").unlink(missing_ok=True)
            (out / "results.xlsx").unlink(missing_ok=True)
            out.rmdir()


if __name__ == "__main__":
    unittest.main()
