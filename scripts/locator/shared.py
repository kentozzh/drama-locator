"""One transaction per edition. Fingerprints live in immutable, content-addressed NPZ files."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from uuid import uuid4

import numpy as np

from . import bank, engine, intake, media

FIELDS = (*bank.FIELDS, "yc_id", "locale")


def identity(g):
    return {k: str(g.get(k) or "") for k in FIELDS}


def _key(g):
    return intake.digest(json.dumps([engine.VERSION, *(intake.norm(g.get(k)) for k in FIELDS)]))


@contextmanager
def _open(cache):
    cache.mkdir(exist_ok=True, parents=True)
    db = sqlite3.connect(cache / "episodes.sqlite3", timeout=30)
    try:
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS editions(
                id TEXT PRIMARY KEY, title TEXT NOT NULL, algorithm TEXT NOT NULL, doc TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS titles ON editions(title,algorithm)")
            yield db
    finally:
        db.close()


def lookup(cache, groups):
    """Select only requested shows. Do not rehydrate the whole library or trust job-local paths."""
    result = {}
    with _open(cache) as db:
        for g in groups:
            rows = db.execute(
                "SELECT doc FROM editions WHERE title=? AND algorithm=?",
                (intake.norm(g["title"]), engine.VERSION),
            )
            entries = (json.loads(doc) for (doc,) in rows)
            choices = [
                d
                for d in entries
                if bank._compatible(g, d)
                and all(
                    not g.get(k) or intake.norm(g[k]) == intake.norm(d.get(k))
                    for k in ("locale", "yc_id")
                )
            ]
            if len(choices) > 1:
                raise ValueError("共享库存在多个版本，请补全剧场、外部剧ID、语种或版本备注")
            if not choices:
                continue
            d = choices[0]
            for k in FIELDS[1:]:
                if not g.get(k) and d.get(k):
                    g[k] = d[k]
            items = {}
            for row in d["episodes"]:
                e = dict(ep=row["ep"], duration=row["duration"], url="", page="", reason="共享库缺集")
                key = row.get("cache_key", "")
                if re.fullmatch("[0-9a-f]{64}", key) and (cache / (key + ".npz")).is_file():
                    e.update(bank.provenance(row))
                    e.update(cache_key=key, shared=True, reason="")
                items[e["ep"]] = e
            result[g["key"]] = dict(expected=d["expected"], items=items)
    return result


def canonical(cache, features, sig):
    """Import pre-v5 URL-keyed cache entries once. New media already uses this key."""
    key = bank._digest(bank._fingerprint(features))
    if key == sig:
        return key
    target = cache / (key + ".npz")
    if target.exists():
        stored = media.cached_features(cache, key)
        if stored is not None and bank._digest(bank._fingerprint(stored)) == key:
            return key
    tmp = cache / (uuid4().hex + ".npz")
    try:
        np.savez_compressed(tmp, **features)
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    return key


def publish(cache, g, prior):
    """Merge successful episode deltas without erasing gaps or reverting another writer."""
    if not any(e.get("indexed") for e in g["episodes"]):
        return 0
    name = _key(g)
    with _open(cache) as db:
        db.execute("BEGIN IMMEDIATE")
        record = db.execute("SELECT doc FROM editions WHERE id=?", (name,)).fetchone()
        doc = json.loads(record[0]) if record else dict(**identity(g), expected=0, episodes=[])
        count = g.get("expected") or doc["expected"]
        if doc["expected"] and doc["expected"] != count:
            raise ValueError("共享库总集数冲突，请核对版本")
        rows = {r["ep"]: r for r in doc["episodes"]}
        changed = 0
        for ep in g["episodes"]:
            n = ep["ep"]
            saved = rows.get(n, {})
            if not ep["indexed"]:
                if not saved:
                    rows[n] = dict(ep=n, duration=ep["duration"])
                continue
            key = ep["cache_key"]
            old = saved.get("cache_key")
            before = (prior or {}).get("items", {}).get(n, {}).get("cache_key")
            if old == key:
                continue
            if old and old != before and (cache / (old + ".npz")).is_file():
                if key == before:
                    continue
                raise ValueError(f"共享库第 {n} 集已被另一任务更新，请重新运行")
            if not (cache / (key + ".npz")).is_file():
                raise ValueError("指纹缓存缺失，未修改该剧共享记录")
            rows[n] = dict(ep=n, duration=ep["duration"], cache_key=key, **bank.provenance(ep))
            changed += 1
        if len(rows) > 2000 or any(n < 1 or n > (count or 2000) for n in rows):
            raise ValueError("共享库集号超出范围")
        keys = [r["cache_key"] for r in rows.values() if r.get("cache_key")]
        if len(set(keys)) != len(keys):
            raise ValueError("同剧分集指纹重复，未修改该剧共享记录")
        doc.update(expected=count, episodes=[rows[n] for n in sorted(rows)])
        raw = json.dumps(doc, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if not record or record[0] != raw:
            db.execute(
                "INSERT OR REPLACE INTO editions VALUES(?,?,?,?)",
                (name, intake.norm(g["title"]), engine.VERSION, raw),
            )
        return changed
