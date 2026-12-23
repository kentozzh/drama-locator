"""Spreadsheets, canonical video identifiers and version-specific reference manifests."""

from __future__ import annotations

import csv
import hashlib
import io
import re
import unicodedata
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


def norm(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or ""))).casefold()


def string(v):
    if v is None:
        return ""
    return str(v).strip()


FIELDS = {
    "title": ["剧名", "短剧名称", "短剧名", "title", "drama", "剧集名称"],
    "media": ["素材视频地址", "素材直链", "视频直链", "media_url", "mp4", "素材链接"],
    "post": [
        "原帖链接",
        "Facebook 视频链接",
        "Facebook链接",
        "视频链接",
        "原帖地址",
        "facebook_url",
        "fb_url",
        "链接",
        "url",
        "Facebook视频地址",
    ],
    "platform": ["剧场", "平台", "platform"],
    "external_id": ["外部剧ID", "剧目ID", "剧ID", "external_id"],
    "version": ["版本备注", "版本", "version"],
    "source": ["原剧链接", "剧目页", "source_url"],
    "video_id": ["Facebook视频ID", "Facebook帖子ID", "video_id", "素材ID"],
    "views": ["累计播放", "播放量", "views"],
    "size": ["文件字节", "bytes"],
    "ep": ["集数", "集号", "episode", "ep"],
    "duration": ["时长秒", "时长(秒)", "duration", "duration_s"],
    "ref": ["原片地址", "原片直链", "原片路径", "reference", "reference_url", "path"],
    "page": ["分集页面", "episode_page"],
    "media_page": ["媒体目录", "media_page"],
    "free_limit": ["公开集数", "free_limit"],
    "evidence": ["公开依据", "evidence"],
    "yc_id": ["YC剧ID", "yc_id", "playlet_id"],
    "locale": ["语种", "locale_code", "locale"],
    "partner_page": ["备用剧页", "partner_page"],
}
ALIASES = {norm(v): k for k, values in FIELDS.items() for v in values}
OPTIONAL = ("yc_id", "locale", "partner_page")
REFERENCE_FIELDS = {
    "ref",
    "source",
    "ep",
    "platform",
    "external_id",
    "version",
    "media_page",
    *OPTIONAL,
}


def _optional_value(field, value, pos):
    text = string(value)
    if field == "yc_id":
        if isinstance(value, (int, float)):
            if not 0 <= value < 10**15 or int(value) != value:
                raise ValueError(
                    f"{pos} 的 YC剧ID 可能已被 Excel 舍入。请从原始数据以文本格式重新填写。"
                )
            text = str(int(value))
        if not re.fullmatch(r"[0-9]{1,40}", text):
            raise ValueError(f"{pos} 的 YC剧ID 应为数字字符串，长 ID 请使用文本单元格。")
    elif field == "locale":
        if not re.fullmatch(r"[a-zA-Z]{2,8}(?:[-_][a-zA-Z0-9]{1,8}){0,5}", text):
            raise ValueError(f"{pos} 的语种应为 en、en-US 或 zh-Hant 等语言代码。")
        text = text.replace("_", "-")
    elif field == "partner_page":
        from .partners import _site

        try:
            if not text.isascii() or not text.isprintable() or "#" in text:
                raise ValueError()
            _site(text)
        except ValueError:
            raise ValueError(
                f"{pos} 的备用剧页需要受支持的公开 HTTPS 作品页，不可含凭证或临时参数。"
            ) from None
    return text


def _merge_optional(target, source, pos):
    """Metadata applies to the whole cut, including repeated rows for the same post."""
    for field in OPTIONAL:
        val = source.get(field)
        if not val:
            continue
        previous = target.get(field)
        if previous:
            if field == "locale" and previous.casefold() == val.casefold():
                continue
            if previous != val:
                raise ValueError(f"{pos} 的{FIELDS[field][0]}与同组记录冲突，请用版本备注区分。")
        else:
            target[field] = val


