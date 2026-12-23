"""Black-box tests using FFmpeg media generated only inside a temporary workspace."""

import os
import shutil
import subprocess
import sys
import unittest
import uuid
import wave
from pathlib import Path

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
import numpy as np

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "scripts")
)
from locator import engine


def video(path, seed, duration=18):
    """Each seeded clip has distinct picture cuts and changing tone mixtures."""
    rng = np.random.default_rng(seed)
    rate = 16000
    t = np.arange(rate // 5) / rate
    frequencies = rng.integers(140, 3200, size=(5 * duration, 4, 1))
    y = np.sin(2 * np.pi * frequencies * t).mean(axis=1) * np.hanning(len(t))
    wav = path.with_suffix(".wav")
    with wave.open(str(wav), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes((y * 30000).astype("<i2").tobytes())
    frames = rng.integers(0, 250, (duration * 2, 14, 10), dtype="u1")
    rgb = frames.repeat(8, 0).repeat(8, 1).repeat(8, 2)
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "gray",
            "-r",
            "16",
            "-s",
            "80x112",
            "-i",
            "pipe:0",
            "-i",
            str(wav),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        input=rgb.tobytes(),
        check=True,
    )


def clip(source, target, seconds, start, *options):
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-ss",
            str(start),
            "-i",
            str(source),
            "-t",
            str(seconds),
            *options,
            str(target),
        ],
        check=True,
    )
    return engine.extract(str(target))


