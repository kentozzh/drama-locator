"""Opt-in distribution catalogues. Never execute the page or infer an unlocked stream."""

from __future__ import annotations

import html
import json
import re
from collections import Counter
from urllib.error import HTTPError
from urllib.parse import parse_qs, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import catalog, media

PAGES = {
    "dramadog.app": ("DramaDog", r"/drama/[a-z0-9-]+/?"),
    "dramakoala.com": ("DramaKoala", r"/drama/[a-z0-9-]+/?"),
    "watchdrama.app": ("WatchDrama", r"/watch/[a-zA-Z0-9_-]+/?"),
    "edge.narto-drama.com": ("Narto", r"/detail/watch/[a-zA-Z0-9-]+/1/?"),
}
PLATFORMS = {
    "stardusttv": {"stardust", "stardusttv"},
    "yourchanneldrama": {"yourchannel", "yourchanneldrama"},
}
LIMIT = 4_000_000


def _https(value):
    if (
        not isinstance(value, str)
        or not value.startswith("https://")
        or any(c.isspace() or c == "\\" for c in value)
    ):
        return False
    try:
        p = urlsplit(value)
        return bool(p.hostname and p.username is None and p.port in (443, None) and not p.fragment)
    except ValueError:
        return False


def _site(url):
    if not _https(url):
        raise ValueError("需要 HTTPS 公开剧页")
    p = urlsplit(url)
    if p.hostname not in PAGES or not re.fullmatch(PAGES[p.hostname][1], p.path):
        raise ValueError("分发目录的域名或剧页格式不支持")
    if p.query and not (
        p.hostname == "edge.narto-drama.com" and re.fullmatch(r"lang=[a-zA-Z-]{2,10}", p.query)
    ):
        raise ValueError("分发剧页不能含凭证或临时参数")
    return PAGES[p.hostname][0]


class _Redirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if (
            not _https(newurl)
            or urlsplit(req.full_url).hostname != urlsplit(newurl).hostname
            or urlsplit(req.full_url).path.rstrip("/") != urlsplit(newurl).path.rstrip("/")
            or urlsplit(req.full_url).query != urlsplit(newurl).query
        ):
            raise ValueError("不允许跳转至其他目录")
        media.check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read(url):
    media.check_url(url)
    req = Request(url, headers={"User-Agent": "DramaLocator/1.0", "Accept-Encoding": "identity"})
    with build_opener(_Redirect).open(req, timeout=18) as response:
        raw = response.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise ValueError("剧页过大")
        return raw.decode("utf-8-sig")


def _identity(doc, g, site):
    heading = re.search(r"<h1\b[^>]*>(.*?)</h1>", doc, re.I | re.S)
    if not heading:
        raise ValueError("剧页缺少作品标题")
    title = html.unescape(re.sub("<[^>]*>", "", heading[1])).strip()
    if site == "Narto" and catalog._norm(title) != catalog._norm(g["title"]):
        title = re.sub(r"\s+\((?:19|20)\d{2}\)$", "", title)
    if not catalog._norm(title) or catalog._norm(title) != catalog._norm(g["title"]):
        raise ValueError("剧名不一致")
    flat = re.sub(r"<(script|style)\b.*?</\1>", " ", doc, flags=re.S | re.I)
    return " ".join(html.unescape(re.sub("<[^>]*>", " ", flat)).split())


def _check_platform(g, provider):
    wanted = catalog._norm(g.get("platform") or "")
    if wanted and catalog._norm(provider) not in PLATFORMS.get(wanted, {wanted}):
        raise ValueError("分发平台不匹配")


