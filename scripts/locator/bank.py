"""Portable, versioned episode index. No videos, URLs, local filenames or query data."""

from __future__ import annotations

import hashlib
import json
import math
import re
import zipfile
import zlib
from pathlib import Path
from uuid import uuid4

import numpy as np

from . import engine, intake, media

FIELDS = ("title", "platform", "external_id", "version")
FORMAT = "drama-locator-index-1"
MAX_CATALOG = 16 * 1024 * 1024
MAX_TOTAL = 8 * 1024**3


def provenance(e):
    data = {}
    if re.fullmatch(r"[\w .\-、（）·()]{1,80}", str(e.get("provider") or "")):
        data["provider"] = str(e["provider"])
    if (
        re.fullmatch("[0-9a-f]{64}", str(e.get("sha256") or ""))
        and type(e.get("bytes")) is int
        and e["bytes"] > 0
    ):
        data.update(sha256=e["sha256"], bytes=e["bytes"])
    if type(e.get("expected_seconds")) in (int, float) and 0 <= e["expected_seconds"] < 86400:
        data["expected_seconds"] = e["expected_seconds"]
    if e.get("fallback_used") is True:
        data["fallback_used"] = True
    return data


def _fingerprint(f):
    return b"".join(
        np.asarray(f[key], dtype=dtype).tobytes()
        for key, dtype in (("duration", "<f8"), ("audio", "<f4"), ("video", "<f4"))
    )


def _digest(data):
    return hashlib.sha256(engine.VERSION.encode("ascii") + data).hexdigest()


def _unpack(data, duration):
    frames = math.ceil(duration * engine.FPS)
    if len(data) != 8 + frames * (32 + 100) * 4:
        raise ValueError("指纹数组长度与时长不符")
    values = np.frombuffer(data, "<f4", offset=8).reshape(-1)
    seconds = np.frombuffer(data, "<f8", count=1)
    if seconds[0] != duration or not np.isfinite(values).all() or np.abs(values).max() > 1.001:
        raise ValueError("指纹数据异常")
    return dict(
        duration=seconds,
        audio=values[: frames * 32].reshape(frames, 32),
        video=values[frames * 32 :].reshape(frames, 100),
    )


def write(path, groups, cache, keys):
    """Persist only validated reference features. keys maps (show key, episode) to a cache key."""
    pending = path.with_name(uuid4().hex + ".part")
    shows = []
    written = set()
    size = 0
    try:
        with zipfile.ZipFile(
            pending, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=2
        ) as archive:
            for g in groups:
                entry = {key: str(g.get(key) or "") for key in FIELDS}
                for field in ("yc_id", "locale"):
                    if g.get(field):
                        entry[field] = intake._optional_value(field, g[field], "指纹库")
                eps = []
                for e in g["episodes"]:
                    row = {"ep": e["ep"], "duration": float(e.get("duration") or 0)}
                    if e.get("indexed"):
                        f = media.cached_features(cache, keys[g["key"], e["ep"]])
                        if f is None:
                            raise ValueError("保存分集索引时缓存缺失，请重新建库")
                        raw = _fingerprint(f)
                        key = _digest(raw)
                        if key not in written:
                            size += len(raw)
                            if size > MAX_TOTAL or len(written) >= 100000:
                                raise ValueError("指纹库过大，请分批建库")
                            archive.writestr(key + ".av", raw)
                            written.add(key)
                        row["key"] = key
                        row.update(provenance(e))
                        row["duration"] = float(f["duration"][0])
                    eps.append(row)
                if eps:
                    entry.update(expected=g.get("expected") or 0, episodes=eps)
                    shows.append(entry)
            catalog = dict(format=FORMAT, algorithm=engine.VERSION, shows=shows)
            raw = json.dumps(
                catalog, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            ).encode()
            if len(raw) > MAX_CATALOG or size + len(raw) > MAX_TOTAL:
                raise ValueError("指纹库目录过大，请分批建库")
            archive.writestr("catalog.json", raw)
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def _read(archive, name, limit):
    info = archive.getinfo(name)
    if info.file_size > limit or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise ValueError("指纹库成员大小或压缩方式异常")
    with archive.open(info) as file:
        data = file.read(limit + 1)
        if len(data) != info.file_size:
            raise ValueError("指纹库不完整")
        return data


def _compatible(g, show):
    if not show["title"] or intake.norm(show["title"]) != intake.norm(g["title"]):
        return False
    for field in FIELDS[1:]:
        if g.get(field) and intake.norm(g[field]) != intake.norm(show[field]):
            return False
    for key in ("yc_id", "locale"):
        if show.get(key) and g.get(key) and intake.norm(g[key]) != intake.norm(show[key]):
            return False
    return True


