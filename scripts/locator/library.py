"""Trusted episode libraries and reusable source manifests. No signed link is persisted."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from uuid import uuid4

from . import catalog, engine, intake, media

TTL = 24 * 3600
VERSION = 2
EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".m3u8"}


def _episode_number(stem):
    m = re.fullmatch(r"(?:e|ep|episode|第)?[ ._-]*0*(\d{1,4})(?:集)?", stem, re.I)
    return int(m[1]) if m else 0


def _identity(root, p, groups):
    """Use a validated sidecar or an explicit folder/name convention. Never read paths from JSON."""
    sidecar = p.with_suffix(p.suffix + ".evidence.json")
    if sidecar.exists():
        if (
            not sidecar.is_file()
            or not sidecar.resolve().is_relative_to(root)
            or sidecar.stat().st_size > 256000
        ):
            return [], 0, 0, 0
        doc = json.loads(sidecar.read_text(encoding="utf-8-sig"))
        if (
            not isinstance(doc, dict)
            or doc.get("status") != "validated"
            or int(doc.get("bytes", 0)) != p.stat().st_size
        ):
            return [], 0, 0, 0
        episode = int(doc.get("episode", 0))
        if _episode_number(p.stem) not in (0, episode):
            return [], 0, 0, 0
        provider = catalog._norm(str(doc.get("provider") or ""))
        wanted = catalog._norm(str(doc.get("title") or ""))
        if not wanted:
            return [], 0, 0, 0
        matches = [
            g
            for g in groups
            if catalog._norm(g["title"]) == wanted
            and (not provider or not g["platform"] or provider == catalog._norm(g["platform"]))
        ]
        return (
            matches,
            episode,
            int(doc.get("total_episodes") or 0),
            float(doc.get("duration_seconds") or 0),
        )
    # E01.mp4 inside Title/ or platform/external_id/. Flat "Title - E01.mp4" is also accepted.
    ep = _episode_number(p.stem)
    if ep:
        if p.parent == root:
            return [], 0, 0, 0
        by_id = [
            g
            for g in groups
            if p.parent.name == g["external_id"]
            and p.parent.parent != root
            and catalog._norm(p.parent.parent.name) == catalog._norm(g["platform"])
        ]
        if by_id:
            return by_id, ep, 0, 0
        title = p.parent.name
    else:
        hit = re.fullmatch(
            r"(.+?)\s*(?:-|_|\s)\s*((?:E(?:P(?:ISODE)?)?|第)[ ._-]*\d{1,4}集?)", p.stem, re.I
        )
        if not hit:
            return [], 0, 0, 0
        title = hit[1]
        ep = _episode_number(hit[2])
    name = catalog._norm(title)
    return [g for g in groups if name and catalog._norm(g["title"]) == name], ep, 0, 0


def include(root, groups, explicit):
    """Merge uniquely identified files only. User-specified episode rows have precedence."""
    if not root:
        return
    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError("指定原片目录不存在")
    matches = {}
    for path in root.rglob("*"):
        if path.suffix.lower() not in EXTS or path.stem.lower().endswith(".part"):
            continue
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root):
            continue
        try:
            choices, ep, number, seconds = _identity(root, path, groups)
        except (OSError, TypeError, ValueError, OverflowError):
            continue
        if (
            len(choices) != 1
            or not 0 < ep <= 2000
            or not 0 <= seconds < 86400
            or (number and not ep <= number <= 2000)
        ):
            continue
        g = choices[0]
        matches.setdefault((g["key"], ep), []).append((path, number, seconds))
    for (key, ep), items in matches.items():
        prev = explicit[key].get(ep, {})
        if prev.get("url"):
            continue
        if len(items) > 1:
            raise ValueError(f"本地库对剧目 {key} 第 {ep} 集有多个候选，请用分集清单指定版本")
        p, total, duration = items[0]
        explicit[key][ep] = dict(
            ep=ep,
            url=str(p),
            duration=prev.get("duration") or duration,
            page=prev.get("page", ""),
            provider="本地分集库",
            library_total=total,
        )


def manifest_path(cache, g):
    # The incoming group key can predate a manual version correction.
    src = g.get("source") or catalog._candidate(
        catalog._norm(g.get("platform", "")), g.get("title", ""), g.get("external_id", "")
    )
    identity = [
        str(g.get(k) or "")
        for k in (
            "title",
            "platform",
            "external_id",
            "version",
            "source",
            "media_page",
            "free_limit",
            "evidence",
        )
    ]
    identity[4] = src
    if any(g.get(k) for k in ("yc_id", "locale", "partner_page")):
        identity.extend(str(g.get(k) or "") for k in ("yc_id", "locale", "partner_page"))
    key = intake.digest(json.dumps([VERSION, engine.VERSION, *identity], ensure_ascii=False))
    return Path(cache) / "catalog" / (key + ".json")


def restore(cache, g, *, offline=False):
    path = manifest_path(cache, g)
    if not path.is_file():
        return None
    try:
        info = json.loads(path.read_text(encoding="utf8"))
        if not offline and not 0 <= time.time() - info["created"] < TTL:
            return None
        episodes = info["episodes"]
        if (
            not episodes
            or len(episodes) > 2000
            or len(episodes) != info["expected"]
            or info["title"] != g["title"]
        ):
            return None
        for number, e in enumerate(episodes, 1):
            if e["ep"] != number or not 0 <= e["duration"] < 86400 or e.get("url"):
                return None
            if e.get("cache_key"):
                key = e["cache_key"]
                if (
                    not re.fullmatch("[0-9a-f]{64}", key)
                    or not (Path(cache) / (key + ".npz")).is_file()
                ):
                    return None
                if media.cached_features(cache, key) is None:
                    return None
            e["url"] = ""
        info["reused"] = True
        return info
    except (OSError, TypeError, ValueError, KeyError, AttributeError):
        return None


def remember(cache, g, info, episodes):
    if (
        not episodes
        or info.get("reused")
        or info.get("manual")
        or len(episodes) != info.get("expected")
    ):
        return
    if any(e.get("url") and not d["indexed"] for e, d in zip(info["episodes"], episodes)):
        return  # transient media failures should not be frozen into the cache
    if any("HTTP " in e.get("reason", "") or "暂不可读" in e.get("reason", "") for e in episodes):
        return
    entries = []
    for row in episodes:
        item = {
            k: row[k]
            for k in (
                "ep",
                "page",
                "duration",
                "provider",
                "free",
                "reason",
                "cache_key",
                "bytes",
                "sha256",
                "expected_seconds",
                "fallback_used",
            )
            if k in row
        }
        entries.append(item)
    payload = dict(
        title=g["title"],
        expected=len(entries),
        episodes=entries,
        created=time.time(),
        page=info.get("page", ""),
        reason=info.get("reason", ""),
    )
    path = manifest_path(cache, g)
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = path.with_name(uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    tmp.replace(path)