def rows(path: Path, refs=False):
    def convert(raw, name):
        hdr = {}
        for no, cells in enumerate(raw, 1):
            if not hdr:
                if no > 20:
                    break
                found = {i: ALIASES[norm(v)] for i, v in enumerate(cells) if norm(v) in ALIASES}
                if "title" in found.values() and set(found.values()).intersection(
                    REFERENCE_FIELDS if refs else {"post", "media"}
                ):
                    hdr = found
                continue
            r = {}
            pos = f"{name}!{no}" if name else str(no)
            for i, field in hdr.items():
                if i >= len(cells) or not string(cells[i]):
                    continue
                if field in OPTIONAL:
                    _merge_optional(r, {field: _optional_value(field, cells[i], pos)}, pos)
                elif field not in r:
                    r[field] = string(cells[i])
            if r:
                yield pos, r

    if path.suffix.lower() in {".csv", ".tsv"}:
        raw = path.read_bytes()
        for codec in ("utf-8-sig", "gb18030"):
            try:
                text = raw.decode(codec)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise ValueError("无法解码输入，请提供 UTF-8、GB18030 或 XLSX。")
        try:
            delim = csv.Sniffer().sniff(text[:10000], delimiters=",\t;").delimiter
        except csv.Error:
            delim = "\t" if path.suffix.lower() == ".tsv" else ","
        yield from convert(csv.reader(io.StringIO(text, newline=""), delimiter=delim), "")
    elif path.suffix.lower() == ".xlsx":
        from openpyxl import load_workbook

        wb = load_workbook(path, data_only=True, keep_links=False)
        try:
            for ws in wb.worksheets:
                raw = (
                    [c.hyperlink.target if c.hyperlink and c.hyperlink.target else c.value for c in rr]
                    for rr in ws.iter_rows()
                )
                yield from convert(raw, ws.title)
        finally:
            wb.close()
    else:
        raise ValueError("支持 CSV、TSV、XLSX。")


def fb_id(url):
    try:
        u = urlsplit(url)
        h = (u.hostname or "").lower()
        if h == "facebook.com" or h.endswith(".facebook.com"):
            m = re.search(r"/(?:reels?|videos|posts)/(?:[^/]+/)?(\d+)(?:/|$)", u.path)
            if m:
                return m[1]
            params = parse_qs(u.query)
            for name in ("v", "story_fbid"):
                v = params.get(name, [""])[0]
                if v.isdecimal():
                    return v
            m = re.fullmatch(r"/\d+_(\d+)/?", u.path)
            if m:
                return m[1]
    except ValueError:
        pass
    return ""


def digest(v):
    return hashlib.sha256(v.encode("utf-8")).hexdigest()


def count(v):
    try:
        return max(0, int(str(v).replace(",", "")))
    except ValueError:
        return 0


def ingest(path):
    groups = {}
    total = 0
    for pos, r in rows(path):
        total += 1
        title, platform, ext, version = [
            r.get(x, "") for x in ("title", "platform", "external_id", "version")
        ]
        key = digest("|".join(map(norm, (title, platform, ext, version))))[:12]
        g = groups.setdefault(
            key,
            dict(
                key=key,
                title=title or "缺少剧名",
                platform=platform,
                external_id=ext,
                version=version,
                source="",
                episodes=[],
                videos=[],
                matches=[],
                _seen={},
            ),
        )
        _merge_optional(g, r, pos)
        if r.get("source"):
            if g["source"] and g["source"] != r["source"]:
                raise ValueError(f"同一剧目含不同原剧链接，请用版本备注区分（{pos}）。")
            g["source"] = r["source"]
        post, media = r.get("post", ""), r.get("media", "")
        if not media and post and not re.search(r"(?:facebook\.com|fb\.watch)(?:/|$)", post, re.I):
            media, post = post, ""
        ident = fb_id(post) or r.get("video_id") or digest(post or media or pos)[:20]
        if ident in g["_seen"]:
            v = g["_seen"][ident]
            v["rows"] += "," + pos
            v["views"] = max(v["views"], count(r.get("views")))
            v["media"] = v["media"] or media
            v["url"] = v["url"] or post
            continue
        err = "缺少剧名" if not title else ("缺少视频地址" if not (media or post) else "")
        v = dict(
            id=ident,
            rows=pos,
            url=post,
            media=media,
            views=count(r.get("views")),
            size=count(r.get("size")),
            status="invalid" if err else "pending",
            reason=err,
        )
        g["videos"].append(v)
        g["_seen"][ident] = v
    if not total:
        raise ValueError("未找到可用数据。前 20 行须含剧名以及素材视频地址或 Facebook 视频链接。")
    for g in groups.values():
        del g["_seen"]
    return list(groups.values()), total


