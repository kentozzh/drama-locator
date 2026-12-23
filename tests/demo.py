"""Run an offline two-episode example with artificial pictures and sound."""
import csv
import subprocess
import sys
import tempfile
from pathlib import Path

from test_engine import video


def main():
    root = Path(__file__).resolve().parents[1]
    demo = root / "runs"
    demo.mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="example-", dir=demo))
    video(work / "one.mp4", 48)
    video(work / "two.mp4", 76)
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error",
         "-ss", "8", "-t", "6", "-i", "one.mp4", "-t", "12", "-i", "two.mp4",
         "-filter_complex", "[0:v][0:a][1:v][1:a]concat=n=2:v=1:a=1", "cut.mp4"],
        cwd=work, check=True,
    )
    for name, rows in [
        ("clips.csv", [["剧名", "素材视频地址"], ["Demo", "cut.mp4"]]),
        ("episodes.csv", [["剧名", "集数", "原片地址"], ["Demo", 1, "one.mp4"], ["Demo", 2, "two.mp4"]]),
    ]:
        with (work / name).open("w", encoding="utf-8-sig", newline="") as out:
            csv.writer(out).writerows(rows)
    subprocess.run(
        [sys.executable, "-X", "utf8", str(root / "scripts" / "run.py"), "run",
         "--input", "clips.csv", "--sources", "episodes.csv", "--allow-local",
         "--offline", "--no-discovery", "--cache", "cache", "--out", "result"],
        cwd=work, check=True,
    )
    print(work / "result" / "results.xlsx")


if __name__ == "__main__":
    main()
