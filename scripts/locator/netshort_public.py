"""Optional NetShort episode metadata pass. No player tokens or media URLs are stored."""

from __future__ import annotations

import json
import re
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit

from locator import catalog

_LD = re.compile(
    r'<script\b[^>]*\btype=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.I | re.S
)
_ISO = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?")


def _seconds(value):
    m = _ISO.fullmatch(str(value))
    if not m:
        return 0.0
    h, m, s = (float(n or 0) for n in m.groups())
    duration = 3600 * h + 60 * m + s
    return duration if 0 < duration < 86400 else 0.0


def _number(link, ref):
    if catalog._site(link) != "netshort":
        return 0
    p = urlsplit(link)
    if p.query or p.fragment:
        return 0
    match = re.fullmatch(rf"/episode/[^/]+-{ref}(?:-ep-(\d+))?/?", p.path)
    return int(match[1] or 1) if match else 0


def _metadata(raw, link, title, ref, num, count):
    """Join the three public schema.org records before trusting any episode length."""
    for block in _LD.findall(raw):
        graph = json.loads(block).get("@graph", [])
        objects = {o.get("@type"): o for o in graph if isinstance(o, dict)}
        series = objects.get("TVSeries", {})
        episode = objects.get("TVEpisode", {})
        video = objects.get("VideoObject", {})
        series_url = series.get("url", "")
        if not (
            catalog._site(series_url) == "netshort"
            and re.fullmatch(rf"/full-episodes/[^/]+-{ref}/?", urlsplit(series_url).path)
            and catalog._norm(series.get("name", "")) == catalog._norm(title)
            and series.get("numberOfEpisodes") == count
            and episode.get("episodeNumber") == num
            and episode.get("url") == link
            and episode.get("partOfSeries", {}).get("@id")
            == series.get("@id")
            == series_url + "#series"
            and episode.get("video", {}).get("@id") == video.get("@id") == link + "#video"
            and video.get("isPartOf", {}).get("@id") == episode.get("@id") == link + "#episode"
        ):
            continue
        seconds = _seconds(video.get("duration"))
        if not seconds:
            continue
        free = episode.get("isAccessibleForFree")
        return seconds, free if isinstance(free, bool) else None
    raise ValueError("未核实分集元数据")


def enrich(page, title, external_id, episodes, *, budget=40):
    """Opt-in, one request per missing duration. Caller can reuse returned rows as cache.

    A free-to-watch flag alone never supplies a media URL. Structured durations
    are advisory and may be rounded. Keep all previously verified media intact.
    """
    result = [dict(e) for e in episodes]
    if catalog._site(page) != "netshort" or not title or not result:
        return result
    match = re.fullmatch(r"/full-episodes/[^/]+-(\d{1,30})/?", urlsplit(page).path)
    if not match or (external_id and str(external_id) != match[1]):
        return result
    ref = match[1]
    by_ep = {item["ep"]: item for item in result}
    if len(by_ep) != len(result):
        return result
    for num, row in sorted(by_ep.items()):
        if budget <= 0:
            break
        link = row.get("page", "")
        if not link or row.get("url") or row.get("duration"):
            continue
        try:
            if _number(link, ref) != num:
                continue
            budget -= 1
            raw = catalog._read(link)
            seconds, free = _metadata(raw, link, title, ref, num, len(result))
            row.update(duration=seconds, free=free)
            row["reason"] = (
                "官网标注可免费观看，暂无已核实的整集直链" if free else "官网未标注免费，请补授权原片"
            )
            # The series page only includes the first 20 links. The episode
            # page includes the rest in ordinary navigation, including paid pages.
            if any(not e.get("page") for e in result):
                for href in catalog._Page(raw).links:
                    candidate = urljoin(link, href)
                    target = by_ep.get(_number(candidate, ref))
                    if target is not None and not target.get("page"):
                        target["page"] = candidate
        except HTTPError as exc:
            row["reason"] = f"NetShort 目录 HTTP {exc.code}"
            if exc.code in (401, 403, 429) or exc.code >= 500:
                break
        except OSError:
            row["reason"] = "NetShort 目录暂不可读"
            break
        except (AttributeError, ValueError, TypeError, KeyError, IndexError):
            row["reason"] = "未核实官方集号或时长"
    return result
