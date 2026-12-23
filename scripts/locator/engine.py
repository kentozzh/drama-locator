"""Local, deterministic near-copy search against a single cut of a drama.

The index holds time-ordered 4 Hz fingerprints, not decoded media. Window
scores are cosine similarities, not probabilities. Designed for normal-speed
excerpts, including montages. It intentionally leaves weak matches unassigned.
"""

from __future__ import annotations

import json
import math
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np

FPS = 4
RATE = 8000
WINDOW = 3 * FPS
STEP = FPS // 2
VERSION = "av4-v1"
MATCH_VERSION = "window-av4-center-phase-edge-lag-v5"


def _read(command: list[str]) -> bytes:
    proc = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        timeout=300,
        check=False,
    )
    if proc.returncode:
        detail = proc.stderr.decode("utf8", "replace").strip().splitlines()
        raise ValueError(f"{command[0]} failed: {detail[-1][:240] if detail else proc.returncode}")
    return proc.stdout


def _unit(x, minimum):
    size = np.linalg.norm(x, axis=1, keepdims=True)
    return np.divide(x, size, out=np.zeros_like(x), where=size > minimum)


def _audio(raw: bytes) -> np.ndarray:
    """Log band energies with local spectral subtraction to reject steady tones."""
    pcm = np.frombuffer(raw, "<i2").astype("f") / 32768
    hop = RATE // FPS
    n = len(pcm) // hop
    samples = pcm[: n * hop].reshape(n, hop)
    taper = np.hanning(500).astype("f")
    edges = np.rint(np.geomspace(8, 240, 33)).astype(int)
    features = np.empty((n, 32), dtype="f")
    for i in range(0, n, 512):
        windows = samples[i : i + 512].reshape(-1, 4, 500) * taper
        mag = np.abs(np.fft.rfft(windows, axis=-1)).mean(axis=1)
        groups = np.add.reduceat(mag, edges, axis=1)[:, :-1]
        features[i : i + 512] = np.log(np.maximum(groups, 0.015))
    features -= features.mean(axis=1, keepdims=True)
    means = np.cumsum(np.pad(features, ((1, 0), (0, 0))), axis=0, dtype="d")
    row = np.arange(n)
    lo, hi = np.maximum(0, row - 6), np.minimum(n, row + 7)
    features -= (means[hi] - means[lo]) / (hi - lo)[:, None]
    features[np.max(np.abs(samples), axis=1) < 0.003] = 0
    return _unit(features, 0.65)


def _visual(raw: bytes) -> np.ndarray:
    # Suppress overlaid top/bottom captions and normalize luminance/contrast.
    frame = np.frombuffer(raw, np.uint8).reshape(-1, 14, 10)[:, 2:12, :]
    data = frame.astype("f").reshape(-1, 100)
    data -= data.mean(axis=1, keepdims=True)
    return _unit(data, 50)


def extract(path: str, *, strict=False) -> dict[str, np.ndarray]:
    """Extract pickle-free fingerprints from a downloaded or local media file."""
    local = Path(path).resolve(strict=True)
    if not local.is_file():
        raise ValueError("Expected a media file")
    options = ["-v", "error", "-protocol_whitelist", "file,pipe"]
    info = json.loads(
        _read(
            [
                "ffprobe",
                *options,
                "-show_entries",
                "format=duration,start_time:stream=codec_type,duration,start_time",
                "-of",
                "json",
                str(local),
            ]
        )
    )
    fmt = info.get("format", {})
    streams = info.get("streams", [])
    duration = float(
        fmt.get("duration") or max((float(s.get("duration", 0)) for s in streams), default=0)
    )
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Media duration unavailable")
    if duration > 6 * 3600:
        raise ValueError("Split media over six hours into episodes before indexing")
    length = math.ceil(duration * FPS)
    fingerprints = {"duration": np.array([duration], dtype="d")}
    options = [
        "ffmpeg",
        *(["-xerror"] if strict else []),
        *options,
        "-nostdin",
        "-threads",
        "2",
        "-filter_threads",
        "1",
        "-i",
        str(local),
    ]
    tracks = {
        "audio": (32, _audio, ["-map", "0:a:0", "-ac", "1", "-ar", str(RATE), "-f", "s16le"]),
        "video": (
            100,
            _visual,
            [
                "-map",
                "0:v:0",
                "-vf",
                f"fps={FPS},scale=10:14:flags=area",
                "-pix_fmt",
                "gray",
                "-f",
                "rawvideo",
            ],
        ),
    }
    readable = False
    for key, (width, convert, args) in tracks.items():
        stream = next((s for s in streams if s["codec_type"] == key), None)
        data = np.zeros((length, width), dtype="f")
        if stream:
            offset = float(stream.get("start_time", 0)) - float(fmt.get("start_time", 0))
            first = max(0, round(offset * FPS))
            signal = convert(_read([*options, *args, "pipe:1"]))
            if first < length and len(signal):
                data[first : first + len(signal)] = signal[: length - first]
                readable = True
        fingerprints[key] = data
    if not readable:
        raise ValueError("No decodable audio or video")
    return fingerprints