def references(groups, path):
    """A manifest can supply a verified show page or override the entire episode list."""
    groups_by_key = {g["key"]: {} for g in groups}
    if not path:
        return groups_by_key
    initial = {
        g["key"]: {k: g[k] for k in ("title", "platform", "external_id", "version")} for g in groups
    }
    nominated = {}
    for pos, r in rows(path, refs=True):
        if not r.get("title"):
            raise ValueError(f"原片表 {pos} 缺剧名")
        options = [
            g
            for g in groups
            if all(
                not r.get(k) or not initial[g["key"]][k] or norm(r[k]) == norm(initial[g["key"]][k])
                for k in ["title", "platform", "external_id", "version"]
            )
        ]
        if not options:
            continue  # a shared manifest can cover multiple batches
        if len(options) != 1:
            raise ValueError(f"原片表 {pos} 版本不明确，请补剧场、外部剧ID或版本备注。")
        g = options[0]
        _merge_optional(g, r, pos)
        for k in ("platform", "external_id", "version"):
            if g[k] and r.get(k) and norm(g[k]) != norm(r[k]):
                raise ValueError(f"原片表 {pos} 同一剧名存在多个版本，请在素材表指定平台、ID 或版本。")
            if not g[k] and r.get(k):
                g[k] = r[k]
        if r.get("source"):
            if nominated.setdefault(g["key"], r["source"]) != r["source"]:
                raise ValueError(f"原片表 {pos} 有不同官方剧页，请指定版本。")
            g["source"] = r["source"]
        for k in ("media_page", "free_limit", "evidence"):
            if r.get(k):
                val = count(r[k]) if k == "free_limit" else r[k]
                if k != "free_limit":
                    val = val.split("?", 1)[0].split("#", 1)[0]
                    address = urlsplit(val)
                    if address.username is not None or address.scheme != "https":
                        raise ValueError(f"来源表 {pos} 应填写公开 HTTPS 目录页")
                if g.setdefault(k, val) != val:
                    raise ValueError(f"来源表 {pos} 的公开范围或核验页面有冲突。")
        if not r.get("ep") and not r.get("ref"):
            continue
        ep = count(r.get("ep"))
        if ep <= 0 or ep in groups_by_key[g["key"]]:
            raise ValueError(f"原片表 {pos} 的集数不是正整数或重复。")
        location = r.get("ref", "")
        if location and not location.startswith(("http://", "https://")):
            if location.replace("\\", "/").startswith("//"):
                raise ValueError(f"原片表 {pos} 请使用本地文件或 HTTPS 地址")
            location = str((path.parent / location).resolve())
        seconds = float(r.get("duration", 0))
        if not 0 <= seconds < 86400:
            raise ValueError(f"原片表 {pos} 时长无效")
        groups_by_key[g["key"]][ep] = dict(
            ep=ep, url=location, duration=seconds, page=r.get("page", "")
        )
    return groups_by_key


def summarize(groups, total):
    return dict(
        rows=total,
        dramas=len(groups),
        unique_pairs=sum(len(g["videos"]) for g in groups),
        direct=sum(bool(v["media"]) for g in groups for v in g["videos"]),
        invalid=sum(v["status"] == "invalid" for g in groups for v in g["videos"]),
        shows=[
            {
                **{k: g[k] for k in ("key", "title", "platform", "external_id", "version")},
                "videos": len(g["videos"]),
                "views": sum(v["views"] for v in g["videos"]),
                "bytes": sum(v["size"] for v in g["videos"]),
            }
            for g in groups
        ],
    )