def _dog(doc, flat, page, g, count):
    if not re.search(rf"\bEpisode\s+1\s+of\s+{count}\s+All episodes free\b", flat, re.I):
        raise ValueError("未核实完整免费目录")
    provider = re.search(r"Home\s*/\s*([^/]{1,64}?)\s*/", flat, re.I)
    if not provider:
        raise ValueError("缺少平台信息")
    _check_platform(g, provider[1])
    # URL-only arrays are safe to map only when the displayed episode sequence is complete.
    sequence = " ".join(map(str, range(1, count + 1)))
    if not re.search(r"(?<!\d)" + re.escape(sequence) + r"(?!\s+\d|\d)", flat):
        raise ValueError("分集顺序未核实")
    links = set(re.findall(r"""<link\b[^>]*?\bhref=["'](/api/eps/[a-zA-Z0-9_-]+)["']""", doc, re.I))
    if len(links) != 1:
        raise ValueError("分集目录地址缺失或不唯一")
    data = json.loads(_read(urljoin(page, links.pop())))
    if not isinstance(data, list):
        raise ValueError("列表格式不支持")
    return [
        s["urls"]
        for s in data
        if isinstance(s, dict)
        and isinstance(s.get("urls"), list)
        and len(s["urls"]) == count
        and s.get("host")
        and _access(s)
    ]


def _ordinals(rows, count, *, allow_zero=False):
    if not isinstance(rows, list) or len(rows) != count:
        raise ValueError("集数不符")
    nums = []
    for r in rows:
        if not re.fullmatch(r"\d{1,4}", str(r["number"])):
            raise ValueError("编号无效")
        nums.append(int(r["number"]))
    shift = 1 if allow_zero and sorted(nums) == list(range(count)) else 0
    if sorted(n + shift for n in nums) != list(range(1, count + 1)):
        raise ValueError("存在重号或缺号")
    ordered = [None] * count
    for n, r in zip(nums, rows):
        title = str(r.get("title") or "").strip()
        label = re.fullmatch(r"(?:ep(?:isode)?\.?\s*|第\s*)0*(\d+)\s*集?", title, re.I)
        if (
            (shift and not label)
            or (label and int(label[1]) != n + shift)
            or re.search(r"\b(?:trailer|preview|teaser|recap)\b|预告|預告|试看", title, re.I)
        ):
            raise ValueError("无法确认正片编号")
        ordered[n + shift - 1] = r
    return ordered


def _access(row):
    return not any(
        row.get(k)
        for k in (
            "drm",
            "isLocked",
            "is_locked",
            "isPreview",
            "is_preview",
            "requiresPurchase",
            "isPaid",
            "locked",
            "needsUnlock",
            "requiresLogin",
            "requiresAd",
            "requiresReward",
            "isVip",
            "encrypted",
        )
    ) and all(row.get(k, True) is True for k in ("is_playable", "isPlayable", "isFree", "is_free"))


def _watch(doc, flat, page, g, count):
    if not re.search(rf"\bWatch All {count} Episodes Free\b", flat, re.I):
        raise ValueError("未标明整剧免费")
    # Decode only literal JSON in the serialized page payload. Never evaluate JS.
    chunks = []
    for block in re.findall(r"<script\b[^>]*>(.*?)</script>", doc, re.I | re.S):
        match = re.fullmatch(r"\s*self\.__next_f\.push\((\[1,.*\])\)\s*;?\s*", block, re.S)
        if match:
            item = json.loads(match[1])
            if len(item) == 2 and isinstance(item[1], str):
                chunks.append(item[1])
    text = "".join(chunks)
    hits = list(re.finditer(r'\{"video":\{', text))
    if not 0 < len(hits) <= 16:
        raise ValueError("未找到明确剧目")
    found = []
    for hit in hits:
        obj, _ = json.JSONDecoder().raw_decode(text, hit.start())
        if (
            obj.get("video", {}).get("id") == urlsplit(page).path.rstrip("/").split("/")[-1]
            and "episodes" in obj
        ):
            found.append(obj)
    if len(found) != 1:
        raise ValueError("未核对站内剧目编号")
    payload = found[0]
    meta = payload["video"]
    if catalog._norm(meta["title"]) != catalog._norm(g["title"]) or not _access(meta):
        raise ValueError("分集记录剧名不匹配")
    site = catalog._norm(g.get("platform") or "")
    ref = str(g.get("external_id") or "")
    bare = str(payload.get("bareSeriesId") or "")
    provider = catalog._norm(meta.get("provider") or "")
    if site == "shortmax" and provider == "vibeshort":
        # This catalogue uses the web ID, not the platform's external content code.
        official = g.get("source") or g.get("page") or ""
        if not (
            catalog._site(official) == "shortmax"
            and re.fullmatch(r"\d+", bare)
            and urlsplit(official).path.rstrip("/").endswith("-" + bare)
        ):
            raise ValueError("需核实 ShortMax 页面编号")
    else:
        _check_platform(g, provider)
        if site in {"netshort", "dramabox", "stardusttv", "flickreels"} and ref and ref != bare:
            raise ValueError("平台剧目编号冲突")
    episodes = _ordinals(payload["episodes"], count, allow_zero=True)
    if len({str(r["episodeId"]) for r in episodes if r.get("episodeId")}) != count:
        raise ValueError("分集标识不完整或有重复")
    return [[r.get("streamUrl") if _access(r) else None for r in episodes]]