@dataclass
class Index:
    audio: np.ndarray
    video: np.ndarray
    center: np.ndarray
    starts: np.ndarray
    episodes: list[int]
    durations: list[float]
    valid: np.ndarray


def _center(video):
    """Re-normalize the interior to ignore persistent side frames and overlaid captions."""
    block = video.reshape(-1, 10, 10)[:, 1:9, 1:9].reshape(-1, 64)
    return _unit(block - block.mean(axis=1, keepdims=True), 0.15)


def build_index(references: dict[int, dict]) -> Index:
    """Build once per edition. Windows crossing any episode boundary are invalid."""
    episodes = sorted(references)
    track = [references[ep] for ep in episodes]
    sizes = [len(item["audio"]) for item in track]
    starts = np.cumsum([0, *sizes])
    valid = np.zeros(int(starts[-1]), dtype=bool)
    for start, end in zip(starts, starts[1:]):
        if end - start >= WINDOW:
            valid[start : end - WINDOW + 1] = True

    def stack(name, width):
        if not track:
            return np.zeros((0, width), dtype="f")
        return np.ascontiguousarray(np.concatenate([r[name] for r in track]), dtype="f")

    picture = stack("video", 100)
    return Index(
        stack("audio", 32),
        picture,
        _center(picture),
        starts,
        episodes,
        [float(x["duration"][0]) for x in track],
        valid,
    )


def _windows(query, reference, anchors):
    """Mean cosine along each possible three-second time alignment."""
    count = len(reference) - WINDOW + 1
    if not query.any() or not reference.any():
        return np.zeros((len(anchors), count), dtype="f")
    similarities = query @ reference.T
    scores = np.zeros((len(anchors), count), dtype="f")
    for t in range(WINDOW):
        scores += similarities[anchors + t, t : t + count]
    return scores / WINDOW