def _import(archive, show, cache):
    expected = show["expected"]
    if type(expected) is not int or not 0 <= expected <= 2000 or not 1 <= len(show["episodes"]) <= 2000:
        raise ValueError("指纹库总集数异常")
    items = {}
    for item in show["episodes"]:
        ep = item["ep"]
        duration = float(item["duration"])
        if (
            type(ep) is not int
            or not 1 <= ep <= (expected or 2000)
            or ep in items
            or not 0 <= duration < 86400
        ):
            raise ValueError("指纹库集号重复、越界或时长无效")
        row = dict(
            ep=ep, duration=duration, url="", page="", provider="分集指纹库", reason="指纹库该集未收录"
        )
        if "key" in item:
            key = item["key"]
            if (
                not isinstance(key, str)
                or len(key) != 64
                or not engine.WINDOW / engine.FPS <= duration <= 21600
            ):
                raise ValueError("分集指纹元数据异常")
            raw = _read(archive, key + ".av", 8 + math.ceil(duration * engine.FPS) * 528)
            if _digest(raw) != key:
                raise ValueError("指纹校验失败")
            features = _unpack(raw, duration)
            previous = media.cached_features(cache, key)
            if previous is None or _digest(_fingerprint(previous)) != key:
                pending = cache / (uuid4().hex + ".npz")
                try:
                    np.savez_compressed(pending, **features)
                    pending.replace(cache / (key + ".npz"))
                finally:
                    pending.unlink(missing_ok=True)
            row.update(cache_key=key, reason="")
            row.update(provenance(item))
        items[ep] = row
    return dict(expected=expected, items=items)


def read(path, groups, cache):
    if not path:
        return {}
    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    found = {}
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if (
                len(names) > 100001
                or len(set(names)) != len(names)
                or sum(i.file_size for i in archive.infolist()) > MAX_TOTAL
            ):
                raise ValueError("指纹库过大或包含重名成员")
            doc = json.loads(_read(archive, "catalog.json", MAX_CATALOG))
            if doc["format"] != FORMAT or doc["algorithm"] != engine.VERSION:
                raise ValueError("指纹库版本不兼容，请重新建库")
            for g in groups:
                choices = [show for show in doc["shows"] if _compatible(g, show)]
                if len(choices) > 1:
                    raise ValueError("指纹库有多个匹配版本，请补充剧场、外部剧ID或版本备注")
                if choices:
                    show = choices[0]
                    if any(not isinstance(show[k], str) for k in FIELDS):
                        raise ValueError("指纹库剧目信息无效")
                    found[g["key"]] = _import(archive, show, cache)
                    for k in FIELDS[1:]:
                        if not g.get(k):
                            g[k] = show[k]
                    for name in ("yc_id", "locale"):
                        if show.get(name) and not g.get(name):
                            g[name] = intake._optional_value(name, show[name], "指纹库")
    except (
        KeyError,
        EOFError,
        TypeError,
        AttributeError,
        RuntimeError,
        zipfile.BadZipFile,
        zlib.error,
        OverflowError,
    ) as exc:
        raise ValueError("无效或损坏的分集指纹库") from exc
    return found


def merge(info, snapshot, explicit, refresh=False, *, offline=False, cache=None):
    """Do not mix cuts. Explicit media wins, then already indexed entries, then the portable copy."""
    if snapshot is None:
        return
    if not info["episodes"] and info.get("reason", "").startswith(("目录与所选", "第 ")):
        return  # Never override an explicit conflict reported by discovery.
    count = info.get("expected") or snapshot["expected"]
    if count and snapshot["expected"] and count != snapshot["expected"]:
        raise ValueError("指纹库总集数与当前版本冲突")
    rows = {e["ep"]: e for e in info["episodes"]}
    if len(rows) != len(info["episodes"]):
        raise ValueError("目录存在重复集号")
    if count and any(n > count for n in rows):
        raise ValueError("清单集号与指纹库总集数不符")
    if count and any(e.get("library_total") not in (None, 0, count) for e in rows.values()):
        raise ValueError("本地分集凭证的总集数与指纹库不符")
    added = 0
    for n, item in snapshot["items"].items():
        if count and n > count:
            raise ValueError("指纹库集号超出目录范围")
        e = rows.get(n)
        if e:
            seconds = float(e.get("duration") or 0)
            if (
                seconds
                and item["duration"]
                and abs(seconds - item["duration"]) > max(2, seconds * 0.03)
            ):
                raise ValueError(f"指纹库与当前版本第 {n} 集时长冲突")
            override = explicit.get(n, {}).get("url")
            if override and offline and item.get("cache_key"):
                if media.remote(override):
                    override = (
                        cache is not None
                        and media.cached_features(cache, media.signature(override)) is not None
                    )
                else:
                    override = Path(override).is_file()
            if (
                override
                or (e.get("cache_key") and (e.get("shared") or not item.get("shared")))
                or (refresh and e.get("url"))
                or not item.get("cache_key")
            ):
                if not seconds:
                    e["duration"] = item["duration"]
                continue
        rows[n] = {**item, "page": (e or {}).get("page", "")}
        added += bool(item.get("cache_key"))
    if added or len(rows) != len(info["episodes"]):
        info["manual"] = True
        if added:
            info["reason"] = "已复用分集指纹库"
    info["episodes"] = [rows[n] for n in sorted(rows)]
    info["expected"] = count
    info["bank_reused"] = info.get("bank_reused", 0) + added
