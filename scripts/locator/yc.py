"""Opt-in YC catalog lookup. Only episode candidates in memory receive media URLs."""

from __future__ import annotations

import ipaddress
import os
import re
import ssl
from collections import Counter, defaultdict
from contextlib import closing
from urllib.parse import urlsplit

from .catalog import _norm
from . import yc_credentials

def _table(name, fallback):
    value = os.environ.get(name, fallback)
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", value):
        raise ValueError(f"Invalid table identifier for {name}")
    return f"`{value}`"


def _columns():
    return f"""SELECT CAST(id AS CHAR) AS playlet_id, title, locale_code, episode_count, platform
              FROM {_table("YC_TITLE_TABLE", "titles")} WHERE """


def _episodes():
    return f"""SELECT CAST(p.id AS CHAR) AS playlet_id, p.title, p.locale_code, p.platform,
                      p.episode_count, e.serial_no, e.mp4_url, e.m3u8_url
               FROM {_table("YC_TITLE_TABLE", "titles")} AS p JOIN {_table("YC_EPISODE_TABLE", "episodes")} AS e ON e.playlet_id = p.id
               WHERE p.id = %s ORDER BY e.serial_no LIMIT 4001"""
_ID = re.compile(r"[0-9]{1,40}")
_PROVIDER = "YC 只读库"


def _platform(value):
    key = _norm(str(value or ""))
    return {"yourchanneldrama": "yourchannel", "shorttv": "shortmax"}.get(key, key)


def _locale(value):
    return str(value or "").strip().lower().replace("_", "-")


def _integer(value):
    return int(value) if re.fullmatch("[0-9]{1,5}", str(value)) else -1


def _lookup(cursor, title, yc_id):
    if yc_id:
        cursor.execute(_columns() + "id = %s LIMIT 2", (yc_id,))
        return list(cursor.fetchall())
    cursor.execute(_columns() + "title = %s LIMIT 31", (title,))
    rows = list(cursor.fetchall())
    if rows:
        return rows
    # A LIKE result is a lead. Only normalized exact titles pass _compatible.
    words = re.findall(r"[^\W_]+(?: [^\W_]+)*", title, flags=re.UNICODE)
    phrase = max(words, key=len, default="").strip()
    if len(phrase) >= 4:
        cursor.execute(_columns() + "title LIKE %s LIMIT 31", ("%" + phrase[:64] + "%",))
        rows = list(cursor.fetchall())
    return rows


def _label(value):
    text = str(value or "")
    return text if re.fullmatch(r"[\w -]{1,40}", text) else ""


def _summary(row):
    key = str(row.get("playlet_id") or "")
    return dict(
        playlet_id=key if _ID.fullmatch(key) else "",
        platform=_label(row.get("platform")),
        locale=_label(row.get("locale_code")),
        episodes=_integer(row.get("episode_count")),
    )


def _compatible(row, g, total):
    item = _summary(row)
    # Some records have no single usable platform label. Allow the verified native YC identity
    # only with both IDs, a selected locale and a matching episode count.
    native = bool(
        not item["platform"]
        and _platform(g.get("platform")) == "yourchannel"
        and item["playlet_id"] == str(g.get("yc_id")) == str(g.get("external_id"))
        and g.get("locale")
        and total
    )
    return bool(
        item["playlet_id"]
        and (not g.get("yc_id") or str(g["yc_id"]) == item["playlet_id"])
        and _norm(str(row.get("title") or "")) == _norm(g["title"])
        and 1 <= item["episodes"] <= 2000
        and (not total or total == item["episodes"])
        and (not g.get("platform") or _platform(g["platform"]) == _platform(item["platform"]) or native)
        and (not g.get("locale") or _locale(g["locale"]) == _locale(item["locale"]))
    )


def _url(value):
    """Allow HTTP(S) media only. The media layer checks DNS and each redirect before fetching."""
    if not isinstance(value, str) or len(value) > 16384 or re.search(r"[\s\\\x00-\x1f]", value):
        return None
    try:
        u = urlsplit(value)
        host = (u.hostname or "").lower().rstrip(".")
        if (
            not value.startswith(("https://", "http://"))
            or not host
            or u.username is not None
            or u.port not in (None, 80, 443)
            or u.fragment
            or host == "localhost"
            or host.endswith(".localhost")
        ):
            return None
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            pass
        # Different signatures on one object must not conceal duplicate episodes.
        return ((host, u.path), value)
    except ValueError:
        return None


def _map_rows(rows, show, total):
    counts = Counter()
    owners = defaultdict(set)
    choices = {}
    if len(rows) > 4000:
        return None
    for row in rows:
        ep = _integer(row.get("serial_no"))
        # Do not guess that 0 is the first full episode. A trailer shifts every following number.
        if not 1 <= ep <= total or any(
            str(row.get(k)) != str(show.get(k))
            for k in ("playlet_id", "title", "locale_code", "episode_count", "platform")
        ):
            return None
        counts[ep] += 1
        choices[ep] = []
        for column in ("mp4_url", "m3u8_url"):
            candidate = _url(row.get(column))
            if candidate is not None:
                key, url = candidate
                owners[key].add(ep)
                choices[ep].append((key, url))
    result = {}
    for ep in range(1, total + 1):
        if not counts[ep]:
            result[ep] = ([], "YC 缺少该集记录")
        elif counts[ep] != 1:
            result[ep] = ([], "YC 集号重复")
        elif not choices[ep]:
            result[ep] = ([], "YC 无有效媒体地址")
        else:
            valid = list(dict.fromkeys(url for key, url in choices[ep] if len(owners[key]) == 1))
            result[ep] = (valid, "" if valid else "YC 多集共用媒体地址")
    return result