def _candidates(query, index):
    n = len(query["audio"])
    if n < WINDOW or not np.any(index.valid):
        return
    anchors = np.unique(np.r_[np.arange(0, n - WINDOW + 1, STEP), n - WINDOW])
    valid = index.valid[: len(index.valid) - WINDOW + 1]
    inset = _center(query["video"])
    # Bound the temporary similarity matrices when matching a long montage.
    batch = max(1, min(96, 2_000_000 // len(index.valid)))
    for chunk in range(0, len(anchors), batch):
        times = anchors[chunk : chunk + batch]
        start = int(times[0])
        sel = slice(start, times[-1] + WINDOW)
        audio = _windows(query["audio"][sel], index.audio, times - start)
        video = _windows(query["video"][sel], index.video, times - start)
        cropped = _windows(inset[sel], index.center, times - start)
        for q, a, v, c in zip(times, audio, video, cropped):
            # A still or near-identical pose is not useful independent evidence.
            frames = query["video"][q : q + WINDOW]
            variety = float(np.square(frames[FPS:] - frames[:-FPS]).sum(axis=1).mean())
            if variety < 0.025:
                v.fill(0)
            center_frames = inset[q : q + WINDOW]
            change = float(np.square(center_frames[FPS:] - center_frames[:-FPS]).sum(axis=1).mean())
            # Score every episode under the same comparison before measuring the runner-up margin.
            use_center = (c >= 0.85) & (c > v) & (change >= 0.10)
            v = np.where(use_center, c, v)
            # A corroborating modality breaks ties (e.g. shared music).
            rank = np.maximum(a, (v - 0.55) / 0.45) + 0.18 * np.minimum(a, v).clip(0, 1)
            rank[~valid] = -1
            # Resolve floating-point ties consistently for the review list.
            pos = int(np.argmax(rank >= rank.max() - 1e-5))
            with_center = bool(use_center[pos])
            if with_center:
                variety = change
            av, vv = float(a[pos]), float(v[pos])
            if av < 0.58 and vv < 0.85:
                continue
            episode = int(np.searchsorted(index.starts, pos, side="right") - 1)
            base = int(index.starts[episode])
            peak = float(rank[pos])
            # Suppress neighboring offsets in the same scene only.
            rank[max(base, pos - FPS) : min(index.starts[episode + 1], pos + FPS + 1)] = -1
            gap = peak - float(rank.max())
            # The same song under unrelated moving footage should not decide a match.
            has_picture = variety >= 0.025 and index.video[pos : pos + WINDOW].any()
            strong_a = av >= 0.76 and (not has_picture or vv >= 0.22)
            strong_v = vv >= 0.93 and variety >= 0.1
            corroborated = av >= 0.62 and vv >= 0.85
            certain = gap >= 0.075 and (strong_a or strong_v or corroborated)
            method = "audio+visual" if corroborated else "visual" if vv >= 0.85 else "audio"
            local = slice(int(q), int(q) + WINDOW)
            target = slice(pos, pos + WINDOW)
            A = (query["audio"][local] * index.audio[target]).sum(axis=1)
            V = (
                (center_frames * index.center[target])
                if with_center
                else (frames * index.video[target])
            ).sum(axis=1)
            visual_match = (V - 0.55) / 0.45
            if method == "audio+visual":
                quality = np.maximum(A, visual_match)
            else:
                quality = A if method == "audio" else visual_match
            yield (
                int(q),
                episode,
                pos - base - int(q),
                quality,
                certain,
                method,
                av,
                vv,
                gap,
                with_center,
            )


def _align(query, index):
    duration = float(query["duration"][0])
    winners = [None] * len(query["audio"])
    for q, ep, offset, quality, certain, method, av, vv, gap, center in _candidates(query, index):
        for i, value in enumerate(quality):
            if value < 0.25:
                continue
            weight = float(value) + 0.45 * max(av, vv) + 0.18 * certain
            candidate = (weight, ep, offset, certain, method, av, vv, gap, center)
            old = winners[q + i]
            if old is None or weight > old[0]:
                winners[q + i] = candidate

    # Connect short holes on a stable diagonal, never across episodes or jumps.
    groups = []
    for t, winner in enumerate(winners):
        if winner is None:
            continue
        if groups:
            prev_t, prev = groups[-1][-1]
            same = winner[1] == prev[1] and abs(winner[2] - prev[2]) <= 1
            if same and t - prev_t <= 3:
                groups[-1].append((t, winner))
                continue
        groups.append([(t, winner)])
    segments = []
    for group in groups:
        if len(group) < int(0.75 * WINDOW):
            continue
        ep = group[0][1][1]
        offset = float(np.median([x[2] for _, x in group])) / FPS
        start = max(group[0][0] / FPS, -offset)
        end = min((group[-1][0] + 1) / FPS, duration, index.durations[ep] - offset)
        if end - start < 2.5:
            continue
        confirmed = sum(x[3] for _, x in group)
        stats = np.asarray([x[5:8] for _, x in group])
        audio, video, gap = np.median(stats, axis=0)
        methods = {x[4] for _, x in group}
        method = next(iter(methods)) if len(methods) == 1 else "audio+visual"
        status = "confirmed" if confirmed >= max(WINDOW - 1, 0.75 * len(group)) else "review"
        score = audio if method == "audio" else video if method == "visual" else max(audio, video)
        segments.append(
            dict(
                ep=int(index.episodes[ep]),
                q_start=round(start, 3),
                q_end=round(end, 3),
                start=round(start + offset, 3),
                end=round(end + offset, 3),
                method=method,
                score=round(float(np.clip(score, 0, 1)), 4),
                status=status,
                metrics=dict(audio=float(audio), video=float(video), margin=float(gap)),
                evidence=f"audio={audio:.3f}, visual={video:.3f}, margin={gap:.3f}, "
                f"strong={confirmed}/{len(group)}, center={sum(x[8] for _, x in group)}/{len(group)}",
            )
        )
    return segments


def _shifted(index):
    """Evaluate a second sampling phase without mixing adjacent episodes."""

    def interpolate(track):
        out = track.copy()
        for a, b in zip(index.starts, index.starts[1:]):
            if b - a > 1:
                out[a : b - 1] = 0.5 * (track[a : b - 1] + track[a + 1 : b])
        return _unit(out, 0.10)

    video = interpolate(index.video)
    return Index(
        interpolate(index.audio),
        video,
        _center(video),
        index.starts,
        index.episodes,
        index.durations,
        index.valid,
    )


def _corroborate(segments, secondary, index):
    """Retain only a re-confirmation of the original episode, offset and time span."""
    delta = 0.5 / FPS
    for n, old in enumerate(segments):
        if old["status"] != "review" or old["metrics"]["audio"] < 0.45:
            continue
        for new in secondary:
            if new["status"] != "confirmed" or old["ep"] != new["ep"]:
                continue
            stats = new["metrics"]
            if stats["audio"] < 0.62 or stats["video"] < 0.90 or stats["margin"] < 0.12:
                continue
            old_offset = old["start"] - old["q_start"]
            new_offset = new["start"] - new["q_start"] + delta
            if abs(old_offset - new_offset) > 0.375:
                continue
            a = max(new["q_start"], old["q_start"])
            b = min(
                new["q_end"],
                old["q_end"],
                index.durations[index.episodes.index(new["ep"])] - new_offset,
            )
            if b - a < max(3, 0.70 * (old["q_end"] - old["q_start"])):
                continue
            segments[n] = dict(
                new,
                q_start=a,
                q_end=round(b, 3),
                start=round(a + new_offset, 3),
                end=round(b + new_offset, 3),
                evidence=new["evidence"] + ", phase=+0.125s",
            )
            break


def _edge_candidate(row, query):
    """Check only short, uncovered ends of a single strong, continuous match."""
    if row["status"] != "confirmed" or row["method"] != "audio+visual":
        return False
    stats = row["metrics"]
    left = row["q_start"]
    right = float(query["duration"][0]) - row["q_end"]
    return (
        stats["audio"] >= 0.62
        and stats["video"] >= 0.90
        and stats["margin"] >= 0.12
        and row["q_end"] - left >= 2 * WINDOW / FPS
        and 0.5 <= max(left, right) <= 1 + 1 / FPS
    )


def _refine_edges(query, old, shifted, secondary):
    """Require a stronger second alignment plus direct evidence for every added sample."""
    if len(secondary) != 1:
        return old
    new = secondary[0]
    if new["status"] != "confirmed" or new["ep"] != old["ep"] or new["method"] != "audio+visual":
        return old
    stats = new["metrics"]
    if stats["margin"] < 0.12 or any(stats[k] < old["metrics"][k] for k in ("audio", "video")):
        return old
    offset = new["start"] - new["q_start"] + 0.5 / FPS
    if abs(offset - (old["start"] - old["q_start"])) > 0.5 / FPS:
        return old
    episode = shifted.episodes.index(new["ep"])
    left = new["q_start"]
    right = min(new["q_end"], shifted.durations[episode] - offset)
    if left > old["q_start"] or right < old["q_end"]:
        return old
    edges = [(left, old["q_start"]), (old["q_end"], right)]
    added = 0
    for a, b in edges:
        if a == b:
            continue
        if b - a > 1 or not float(a * FPS).is_integer() or not float(b * FPS).is_integer():
            return old
        times = np.arange(int(a * FPS), int(b * FPS))
        source = times + shifted.starts[episode] + round((new["start"] - left) * FPS)
        # The last frame has no next sample within the episode for interpolation.
        if source[0] < shifted.starts[episode] or source[-1] + 1 >= shifted.starts[episode + 1]:
            return old
        audio = (query["audio"][times] * shifted.audio[source]).sum(axis=1)
        video = (_center(query["video"][times]) * shifted.center[source]).sum(axis=1)
        if audio.min() < 0.45 or audio.mean() < 0.62 or video.min() < 0.85 or video.mean() < 0.93:
            return old
        added += len(times)
    if not added:
        return old
    return dict(
        new,
        start=round(left + offset, 3),
        end=round(right + offset, 3),
        q_end=round(right, 3),
        evidence=new["evidence"] + f", phase=+0.125s, checked_edge={added}/{FPS} s",
    )


def _lagged(index, lag):
    """Move reference audio by one sample, zero-filling at each episode boundary."""
    if lag not in (-1, 1):
        raise ValueError("Only a one-sample audio lag is supported")
    audio = np.zeros_like(index.audio)
    for a, b in zip(index.starts, index.starts[1:]):
        if b - a < 2:
            continue
        if lag == 1:
            audio[a + 1 : b] = index.audio[a : b - 1]
        else:
            audio[a : b - 1] = index.audio[a + 1 : b]
    return replace(index, audio=audio)


def _lag_check(old, rows):
    """Both passes must redetect exactly the original cut on the same sampling grid."""
    if len(rows) != 1:
        return False
    new = rows[0]
    if new["status"] != "confirmed" or new["method"] != "audio+visual":
        return False
    if any(new[k] != old[k] for k in ("ep", "q_start", "q_end", "start", "end")):
        return False
    m = new["metrics"]
    return (
        m["margin"] >= 0.12
        and m["video"] >= 0.85
        and m["audio"] >= max(0.62, old["metrics"]["audio"] + 0.10)
    )


def _check_audio_lag(query, old, index):
    """Recheck one full-length AV candidate using two sample phases. Never extend or move it."""
    if old["status"] != "review" or old["method"] != "audio+visual":
        return old
    stats = old["metrics"]
    if (
        old["q_start"] != 0
        or old["q_end"] != round(float(query["duration"][0]), 3)
        or old["q_end"] < 2 * WINDOW / FPS
        or stats["audio"] < 0.45
        or stats["video"] < 0.85
        or stats["margin"] < 0.12
    ):
        return old
    duration = index.durations[index.episodes.index(old["ep"])]
    # Every delayed and interpolated sample must be supported by this episode.
    if old["start"] < 1 / FPS or old["end"] + 2 / FPS > duration:
        return old
    verified = None
    for lag in (-1, 1):
        adjusted = _lagged(index, lag)
        first = _align(query, adjusted)
        if not _lag_check(old, first):
            continue
        second = _align(query, _shifted(adjusted))
        if not _lag_check(old, second):
            continue
        if max(first[0]["metrics"]["video"], second[0]["metrics"]["video"]) < 0.90:
            continue
        if verified is not None:
            return old  # Neither lag is uniquely supported.
        verified = dict(
            first[0],
            evidence=first[0]["evidence"]
            + f", ref_audio={lag / FPS:+.3f}s, phase_check=+{0.5 / FPS:.3f}s"
            + f" ({second[0]['evidence']})",
        )
    return old if verified is None else verified


def match(query: dict, references: dict[int, dict] | Index) -> list[dict]:
    """Return non-overlapping matches in query order, times in seconds."""
    index = references if isinstance(references, Index) else build_index(references)
    found = _align(query, index)
    if any(m["status"] == "review" and m["metrics"]["audio"] >= 0.45 for m in found):
        _corroborate(found, _align(query, _shifted(index)), index)
        if len(found) == 1:
            found[0] = _check_audio_lag(query, found[0], index)
    elif len(found) == 1 and _edge_candidate(found[0], query):
        shifted = _shifted(index)
        found[0] = _refine_edges(query, found[0], shifted, _align(query, shifted))
    for row in found:
        row.pop("metrics")
    return found