class EdgeRefinementTest(unittest.TestCase):
    @staticmethod
    def excerpt():
        rng = np.random.default_rng(0)

        def frames(width, repeat):
            raw = rng.normal(size=(120 // repeat, width)).astype("f")
            values = np.repeat(raw, repeat, axis=0)
            return engine._unit(values - values.mean(axis=1, keepdims=True), 0)

        ref = dict(video=frames(100, 4), audio=frames(32, 1), duration=np.array([30.0]))
        index = engine.build_index({1: ref})
        shifted = engine._shifted(index)
        query = dict(
            audio=shifted.audio[15:95].copy(),
            video=shifted.video[15:95].copy(),
            duration=np.array([20.0]),
        )
        # A short internal dropout reduces the first window score, not the edge itself.
        for key in ("audio", "video"):
            query[key][6:8] = 0
        return index, shifted, query

    def test_verified_phase_recovers_clipped_leading_edge(self):
        index, _, query = self.excerpt()
        (initial,) = engine._align(query, index)
        self.assertGreater(initial["q_start"], 0)
        (hit,) = engine.match(query, index)
        self.assertEqual((hit["q_start"], hit["q_end"]), (0.0, 20.0))
        self.assertEqual((hit["start"], hit["end"]), (3.875, 23.875))
        self.assertIn("checked_edge=", hit["evidence"])

    def test_extension_needs_both_tracks_on_each_added_sample(self):
        index, shifted, query = self.excerpt()
        (old,) = engine._align(query, index)
        alternate = engine._align(query, shifted)
        for key in ("audio", "video"):
            damaged = {k: data.copy() for k, data in query.items()}
            damaged[key][0] = 0
            self.assertIs(engine._refine_edges(damaged, old, shifted, alternate), old)

    def test_extension_rejects_ambiguous_or_conflicting_alignment(self):
        index, shifted, query = self.excerpt()
        (old,) = engine._align(query, index)
        (good,) = engine._align(query, shifted)
        for other in [
            [],
            [good, good],
            [dict(good, ep=2)],
            [dict(good, start=good["start"] + 1)],
            [dict(good, status="review")],
            [dict(good, q_end=good["q_end"] - 1)],
            [dict(good, metrics={**good["metrics"], "margin": 0.01})],
        ]:
            self.assertIs(engine._refine_edges(query, old, shifted, other), old)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
class EngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workspace = Path(__file__).resolve().parents[1] / "work"
        workspace.mkdir(exist_ok=True)
        cls.root = workspace / f"engine-{uuid.uuid4().hex}"
        cls.root.mkdir()
        cls.addClassCleanup(shutil.rmtree, cls.root)
        cls.refs = {}
        for ep in [1, 2, 3]:
            video(cls.root / f"{ep}.mp4", ep)
            cls.refs[ep] = engine.extract(str(cls.root / f"{ep}.mp4"))
        cls.index = engine.build_index({ep: cls.refs[ep] for ep in (1, 2)})

    def verify(self, row, ep, q, r, length, status="confirmed"):
        self.assertEqual((row["ep"], row["status"]), (ep, status), row)
        for key, value in (("q_start", q), ("q_end", q + length), ("start", r), ("end", r + length)):
            self.assertAlmostEqual(row[key], value, delta=0.55, msg=str(row))

    def test_reencoded_cut(self):
        q = clip(self.root / "2.mp4", self.root / "cut.mp4", 7, 4.75, "-crf", "28")
        (hit,) = engine.match(q, self.index)
        self.verify(hit, 2, 0, 4.75, 7)

    def test_picture_only(self):
        q = clip(self.root / "1.mp4", self.root / "silent.mp4", 8, 2.5, "-an")
        (hit,) = engine.match(q, self.index)
        self.verify(hit, 1, 0, 2.5, 8)
        self.assertEqual(hit["method"], "visual")

    def test_audio_only(self):
        q = clip(self.root / "1.mp4", self.root / "voice.wav", 7, 6.25, "-vn")
        (hit,) = engine.match(q, self.index)
        self.verify(hit, 1, 0, 6.25, 7)
        self.assertEqual(hit["method"], "audio")

    def test_unrelated(self):
        self.assertFalse(engine.match(self.refs[3], self.index))
        self.assertFalse(engine.match(self.refs[1], {}))

    def test_bright_vertical_borders_with_silent_audio(self):
        query = dict(self.refs[1])
        framed = query["video"].copy().reshape(-1, 10, 10)
        framed[:, :, [0, -1]] = 1.0
        framed = framed.reshape(-1, 100)
        query["video"] = engine._unit(framed - framed.mean(axis=1, keepdims=True), 0)
        query["audio"] = np.zeros_like(query["audio"])
        (hit,) = engine.match(query, self.index)
        self.verify(hit, 1, 0, 0, 18)
        self.assertIn("center=", hit["evidence"])

    def test_ambiguous_repeat(self):
        q = clip(self.root / "1.mp4", self.root / "dup.mp4", 6, 3)
        (hit,) = engine.match(q, {1: self.refs[1], 2: self.refs[1]})
        self.verify(hit, 1, 0, 3, 6, status="review")

    def test_time_phase_requires_independent_confirmation(self):
        base = dict(
            status="review",
            ep=1,
            q_start=0.0,
            q_end=7.0,
            start=3.0,
            end=10.0,
            metrics=dict(audio=0.64, video=0.86, margin=0.24),
            evidence="base",
        )
        good = dict(
            base,
            status="confirmed",
            evidence="second",
            metrics=dict(audio=0.72, video=0.96, margin=0.41),
        )
        for diff in [
            dict(ep=2),
            dict(start=5),
            dict(q_end=2),
            dict(status="review"),
            dict(metrics=dict(audio=0.80, video=0.53, margin=0.40)),
        ]:
            rows = [base.copy()]
            engine._corroborate(rows, [{**good, **diff}], self.index)
            self.assertEqual(rows[0], base)
        rows = [base.copy()]
        engine._corroborate(rows, [good], self.index)
        self.assertEqual(rows[0]["start"], 3.125)
        self.assertEqual(rows[0]["end"], 10.125)
        self.assertEqual(rows[0]["status"], "confirmed")

    def test_phase_does_not_interpolate_across_episodes(self):
        idx = engine._shifted(self.index)
        edge = idx.starts[1] - 1
        np.testing.assert_allclose(idx.video[edge], self.index.video[edge], atol=1e-6)

    def test_unrelated_picture_same_music(self):
        query = dict(self.refs[1], video=self.refs[3]["video"])
        hits = engine.match(query, self.index)
        self.assertTrue(hits)
        self.assertTrue(all(x["status"] == "review" for x in hits), hits)

    def test_video_with_different_soundtrack(self):
        query = dict(self.refs[2], audio=self.refs[3]["audio"])
        (hit,) = engine.match(query, self.index)
        self.verify(hit, 2, 0, 0, 18)
        self.assertEqual(hit["method"], "visual")

    def test_single_frozen_frame_cannot_decide(self):
        fixed = dict(
            self.refs[1],
            audio=np.zeros_like(self.refs[1]["audio"]),
            video=np.repeat(self.refs[1]["video"][:1], len(self.refs[1]["video"]), axis=0),
        )
        self.assertEqual(engine.match(fixed, {1: fixed}), [])

    def test_montage_adjacent_cuts(self):
        query = {
            key: np.concatenate(
                [self.refs[2][key][28:52], self.refs[1][key][12:36], self.refs[2][key][4:28]]
            )
            for key in ("audio", "video")
        }
        query["duration"] = np.array([18.0])
        first, second, third = engine.match(query, self.index)
        self.verify(first, 2, 0, 7, 6)
        self.verify(second, 1, 6, 3, 6)
        self.verify(third, 2, 12, 1, 6)

    def test_montage(self):
        path = self.root / "montage.mp4"
        cmd = ["ffmpeg", "-loglevel", "error"]
        for ep, start in [(2, 7), (3, 2), (1, 3)]:
            cmd += ["-ss", str(start), "-t", "6", "-i", str(self.root / f"{ep}.mp4")]
        subprocess.run(
            cmd + ["-filter_complex", "[0:v][0:a][1:v][1:a][2:v][2:a]concat=n=3:v=1:a=1", str(path)],
            check=True,
        )
        first, second = engine.match(engine.extract(str(path)), self.index)
        self.verify(first, 2, 0, 7, 6)
        self.verify(second, 1, 12, 3, 6)


if __name__ == "__main__":
    unittest.main()