class Client:
    """A connection factory permits standalone, network-free verification with fake rows."""

    def __init__(self, connect, *, plaintext=False):
        self._connect = connect
        self.plaintext = plaintext

    @classmethod
    def from_env(cls, *, plaintext=False):
        config = yc_credentials.resolve()
        try:
            import pymysql
        except ImportError:
            raise ValueError("YC 取源需要安装 PyMySQL") from None
        try:
            tls = (
                None
                if plaintext
                else ssl.create_default_context(cafile=os.getenv("YC_MYSQL_CA") or None)
            )
        except (OSError, ValueError):
            raise ValueError("无法加载 YC_MYSQL_CA 证书") from None

        def connect():
            return pymysql.connect(
                host=config["HOST"],
                user=config["USER"],
                password=config["PASSWORD"],
                port=int(config["PORT"]),
                database=config["DATABASE"],
                ssl=tls,
                ssl_disabled=plaintext,
                charset="utf8mb4",
                cursorclass=pymysql.cursors.DictCursor,
                connect_timeout=8,
                read_timeout=15,
                write_timeout=8,
                autocommit=True,
                local_infile=False,
            )

        return cls(connect, plaintext=plaintext)

    def _read(self, g, total, stats):
        with closing(self._connect()) as db:
            with closing(db.cursor()) as cursor:
                if not self.plaintext:
                    cursor.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
                    if not (cursor.fetchone() or {}).get("Value"):
                        raise ValueError("TLS required")
                cursor.execute("START TRANSACTION READ ONLY")
                try:
                    rows = _lookup(cursor, g["title"], str(g.get("yc_id") or ""))
                    stats["candidates"] = [_summary(row) for row in rows[:30]]
                    eligible = [row for row in rows if _compatible(row, g, total)]
                    if len(rows) > 30 or len(eligible) > 1:
                        return "ambiguous", None, None
                    if not eligible:
                        return ("mismatch" if rows else "not_found"), None, None
                    show = eligible[0]
                    key = str(show["playlet_id"])
                    cursor.execute(_episodes(), (key,))
                    return "ok", show, list(cursor.fetchall())
                finally:
                    db.rollback()

    def supplement(self, g, info, *, numbers=None):
        """Add non-overlapping URL candidates. Only the downstream media stage can mark them indexed."""
        stats = dict(
            source="yc",
            transport="plaintext" if self.plaintext else "tls",
            status="skipped",
            attempted=0,
            added=0,
            failed=0,
            errors=[],
            candidates=[],
        )

        def skip(reason, status="skipped"):
            stats.update(status=status, skip_reason=reason)
            return stats

        if not _norm(g.get("title") or "") or g["title"] == "缺少剧名":
            return skip("缺少可核验的剧名")
        if g.get("yc_id") and not _ID.fullmatch(str(g["yc_id"])):
            return skip("YC 剧 ID 需以完整数字字符串提供")
        if g.get("version") and not g.get("yc_id"):
            return skip("指定剪辑版本需人工核实 YC 剧 ID")
        episodes = info.get("episodes") or []
        existing = {e["ep"]: e for e in episodes}
        if len(existing) != len(episodes) or (
            not episodes and info.get("reason", "").startswith(("目录与所选", "第 "))
        ):
            return skip("现有目录存在冲突")
        totals = {
            x
            for x in [
                info.get("expected"),
                g.get("expected"),
                *(e.get("library_total") for e in episodes),
            ]
            if x
        }
        if len(totals) > 1:
            return skip("现有目录的总集数冲突")
        total = next(iter(totals), 0)
        if total and (type(total) is not int or not 1 <= total <= 2000):
            return skip("现有目录总集数无效")

        def needs(ep):
            e = existing.get(ep, {})
            return (numbers is None or ep in numbers) and not any(
                e.get(k) for k in ("cache_key", "url", "indexed")
            )

        if total and not any(needs(ep) for ep in range(1, total + 1)):
            return skip("目标集已覆盖")
        try:
            status, show, rows = self._read(g, total, stats)
        except Exception:
            # Driver exceptions may include usernames, query text, signed links or hostnames.
            return skip("YC 只读连接或查询失败，请检查网络、TLS 与只读权限", "unavailable")
        if status != "ok":
            return skip(
                {
                    "not_found": "YC 未找到同名剧目",
                    "ambiguous": "YC 版本不唯一，请指定 YC 剧 ID",
                    "mismatch": "YC 剧名、平台、语种或集数不符",
                }[status],
                status,
            )
        total = _integer(show["episode_count"])
        stats["playlet_id"] = str(show["playlet_id"])
        mapped = _map_rows(rows, show, total)
        if mapped is None or any(not 1 <= n <= total for n in existing):
            return skip("YC 出现零号、越界集号或版本冲突，请人工核对原始编号", "invalid_catalog")
        for ep, (urls, reason) in mapped.items():
            row = existing.setdefault(ep, dict(ep=ep, duration=0.0, page="", url=""))
            if not needs(ep):
                continue
            stats["attempted"] += 1
            if not urls:
                stats["errors"].append(dict(ep=ep, reason=reason))
                stats["failed"] += 1
                row["reason"] = reason
                continue
            row.update(
                url=urls[0],
                fallback_url=urls[1] if len(urls) > 1 else "",
                provider=_PROVIDER,
                reason="",
            )
            stats["added"] += 1
        info.update(episodes=[existing[n] for n in sorted(existing)], expected=total, manual=True)
        if stats["added"]:
            info["reason"] = f"YC 提供 {stats['added']} 个分集候选，待核验媒体"
        stats["status"] = "candidates" if stats["added"] else "empty"
        return stats
