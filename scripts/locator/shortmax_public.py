"""Check ShortMax public series identities. JSON-LD may repeat a template runtime."""

from __future__ import annotations

import json
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit

from locator import catalog

_LD = re.compile(
    r'<script\b[^>]*\btype=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.I | re.S
)
_ISO = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?")


def _duration(raw, title, episode):
    for block in _LD.findall(raw):
        value = json.loads(block)
        if not isinstance(value, dict) or value.get("@type") != "VideoObject":
            continue
        if catalog._norm(str(value.get("name") or "")) != catalog._norm(f"Episode {episode} - {title}"):
            continue
        iso = _ISO.fullmatch(str(value.get("duration")))
        if iso:
            hours, minutes, seconds = (float(x or 0) for x in iso.groups())
            duration = hours * 3600 + minutes * 60 + seconds
            if 0 < duration < 86400:
                return duration
    return 0.0


def _identity(raw, title, web_id, external_id, count):
    """Use the public Nuxt data table only for name, public IDs and episode numbers."""
    data = catalog._Page(raw).blocks.get("__NUXT_DATA__", [])
    if not isinstance(data, list):
        raise ValueError("未读到 ShortMax 目录元数据")

    def val(index):
        if type(index) is int and 0 <= index < len(data):
            return data[index]
        return None

    for node in data:
        if not isinstance(node, dict) or "shortPlayCode" not in node:
            continue
        if str(val(node.get("shortPlayId"))) != web_id:
            continue
        if catalog._norm(str(val(node.get("shortPlayName")) or "")) != catalog._norm(title):
            raise ValueError("ShortMax 原剧名与官方分集页不一致")
        code = str(val(node.get("shortPlayCode")))
        if not code.isdecimal() or (external_id and code != str(external_id)):
            raise ValueError("ShortMax 外部剧 ID 与官方作品编码不一致")
        listing = val(node.get("episodeList"))
        if isinstance(listing, list) and len(listing) == count:
            items = [val(i) for i in listing]
            numbers = [val(i.get("episodeNum")) for i in items if isinstance(i, dict)]
            if numbers == list(range(1, count + 1)):
                lock_begin = val(node.get("lockBegin"))
                return code, lock_begin if type(
                    lock_begin
                ) is int and 0 < lock_begin <= count + 1 else None
        raise ValueError("ShortMax 分集数量或集号不一致")
    raise ValueError("未验证 ShortMax 网页 ID")


def enrich(page, title, external_id, episodes, *, budget=40, sample_only=True):
    """Never use the 114 s default on a single page or on an identical-runtime series."""
    result = [dict(e) for e in episodes]
    if not result or catalog._site(page) != "shortmax":
        return result
    m = re.fullmatch(r"/drama/[^/]+-(\d+)/?", urlsplit(page).path)
    if not m:
        raise ValueError("ShortMax 需要官方整剧目录")
    web_id = m[1]
    for row in result:
        link = row.get("page", "")
        if not link:
            continue
        u = urlsplit(link)
        if not (
            catalog._site(link) == "shortmax"
            and not u.query
            and not u.fragment
            and re.fullmatch(rf"/episode/[^/]+-{web_id}-{int(row['ep'])}/?", u.path)
        ):
            raise ValueError("ShortMax 分集页与剧目或集号不符")
    checked = []
    checks = [0, len(result) // 2, len(result) - 1] if sample_only and len(result) > 3 else []
    order = checks + [i for i in range(len(result)) if i not in checks]
    baseline = None
    for idx in order:
        row = result[idx]
        if budget <= 0:
            break
        link = row.get("page", "")
        if not link or row.get("url"):
            continue
        if (
            row.get("verified_code")
            and row.get("reported_duration")
            and row.get("verified_web_id") == web_id
        ):
            if external_id and str(external_id) != row["verified_code"]:
                raise ValueError("ShortMax 缓存作品编码不一致")
            checked.append(row)
            continue
        try:
            budget -= 1
            raw = catalog._read(link)
        except HTTPError as exc:
            row["reason"] = f"ShortMax 分集页 HTTP {exc.code}"
            if exc.code in (401, 403, 429) or exc.code >= 500:
                break
            continue
        except OSError:
            row["reason"] = "ShortMax 分集页暂不可读"
            break
        code, lock_begin = _identity(raw, title, web_id, external_id, len(result))
        if baseline is not None and baseline != (code, lock_begin):
            raise ValueError("ShortMax 多个分集页的目录信息不一致")
        baseline = (code, lock_begin)
        row.update(reported_duration=_duration(raw, title, row["ep"]))
        checked.append(row)
        if checks and len(checked) >= 3 and len({x.get("reported_duration") for x in checked}) == 1:
            break
    if baseline:
        for row in result:
            row.update(verified_code=baseline[0], verified_web_id=web_id, lock_begin=baseline[1])
    varied = len({row.get("reported_duration") for row in checked if row.get("reported_duration")}) > 1
    for row in result:
        if row.get("duration") or row.get("url") or row.get("reason") or not row.get("verified_code"):
            continue
        if row.get("reported_duration") and varied:
            row["duration"] = row["reported_duration"]
            row["reason"] = "已核实官方目录，需补授权原片"
        else:
            row["reason"] = "已核实作品编码，网页时长缺失或重复，需补授权原片核验"
    return result
