"""Read official, public series catalogues. Only explicit free MP4s are media.

Page links, advertised episode counts and durations are useful even without a
playable source. Never turn a watch page, a trial, or a locked item into one.
"""

import json
import math
import re
import unicodedata
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

_HOSTS = {
    "dramabox": "dramabox.com",
    "flickreels": "flickreels.net",
    "netshort": "netshort.com",
    "shortmax": "shorttv.live",
}


def _site(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.username is not None or parsed.port not in (None, 443):
        return ""
    return next((k for k, v in _HOSTS.items() if parsed.hostname in (v, "www." + v)), "")


class _Redirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _site(newurl) != _site(req.full_url) or not _site(newurl):
            raise ValueError("剧页跳转至未支持的域名")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read(url):
    if not _site(url):
        raise ValueError("原剧页面必须为受支持平台的 HTTPS 链接")
    request = Request(url, headers={"User-Agent": "DramaLocator/1.0", "Accept": "text/html"})
    with build_opener(_Redirect).open(request, timeout=12) as response:
        raw = response.read(3_000_001)
        if len(raw) > 3_000_000 or "html" not in response.headers.get_content_type():
            raise ValueError("原剧目录超长或非网页")
        return raw.decode("utf-8", "replace")


def _norm(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def _candidate(site, title, ref):
    if not re.fullmatch(r"[0-9]{1,30}", ref):
        return ""
    title = title.strip()
    if site == "dramabox":
        return f"https://www.dramabox.com/drama/{ref}/" + quote(title.replace(" ", "-"), safe="")
    slug = re.sub(r"[-\s]+", "-", re.sub(r"[^\w\s-]", "", title.casefold())).strip("-")
    if site == "netshort":
        return f"https://netshort.com/full-episodes/{quote(slug)}-{ref}"
    if site == "flickreels":
        return f"https://www.flickreels.net/movie/{quote(slug)}-{ref}"
    # ShortMax's external play code and public page ID are different namespaces.
    return ""


class _Page(HTMLParser):
    def __init__(self, raw):
        super().__init__()
        self.links, self.words, self.heading = [], [], []
        self.blocks = {}
        self._skip, self._h1, self._script = False, False, ""
        self.feed(raw)
        self.close()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and a.get("href"):
            self.links.append(a["href"])
        if tag == "h1":
            self._h1 = True
        if tag in ("script", "style"):
            self._skip = True
            self._script = a.get("id", "")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip, self._script = False, ""
        if tag == "h1":
            self._h1 = False

    def handle_data(self, text):
        if self._script in ("__NEXT_DATA__", "__NUXT_DATA__"):
            self.blocks[self._script] = json.loads(text)
        if not self._skip:
            self.words.append(text)
            if self._h1:
                self.heading.append(text)


def _duration(value):
    try:
        v = float(value)
        return v if math.isfinite(v) and v > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def _flick_durations(doc, title, episodes):
    # Public SSR chapter records reference their scalar values by table index.
    table = doc.blocks.get("__NUXT_DATA__", [])
    if not isinstance(table, list):
        return
    for record in table:
        fields = ("chapter_num", "chapter_title", "duration")
        if not isinstance(record, dict) or not all(
            type(record.get(k)) is int and 0 <= record[k] < len(table) for k in fields
        ):
            continue
        ep, label, value = (table[record[k]] for k in fields)
        if type(ep) is int and ep in episodes and _norm(str(label)) == _norm(f"{title}-EP.{ep}"):
            episodes[ep]["duration"] = _duration(value)


def _dramabox(doc, ref, title, episodes):
    data = doc.blocks["__NEXT_DATA__"]["props"]["pageProps"]
    book = data["bookInfo"]
    if (
        str(book["bookId"]) != ref
        or _norm(book["bookName"]) != _norm(title)
        or int(book["chapterCount"]) != len(episodes)
    ):
        raise ValueError("原剧 ID、标题或分集数不一致")
    seen = set()
    for item in data["chapterList"]:
        ep = int(item["index"]) + 1
        if ep not in episodes or ep in seen:
            raise ValueError("原剧目录存在冲突的集号")
        seen.add(ep)
        row = episodes[ep]
        row["duration"] = _duration(item.get("duration")) / 1000
        url = item.get("mp4") or ""
        media = urlsplit(url)
        # The site also publishes sample URLs for locked episodes and suggested
        # titles. Restrict to the selected show's explicitly unlocked chapters.
        if (
            item.get("unlock") is True
            and item.get("chapterPrice") == 0
            and not item.get("m3u8Flag")
            and not item.get("isPreview")
            and media.scheme == "https"
            and media.hostname == "hwvideoseo.dramaboxdb.com"
            and media.username is None
            and media.port in (443, None)
            and media.path.lower().endswith(".mp4")
            and row["duration"]
            and not re.search("trial|preview|trailer", media.path, re.I)
        ):
            row["url"] = url


def _parse(raw, page, site, title, external_id):
    doc = _Page(raw)
    if not _norm(title) or _norm(title) != _norm(" ".join(doc.heading)):
        raise ValueError("官方页面剧名与输入不一致，需核对版本")
    path = unquote(urlsplit(page).path).rstrip("/")
    pattern = r"/drama/(\d+)/[^/]+$" if site == "dramabox" else r"-(\d+)$"
    found = re.search(pattern, path)
    if not found:
        raise ValueError("请提供对应的官方整剧目录页")
    ref = found.group(1)
    if site != "shortmax" and external_id and ref != external_id:
        raise ValueError("目录页与输入的外部剧 ID 不同")
    count_pattern = {
        "dramabox": r"Episode List\s*\(\s*(\d+)\s*Episodes",
        "netshort": r"Full episodes\s+(\d+)\s+Episodes",
        "shortmax": r"Episode List\s+(\d+)\s+Episodes",
        "flickreels": r"(?:All|Episode List)\s+(\d+)\s+EP\b",
    }[site]
    count = re.search(count_pattern, " ".join(doc.words), re.I)
    if not count or not 0 < int(count[1]) <= 2000:
        raise ValueError("未读取到可核实的总集数")
    episodes = {
        ep: {"ep": ep, "duration": 0.0, "url": "", "page": ""} for ep in range(1, int(count[1]) + 1)
    }
    ep_pattern = {
        "dramabox": rf"/video/{ref}_[^/]+/\d+_Episode-(\d+)$",
        "netshort": rf"/episode/[^/]+-{ref}(?:-ep-(\d+))?$",
        "flickreels": rf"/playlist/[^/]+/{ref}/episode-(\d+)$",
        "shortmax": rf"/episode/[^/]+-{ref}-(\d+)$",
    }[site]
    for href in doc.links:
        link = urljoin(page, href)
        if _site(link) != site:
            continue
        found = re.search(ep_pattern, unquote(urlsplit(link).path).rstrip("/"), re.I)
        if found:
            ep = int(found[1] or 1)
            if ep in episodes:
                episodes[ep]["page"] = link.split("?")[0].split("#")[0]
    if site == "dramabox":
        _dramabox(doc, ref, title, episodes)
    elif site == "flickreels":
        _flick_durations(doc, title, episodes)
    if not any(row["page"] for row in episodes.values()):
        raise ValueError("目录没有与剧目 ID 对应的分集链接")
    return list(episodes.values())


def discover(
    title: str,
    platform: str,
    external_id: str,
    source_url: str = "",
    *,
    enrich=False,
    media_page="",
    free_limit=0,
    evidence="",
) -> dict:
    """Discover a verified edition. The caller still verifies media duration at indexing."""
    title, ref = title.strip(), str(external_id or "").strip()
    site = _norm(platform or "")
    if site in {"stardusttv", "yourchanneldrama"}:
        from . import extra_catalog

        return extra_catalog.discover(
            title,
            platform,
            ref,
            source_url,
            media_page=media_page,
            free_limit=free_limit,
            evidence=evidence,
        )
    page = (source_url or "").strip() or _candidate(site, title, ref)
    page = quote(page.split("?")[0].split("#")[0], safe="/%:@-._~")
    result = {
        "title": title,
        "page": page,
        "episodes": [],
        "expected": 0,
        "status": "unresolved",
        "reason": "",
    }
    if not page:
        result["reason"] = (
            "ShortMax 外部编码与网页 ID 不同，请补官方整剧页"
            if site == "shortmax"
            else "缺少可核实的官方剧页或授权分集清单"
        )
        return result
    try:
        actual = _site(page)
        if not actual or (site and site != actual):
            result["page"] = ""
            raise ValueError("原剧页域名与支持的平台不一致，请补授权分集清单")
        raw = _read(page)
        episodes = _parse(raw, page, actual, title, ref)
        if enrich and actual == "flickreels":
            from . import flickreels_public

            episodes = flickreels_public.enrich(page, title, ref, episodes, raw=raw)
        elif enrich and actual == "netshort":
            from . import netshort_public

            episodes = netshort_public.enrich(page, title, ref, episodes)
        elif enrich and actual == "shortmax":
            from . import shortmax_public

            episodes = shortmax_public.enrich(page, title, ref, episodes)
        for e in episodes:
            e.setdefault("provider", actual + " 官网")
            if actual == "dramabox" and not e["url"]:
                e["reason"] = "官网未开放完整直链，需授权分集"
        n = len(episodes)
        free = sum(bool(row["url"]) for row in episodes)
        result.update(
            episodes=episodes,
            expected=n,
            status="available" if n == free else "partial" if free else "catalog_only",
            reason=(
                f"官方目录 {n} 集，{free} 集有公开分集媒体，建库时需核验时长"
                if free
                else f"官方目录 {n} 集，未取得已核实的完整分集媒体"
            ),
        )
    except HTTPError as exc:
        result["reason"] = f"官方目录 HTTP {exc.code}，请检查来源"
    except (OSError, URLError) as exc:
        result["reason"] = f"官方目录暂不可读（{type(exc).__name__}）"
    except (KeyError, IndexError, TypeError, AttributeError, json.JSONDecodeError):
        result["reason"] = "官方页面结构变化，需核对分集清单"
    except ValueError as exc:
        result["reason"] = str(exc)[:100]
    return result
