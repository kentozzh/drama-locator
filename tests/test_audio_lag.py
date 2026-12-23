"""A one-sample AV offset needs the same unique full-length cut in both phases."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "scripts")
)
from locator import engine


def fixture():
    """A noisy 18-second synthetic clip from t=4, audio drawn one sample earlier."""
    rng = np.random.default_rng(1)

    def signal(n, width, rho):
        seq = rng.normal(size=(n, width)).astype("f")
        for i in range(1, n):
            seq[i] += rho * seq[i - 1]
        return engine._unit(seq, 0)

    ref = dict(duration=np.array([26.0]), audio=signal(104, 32, 0.4), video=signal(104, 100, 0.45))
    query = dict(duration=np.array([18.0]))
    for key, noise, lag in (("video", 0.36, 0), ("audio", 0.68, 1)):
        track = ref[key]
        cut = track[16 - lag : 88 - lag] * 0.75 + track[17 - lag : 89 - lag] * 0.25
        query[key] = engine._unit(cut + noise * signal(72, track.shape[1], 0), 0)
    return ref, query


class AudioLagTest(unittest.TestCase):
    def setUp(self):
        self.ref, self.query = fixture()
        self.index = engine.build_index({1: self.ref})
        (self.old,) = engine._align(self.query, self.index)
        self.good = dict(
            self.old, status="confirmed", metrics=dict(audio=0.76, video=0.95, margin=0.36)
        )

    def test_full_cut_needs_two_confirmations(self):
        self.assertEqual(self.old["status"], "review")
        baseline = [dict(self.old)]
        engine._corroborate(
            baseline, engine._align(self.query, engine._shifted(self.index)), self.index
        )
        self.assertEqual(baseline[0]["status"], "review")
        (hit,) = engine.match(self.query, self.index)
        self.assertEqual(hit["status"], "confirmed")
        self.assertEqual(
            [hit[k] for k in ("ep", "start", "end", "q_start", "q_end")], [1, 4, 22, 0, 18]
        )
        self.assertIn("ref_audio=+0.250s", hit["evidence"])
        self.assertIn("phase_check=+0.125s", hit["evidence"])
        self.assertNotIn("metrics", hit)

    def test_no_cross_episode_audio_or_mutation(self):
        index = engine.build_index({1: self.ref, 2: self.ref})
        before = index.audio.copy()
        ahead = engine._lagged(index, -1)
        delayed = engine._lagged(index, 1)
        for a, b in zip(index.starts, index.starts[1:]):
            self.assertFalse(ahead.audio[b - 1].any())
            self.assertFalse(delayed.audio[a].any())
            np.testing.assert_array_equal(ahead.audio[a : b - 1], before[a + 1 : b])
            np.testing.assert_array_equal(delayed.audio[a + 1 : b], before[a : b - 1])
        np.testing.assert_array_equal(index.audio, before)
        with self.assertRaises(ValueError):
            engine._lagged(index, 2)

    def test_weak_partial_short_and_boundary_candidates_are_untouched(self):
        cases = [
            dict(status="confirmed"),
            dict(method="visual"),
            dict(method="audio"),
            dict(q_start=0.25),
            dict(q_end=17.75),
            dict(start=0, end=18),
            dict(start=8, end=26),
            *[
                dict(metrics={**self.old["metrics"], k: low})
                for k, low in (("audio", 0.44), ("video", 0.84), ("margin", 0.11))
            ],
        ]
        with patch.object(engine, "_align", side_effect=AssertionError("unexpected recheck")):
            for changes in cases:
                original = dict(self.old, **changes)
                self.assertIs(engine._check_audio_lag(self.query, original, self.index), original)
            short = dict(self.old, q_end=5.75, end=9.75)
            self.assertIs(engine._check_audio_lag(dict(duration=[5.75]), short, self.index), short)

    def test_same_episode_and_identical_boundaries_at_both_phases(self):
        cases = [
            [],
            [self.good, self.good],
            [self.old],
            *[
                [dict(self.good, **change)]
                for change in (
                    dict(method="visual"),
                    dict(ep=2),
                    dict(start=4.25),
                    dict(end=21.75),
                    dict(q_start=0.25),
                    dict(q_end=17.75),
                    *[
                        dict(metrics={**self.good["metrics"], k: low})
                        for k, low in (("audio", 0.61), ("video", 0.84), ("margin", 0.11))
                    ],
                )
            ],
        ]
        for alternate in cases:
            with patch.object(engine, "_align", side_effect=[[self.good], alternate, []]):
                self.assertIs(engine._check_audio_lag(self.query, self.old, self.index), self.old)

    def test_ambiguous_or_marginal_lags_do_not_pass(self):
        weak = dict(self.good, metrics={**self.good["metrics"], "video": 0.89})
        little_gain = dict(self.good, metrics={**self.good["metrics"], "audio": 0.63})
        for rows in ([[self.good]] * 4, [[weak], [weak], []], [[little_gain], []]):
            with patch.object(engine, "_align", side_effect=rows):
                self.assertIs(engine._check_audio_lag(self.query, self.old, self.index), self.old)
        with patch.object(engine, "_align", side_effect=[[self.good], [self.good], []]):
            self.assertIn(
                "ref_audio=-0.250s",
                engine._check_audio_lag(self.query, self.old, self.index)["evidence"],
            )

    def test_no_ambiguity_or_montage_promotion(self):
        ambiguous = engine.match(self.query, {1: self.ref, 2: self.ref})
        self.assertFalse(any(m["status"] == "confirmed" for m in ambiguous))
        with (
            patch.object(engine, "_align", side_effect=[[dict(self.old), dict(self.old)], []]),
            patch.object(engine, "_check_audio_lag", side_effect=AssertionError("must skip montage")),
        ):
            self.assertEqual(len(engine.match(self.query, self.index)), 2)
        with patch.object(engine, "_align", return_value=[]):
            self.assertEqual(engine.match(self.query, self.index), [])


if __name__ == "__main__":
    unittest.main()
