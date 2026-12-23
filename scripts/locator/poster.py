"""Review hints from published episode stills. Never infer offsets or count these as clips."""

from __future__ import annotations

import io
import json
import os
import re
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from uuid import uuid4

import numpy as np
from PIL import Image

from . import (
    catalog,
    engine,
    extra_catalog,
    intake,
    media,
    netshort_public,
    shortmax_public,
)

_CDN = {
    "shortmax": "akamai-static.shorttv.live",
    "netshort": "awscover.netshort.com",
    "dramabox": "thwztvideo.dramaboxdb.com",
    "flickreels": "zshipricf.farsunpteltd.net",
    "stardusttv": "stardust-video.oss-cn-beijing.aliyuncs.com",
}
_MAX_IMAGE = 2 * 1024**2
_MAX_EPISODES = 240


def _shortmax(page, link, title, ref, count):
    web_id = re.fullmatch(r"/drama/[^/]+-(\d+)/?", urlsplit(page).path)
    if not web_id or not re.fullmatch(rf"/episode/[^/]+-{web_id[1]}-1/?", urlsplit(link).path):
        raise ValueError("ShortMax 分集与目录不一致")
    raw = catalog._read(link)
    shortmax_public._identity(raw, title, web_id[1], ref, count)
    data = catalog._Page(raw).blocks["__NUXT_DATA__"]

    def val(index):
        if type(index) is int and 0 <= index < len(data):
            return data[index]
        return None

    for node in data:
        if not isinstance(node, dict) or str(val(node.get("shortPlayId"))) != web_id[1]:
            continue
        if "shortPlayCode" not in node or not node.get("episodeList"):
            continue
        items = [val(i) for i in val(node["episodeList"])]
        return [(val(row["episodeNum"]), val(row.get("frameExtractionCover"))) for row in items]
    raise ValueError("缺少分集封面")


def _netshort(page, link, title, ref, count):
    m = re.fullmatch(r"/full-episodes/[^/]+-(\d+)/?", urlsplit(page).path)
    if not m or (ref and ref != m[1]) or netshort_public._number(link, m[1]) != 1:
        raise ValueError("NetShort 分集与目录不一致")
    raw = catalog._read(link)
    netshort_public._metadata(raw, link, title, m[1], 1, count)
    text = raw.replace(r"\"", '"')
    blocks = list(re.finditer(r'"videoEpisodeInfos":', text))
    if len(blocks) != 1:
        raise ValueError("分集来源不唯一")
    items = json.JSONDecoder().raw_decode(text[blocks[0].end() :])[0]
    return [(e["episodeNo"], e.get("episodeCover")) for e in items]


def _covers(g, site, count):
    page = g["page"]
    ref = str(g.get("external_id") or "")
    title = g["title"]
    if site == "stardusttv":
        raw = extra_catalog._read(page)
        if len(extra_catalog._tab(raw, title, site, ref, page)) != count:
            return []
        text = raw.replace(r"\"", '"')
        hit = re.search(r'"bookId":"([^"]+)","episodes":', text)
        rows = json.JSONDecoder().raw_decode(text[hit.end() :])[0]
        return [
            (row["serial_number"], row["cover"])
            for row in rows
            if re.fullmatch(
                rf"https://stardust-video\.oss-cn-beijing\.aliyuncs\.com/snapshot_url/{re.escape(ref)}/\d+\.png",
                row.get("cover") or "",
            )
        ]
    if site in {"shortmax", "netshort"}:
        link = next(e["page"] for e in g["episodes"] if e["ep"] == 1)
        if catalog._site(link) != site or urlsplit(link).query or urlsplit(link).fragment:
            return []
        read = _shortmax if site == "shortmax" else _netshort
        return read(page, link, title, ref, count)
    raw = catalog._read(page)
    if len(catalog._parse(raw, page, site, title, ref)) != count:
        return []
    doc = catalog._Page(raw)
    if site == "dramabox":
        items = doc.blocks["__NEXT_DATA__"]["props"]["pageProps"]["chapterList"]
        return [(int(e["index"]) + 1, e.get("cover")) for e in items]
    data = doc.blocks["__NUXT_DATA__"]
    result = []
    for e in data:
        fields = ("chapter_num", "chapter_title", "chapter_cover")
        if not isinstance(e, dict) or not all(
            type(e.get(k)) is int and 0 <= e[k] < len(data) for k in fields
        ):
            continue
        ep, label, image = (data[e[k]] for k in fields)
        if catalog._norm(str(label)) == catalog._norm(f"{title}-EP.{ep}"):
            result.append((ep, image))
    return result


def _allowed(url, site):
    if not isinstance(url, str):
        return False
    p = urlsplit(url)
    return p.scheme == "https" and p.netloc == _CDN[site] and not p.fragment


def _still(url, site):
    if not _allowed(url, site):
        return None
    with media.stream(url) as response:
        if not _allowed(response.geturl(), site):
            return None
        raw = response.read(_MAX_IMAGE + 1)
    if len(raw) > _MAX_IMAGE:
        return None
    with Image.open(io.BytesIO(raw), formats=["JPEG", "PNG", "WEBP"]) as image:
        if (
            image.width * image.height > 5_000_000
            or image.width < 64
            or not 0.40 <= image.width / image.height <= 0.8
        ):
            return None
        pixels = image.convert("L").resize((10, 14), Image.Resampling.BOX)
        row = engine._visual(pixels.tobytes())[0]
    return row if row.any() else None


