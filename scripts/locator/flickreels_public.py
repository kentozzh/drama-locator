"""Public FlickReels pages only. A catalogue unlock flag is not a media grant."""

from __future__ import annotations

import re
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import catalog

_CDN = "zshipricf.farsunpteltd.net"
_MAX_PLAYLIST = 256 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _records(doc):
    """Read scalar chapter metadata from the public page's Nuxt state."""
    table = doc.blocks.get("__NUXT_DATA__", [])
    if isinstance(table, list):
        for record in table:
            if not isinstance(record, dict) or "chapter_num" not in record:
                continue
            yield {key: table[i] for key, i in record.items() if type(i) is int and 0 <= i < len(table)}


def _same_chapter(row, title, ep):
    return (
        type(row.get("chapter_num")) is int
        and row["chapter_num"] == ep
        and catalog._norm(str(row.get("chapter_title") or "")) == catalog._norm(f"{title}-EP.{ep}")
        and str(row.get("chapter_id", "")).isdecimal()
    )


def _chapters(doc, title):
    chapters = {}
    for r in _records(doc):
        ep = r.get("chapter_num")
        if "is_lock" not in r or not _same_chapter(r, title, ep):
            continue
        if ep in chapters:
            chapters[ep] = None  # conflicting record
        else:
            chapters[ep] = r
    return chapters


def _unlocked(row):
    return type(row.get("is_lock")) is int and row["is_lock"] == 0


def _safe_url(url):
    if not isinstance(url, str):
        return False
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname == _CDN
        and parsed.username is None
        and parsed.port in (None, 443)
        and parsed.path.lower().endswith(".m3u8")
        and not re.search("preview|trial|trailer", parsed.path, re.I)
    )


def _candidate(page, title, ref, ep, source):
    path = urlsplit(page).path.rstrip("/")
    if catalog._site(page) != "flickreels" or not re.fullmatch(
        rf"/playlist/[^/]+/{re.escape(ref)}/episode-{ep}", path
    ):
        return ""
    doc = catalog._Page(catalog._read(page))
    if catalog._norm(" ".join(doc.heading)) != catalog._norm(f"{title} Episode {ep}"):
        return ""
    chapter = _chapters(doc, title).get(ep)
    if not chapter or not _unlocked(chapter) or chapter["chapter_id"] != source["chapter_id"]:
        return ""
    streams = [r for r in _records(doc) if "hls_url" in r and _same_chapter(r, title, ep)]
    if len(streams) != 1:
        return ""
    stream = streams[0]
    # FlickReels publishes both flags as 2 on its unlocked web player.
    if (
        stream["chapter_id"] != source["chapter_id"]
        or stream.get("is_need_pay") != 2
        or stream.get("is_pay_chapter") != 2
        or not _safe_url(stream["hls_url"])
    ):
        return ""
    duration = catalog._duration(source.get("duration"))
    total = catalog._duration(stream.get("total_duration"))
    if not duration or not total or abs(duration - total) > 1:
        return ""
    return stream["hls_url"]


def _probe(url):
    """Reject inaccessible, encrypted, oversized and non-HLS responses."""
    request = Request(url, headers={"User-Agent": "DramaLocator/1.0"})
    with build_opener(_NoRedirect()).open(request, timeout=10) as response:
        raw = response.read(_MAX_PLAYLIST + 1)
        if response.status != 200 or len(raw) > _MAX_PLAYLIST:
            return False
    lines = [s.strip() for s in raw.decode("utf-8-sig", "replace").splitlines() if s.strip()]
    return bool(
        lines
        and lines[0] == "#EXTM3U"
        and not any(line.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")) for line in lines)
        and any(line.startswith(("#EXT-X-STREAM-INF:", "#EXTINF:")) for line in lines)
        and any(not line.startswith("#") for line in lines)
    )


def enrich(page, title, external_id, episodes, *, raw=None):
    """Return new episode records. The caller still validates HLS resources and duration."""
    result = [dict(item) for item in episodes]
    try:
        found = re.fullmatch(r"/movie/[^/]+-(\d+)/?", urlsplit(page).path)
        if not found or catalog._site(page) != "flickreels":
            return result
        ref = found[1]
        if external_id and str(external_id) != ref:
            return result
        doc = catalog._Page(catalog._read(page) if raw is None else raw)
        if catalog._norm(" ".join(doc.heading)) != catalog._norm(title):
            return result
        records = _chapters(doc, title)
    except (OSError, ValueError, TypeError):
        return result

    stop = ""
    for item in result:
        if item.get("url"):
            continue
        ep = item["ep"]
        chapter = records.get(ep)
        item["public_unlocked"] = _unlocked(chapter) if chapter else None
        if not chapter:
            item["reason"] = "未核实官方分集记录"
        elif not _unlocked(chapter):
            item["reason"] = "官方目录未开放，需授权分集"
        elif stop:
            item["reason"] = f"目录标记开放，本剧先前请求{stop}，未继续探测"
        else:
            try:
                link = _candidate(item.get("page") or "", title, ref, ep, chapter)
                if not link:
                    item["reason"] = "目录标记开放，未核实对应完整免费分集"
                elif _probe(link):
                    item.update(url=link, reason="")
                else:
                    item["reason"] = "目录标记开放，播放清单格式不支持或受保护"
            except HTTPError as exc:
                item["reason"] = f"目录标记开放，读取公开分集返回 HTTP {exc.code}"
                if exc.code in (401, 403, 429) or exc.code >= 500:
                    stop = f"返回 HTTP {exc.code}"
            except OSError:
                item["reason"] = "读取公开分集时网络异常"
                stop = "遇到网络异常"
            except (ValueError, TypeError):
                item["reason"] = "官方分集页面格式变化"
    return result
