"""Optional public catalogues. Metadata alone is never permission to index media.

The caller supplies two reviewed catalogue pages and dated free-range evidence.
Episode links must be explicitly published, not synthesized from platform IDs.
"""

import json
import math
import re
import unicodedata
from html import unescape
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("目录重定向，需重新核对")


def _read(page):
    req = Request(page, headers={"User-Agent": "DramaLocator/1.0", "Accept": "text/html"})
    with build_opener(_NoRedirect()).open(req, timeout=15) as response:
        raw = response.read(2_000_001)
        if "html" not in response.headers.get_content_type() or len(raw) > 2_000_000:
            raise ValueError("目录类型或长度异常")
    return raw.decode("utf-8")


def _norm(value):
    return "".join(c for c in unicodedata.normalize("NFKC", unescape(value)).casefold() if c.isalnum())


def _heading(raw, title):
    hit = re.search(r"<h1\b[^>]*>(.*?)</h1>", raw, flags=re.S | re.I)
    if not hit or not _norm(title) or _norm(re.sub("<[^>]+>", "", hit[1])) != _norm(title):
        raise ValueError("第三方目录剧名不一致")
    return _norm(re.sub("<[^>]+>", " ", raw[hit.end() : hit.end() + 1200]))


def _tab(raw, title, platform, external_id, page):
    header = _heading(raw, title)
    host_label = "stardust" if platform == "stardusttv" else "yourchannel"
    text = raw.replace(r"\"", '"')
    hit = re.search(r'"bookId":"([^"]+)","episodes":', text)
    if not hit or not external_id.isdecimal():
        raise ValueError("缺少可交叉核对的剧目 ID")
    rows = json.JSONDecoder().raw_decode(text[hit.end() :])[0]
    if not isinstance(rows, list) or not 0 < len(rows) <= 2000:
        raise ValueError("无可核对的分集数据")
    if f"{len(rows)}episodes{host_label}" not in header:
        raise ValueError("第三方目录平台或集数不一致")
    if platform == "yourchanneldrama" and external_id != hit[1]:
        raise ValueError("YourChannel 外部剧 ID 不一致")
    episodes = []
    for ep, item in enumerate(rows, 1):
        if item["serial_number"] != ep or type(item["is_locked"]) is not bool:
            raise ValueError("分集顺序或状态异常")
        if platform == "stardusttv" and item["chapter_id"] != f"sd{external_id}-{ep}":
            raise ValueError("StardustTV 剧目 ID 或集号不一致")
        duration = float(item.get("duration") or 0)
        if not math.isfinite(duration) or not 0 <= duration < 86400:
            raise ValueError("第三方分集时长异常")
        link = page if ep == 1 else ""
        candidate = urlsplit(page).path + "/episode-" + str(ep)
        if ep > 1 and f'href="{candidate}"' in raw:
            link = "https://dramatab.com" + candidate
        episodes.append(
            dict(
                ep=ep,
                duration=duration,
                url="",
                page=link,
                locked=item["is_locked"],
                provider="DramaTab（第三方目录）",
            )
        )
    return episodes


def _stardust(title, external_id, episodes, media_page, free_limit, evidence):
    """Only the independently reviewed free prefix, with identity tied to every CDN URL."""
    if type(free_limit) is not int or not 1 <= free_limit <= min(6, len(episodes)):
        raise ValueError("缺少经核对的免费集数，或超过首六集上限")
    page_id = re.fullmatch(r"https://everydrama\.com/drama/([a-z0-9-]+)-(\d+)", media_page)
    ref = re.fullmatch(r"https://shortguru\.com/play/([a-z0-9-]+)-\d+", evidence)
    if not page_id or not ref or _norm(page_id[1]) != _norm(title) or _norm(ref[1]) != _norm(title):
        raise ValueError("未配置对应剧目的公开依据和交叉目录")
    raw = _read(media_page)
    heading = _heading(raw, title)
    if f"stardusttv{len(episodes)}episodes" not in heading:
        raise ValueError("两个目录中的平台或集数不同")
    if not re.search(r"Play\s+EP\s+1\s+Free", raw, re.I):
        raise ValueError("未找到公开播放标识")
    tag = re.search(r'<script\b[^>]*\bid="ed-eps"[^>]*>(.*?)</script>', raw, re.S)
    obj = json.loads(tag[1]) if tag else {}
    urls = obj.get("urls", [])
    if (
        not isinstance(urls, list)
        or str(obj.get("page_id")) != page_id[2]
        or len(urls) != len(episodes)
    ):
        raise ValueError("交叉目录的剧目或分集数不一致")
    for e, url in zip(episodes[:free_limit], urls):
        ep = e["ep"]
        pattern = (
            rf"https://acdn-v-us\.stardust-tv\.com/prod/{re.escape(external_id)}/{ep}/[\w-]+\.m3u8"
        )
        if (
            e["locked"]
            or not e["duration"]
            or not isinstance(url, str)
            or not re.fullmatch(pattern, url)
        ):
            continue
        e.update(
            url=url,
            provider="DramaTab、EveryDrama（第三方目录） · StardustTV CDN",
            evidence=evidence,
            media_page=media_page,
        )


def discover(title, platform, external_id, source_url="", *, media_page="", free_limit=0, evidence=""):
    """No media is returned without explicit, independently reviewed public-range configuration."""
    result = dict(title=title, page="", episodes=[], expected=0, status="unresolved", reason="")
    site = _norm(platform or "")
    if site not in {"stardusttv", "yourchanneldrama"}:
        result["reason"] = "该平台不使用此目录"
        return result
    if not re.fullmatch(r"https://dramatab\.com/series/[a-z0-9-]+", source_url or ""):
        result["reason"] = "缺少已核验的第三方目录页"
        return result
    try:
        episodes = _tab(_read(source_url), title, site, str(external_id or ""), source_url)
        result.update(
            episodes=episodes,
            expected=len(episodes),
            status="catalog_only",
            page=source_url,
            reason="第三方目录，仅供核对。暂未取得可确认的公开完整分集",
        )
        if site == "stardusttv" and media_page:
            _stardust(title, str(external_id), episodes, media_page, free_limit, evidence)
            n = sum(bool(ep["url"]) for ep in episodes)
            if n:
                result.update(
                    status="partial" if n < len(episodes) else "available",
                    reason=f"第三方交叉目录，平台 CDN 有 {n} 集公开候选，建库须校验完整时长",
                )
    except (OSError, KeyError, TypeError, AttributeError, ValueError, IndexError) as exc:
        result["reason"] = f"第三方目录核验未通过（{type(exc).__name__}）"
    return result