def _narto(doc, page, g, count):
    lang = parse_qs(urlsplit(page).query).get("lang", [""])[0]
    if g.get("locale") and catalog._norm(lang) != catalog._norm(g["locale"]):
        raise ValueError("版本语言不符")
    hit = list(re.finditer(r"\bconst\s+episodeItemsRaw\s*=\s*", doc))
    if len(hit) != 1:
        raise ValueError("分集数组缺失或歧义")
    items, _ = json.JSONDecoder().raw_decode(doc, hit[0].end())
    ordered = _ordinals(items, count)
    urls = []
    for ep, r in enumerate(ordered, 1):
        if int(r.get("route_episode_number", ep)) != ep:
            raise ValueError("分集路由编号冲突")
        if r.get("provider"):
            _check_platform(g, r["provider"])
        urls.append(r.get("play_url") if _access(r) and r.get("is_playable") is True else None)
    return [urls]


def _lists(doc, flat, page, g, count, site):
    if site in {"DramaDog", "DramaKoala"}:
        return _dog(doc, flat, page, g, count)
    if site == "WatchDrama":
        return _watch(doc, flat, page, g, count)
    return _narto(doc, page, g, count)


def supplement(g, info, *, numbers=None):
    """Populate empty entries only. The caller still must validate each entire media file."""
    page = g.get("partner_page")
    result = dict(provider="", available=0, added=0, duplicates=0)
    if not page:
        return result
    try:
        site = _site(page)
        result["provider"] = site
        rows = info["episodes"]
        count = int(info.get("expected") or len(rows))
        if not 1 <= count <= 2000 or sorted(r["ep"] for r in rows) != list(range(1, count + 1)):
            raise ValueError("基准目录不完整")
        missing = [
            e
            for e in rows
            if not e.get("cache_key") and not e.get("url") and (numbers is None or e["ep"] in numbers)
        ]
        if not missing:
            return result
        doc = _read(page)
        flat = _identity(doc, g, site)
        arrays = _lists(doc, flat, page, g, count, site)
        if not arrays:
            raise ValueError("未读到同版完整分集目录")
        usable = {n: [] for n in range(1, count + 1)}
        for source in arrays:
            if len(source) != count:
                raise ValueError("分集数量不符")
            paths = [urlsplit(u)[:3] if _https(u) else None for u in source]
            repeated = Counter(p for p in paths if p)
            for n, (key, u) in enumerate(zip(paths, source), 1):
                if key and repeated[key] == 1:
                    if u not in usable[n]:
                        usable[n].append(u)
                elif key:
                    result["duplicates"] += 1
        result["available"] = sum(bool(v) for v in usable.values())
        for e in missing:
            pool = usable[e["ep"]]
            if pool:
                e.update(url=pool[0], provider=site, reason="")
                if len(pool) > 1:
                    e["fallback_url"] = pool[1]
                result["added"] += 1
        if result["added"]:
            info["manual"] = True
        else:
            result["reason"] = "没有可用缺集"
    except HTTPError as ex:
        result["reason"] = f"分发目录 HTTP {ex.code}"
    except (
        ValueError,
        OSError,
        TypeError,
        IndexError,
        KeyError,
        AttributeError,
        RecursionError,
        OverflowError,
    ):
        result["reason"] = "目录不可读或未通过剧名、版本、集号及公开范围核验"
    return result