def _cached(path, count):
    try:
        if path.stat().st_size > 256 * 1024:
            return {}
        with zipfile.ZipFile(path) as archive:
            if (
                archive.namelist() != ["frames.npy"]
                or archive.getinfo("frames.npy").file_size > 128 * 1024
            ):
                return {}
        with np.load(path, allow_pickle=False) as z:
            a = z["frames"]
        if a.shape != (count, 100) or a.dtype != np.float32 or not np.isfinite(a).all():
            return {}
        norm = np.linalg.norm(a, axis=1)
        if not np.all((norm == 0) | (abs(norm - 1) < 1e-4)):
            return {}
        return {i + 1: row for i, row in enumerate(a) if norm[i] > 0}
    except (OSError, ValueError, KeyError, EOFError, TypeError, zipfile.BadZipFile):
        return {}


def prepare(g, cache, *, refresh=False, workers=3, offline=False):
    """Cache only numeric features in episode order. Offline never requests a page or image."""
    try:
        page = g["page"]
        site = catalog._norm(g.get("platform") or "") or catalog._site(page)
        count = len(g["episodes"])
        if not 3 <= count <= _MAX_EPISODES or site not in _CDN:
            return {}
        if site == "stardusttv":
            if not re.fullmatch(r"https://dramatab\.com/series/[a-z0-9-]+", page):
                return {}
        elif catalog._site(page) != site:
            return {}
        if sorted(e["ep"] for e in g["episodes"]) != list(range(1, count + 1)):
            return {}
        identity = [
            engine.VERSION,
            "poster-v1",
            site,
            page,
            count,
            g["title"],
            str(g.get("external_id") or ""),
            g.get("version") or "",
        ]
        path = Path(cache) / "posters" / (intake.digest(json.dumps(identity)) + ".npz")
        existing = _cached(path, count) if offline or not refresh else {}
        if offline or len(existing) == count:
            return existing
        rows = _covers(g, site, count)
        if sorted(ep for ep, _ in rows) != list(range(1, count + 1)):
            return {}
        stop = threading.Event()

        def obtain(pair):
            ep, url = pair
            if ep in existing or stop.is_set():
                return ep, existing.get(ep)
            try:
                return ep, _still(url, site)
            except HTTPError as exc:
                if exc.code in {401, 403, 429} or exc.code >= 500:
                    stop.set()
            except (ValueError, OSError, Image.DecompressionBombError, SyntaxError):
                pass
            return ep, None

        with ThreadPoolExecutor(max_workers=max(1, min(4, workers))) as pool:
            posters = {ep: row for ep, row in pool.map(obtain, rows) if row is not None}
        if posters:
            frames = np.zeros((count, 100), dtype="f")
            for ep, row in posters.items():
                frames[ep - 1] = row
            path.parent.mkdir(exist_ok=True, parents=True)
            tmp = path.with_name(uuid4().hex + ".npz")
            try:
                np.savez_compressed(tmp, frames=frames)
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        return posters
    except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError, StopIteration):
        return {}


def _texture(center):
    """Compare local edges separately so shared light/dark backgrounds cannot decide alone."""
    images = center.reshape(-1, 8, 8)
    gradients = np.hstack(
        (np.diff(images, axis=1).reshape(-1, 56), np.diff(images, axis=2).reshape(-1, 56))
    )
    return engine._unit(gradients, 0.45)


def suggest(query, posters):
    """One conservative episode hint for human review. No time, status, or match records."""
    if len(posters) < 3:
        return None
    pictures = query.get("video")
    if pictures is None or len(pictures) < 4 or not pictures.any():
        return None
    episodes = sorted(posters)
    references = np.stack([posters[ep] for ep in episodes])
    crops = engine._center(references)
    edges = _texture(crops)
    maxima = np.full(len(episodes), -1, dtype="f")
    candidate = None
    for start in range(0, len(pictures), 1024):
        # A one-frame overlap keeps support at chunk boundaries.
        frames = pictures[max(start - 1, 0) : start + 1025]
        inner = engine._center(frames)
        full = frames @ references.T
        center = inner @ crops.T
        score = 0.4 * full + 0.6 * center
        maxima = np.maximum(maxima, score.max(axis=0))
        strong = (score >= 0.94) & (center >= 0.985) & (full >= 0.84)
        if not strong.any():
            continue
        support = (center >= 0.90) & (full >= 0.74)
        adjacent = np.zeros_like(support)
        adjacent[1:] |= support[:-1]
        adjacent[:-1] |= support[1:]
        strong &= adjacent
        if not strong.any():
            continue
        high = _texture(inner) @ edges.T
        strong &= high >= 0.94
        if not strong.any():
            continue
        frame, idx = np.unravel_index(np.argmax(np.where(strong, score, -1)), score.shape)
        peak = float(score[frame, idx])
        if candidate is None or peak > candidate[0]:
            offset = max(start - 1, 0) + int(frame)
            candidate = (peak, idx, float(center[frame, idx]), float(high[frame, idx]), offset)
    if candidate is None:
        return None
    peak, idx, center_score, edge_score, offset = candidate
    margin = peak - float(np.delete(maxima, idx).max())
    if margin < 0.10:
        return None
    # A repeated poster shown as a title card is not independent moving evidence.
    inner = engine._center(pictures[max(0, offset - engine.FPS) : offset + engine.FPS + 1])
    valid = inner[np.any(inner, axis=1)]
    if len(valid) < 4 or float(valid.var(axis=0).sum()) < 0.025:
        return None
    return {
        "ep": int(episodes[idx]),
        "score": round(min(1.0, peak), 4),
        "margin": round(margin, 4),
        "evidence": f"分集封面候选，待核对原片。中心相似度 {center_score:.3f}，边缘 {edge_score:.3f}，比对 {len(episodes)} 集",
    }
