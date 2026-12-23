"""Assemble verified episode candidates and screen missing episodes before bulk transfer."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict

import numpy as np


def attach(g, info, args, client, router):
    """Let the caller validate candidates before advancing to the next source."""
    numbers = args.acquire_episodes
    if args.recovery:
        from . import recovery

        outcome = recovery.supplement(g, info, args.recovery, args.recovery_root, numbers=numbers)
        yield outcome
    if client:
        yield client.supplement(g, info, numbers=numbers)
    if args.partners and g.get("partner_page"):
        from . import partners

        yield dict(source="partner", **partners.supplement(g, info, numbers=numbers))
    if router:
        chosen = args.norta_episodes
        if numbers is not None:
            chosen = numbers if chosen is None else chosen & numbers
        yield dict(source="norta", **router.supplement(g, info, numbers=chosen))


def collect(g, info, args, client, router, pool, index, saved, audit):
    """Reuse verified rows, try sources in order, and compare duplicates across all providers."""
    original = info.get("episodes", [])
    if len({e["ep"] for e in original}) != len(original):
        info.update(episodes=[], reason="目录集号重复，需确认版本")
        return []
    trusted = {e["ep"] for e in original if e.get("cache_key")}
    known = {}
    retried = set()

    def verify():
        pending = [
            e for e in info["episodes"] if e["ep"] not in known and (e.get("url") or e.get("cache_key"))
        ]
        entries = {e["ep"]: e for e in pending}
        results = evaluate(
            pending,
            index,
            pool,
            args.workers,
            sample=args.sample,
            numbers=args.acquire_episodes,
            existing=trusted,
            saved=saved,
        )
        for item in results:
            desc, f, _ = item
            n = desc["ep"]
            e = entries[n]
            reason = desc.get("reason", "")
            if (
                f is not None
                or blocked(reason)
                or any(x in reason for x in ("暂停", "本轮", "重复", "限流", "加密", "受限", "非公网"))
            ):
                known[n] = item
                continue
            # Leave only genuine, retryable gaps for the next provider.
            info["manual"] = True
            retried.add(n)
            for field in ("fallback_url", "cache_key", "recovered"):
                e.pop(field, None)
            e.update(url="", reason=reason)
        return [dict(ep=r[0]["ep"], reason=r[0]["reason"]) for r in results if r[1] is None]

    verify()
    for outcome in attach(g, info, args, client, router):
        outcome["validation_failures"] = verify()
        audit(outcome)
    results = []
    for e in info["episodes"]:
        n = e["ep"]
        row = known.get(n) or index(e)
        if n in retried and row[1] is not None:
            row[0]["fallback_used"] = True
        results.append(row)
    screen_duplicates(results, trusted)
    return results


def fingerprint(f):
    h = hashlib.sha256()
    for name in ("duration", "audio", "video"):
        h.update(np.ascontiguousarray(f[name]).tobytes())
    return h.digest()


def screen_duplicates(results, previous):
    """Never resolve ambiguous duplicate assignments by taking the lower episode number."""
    groups = defaultdict(set)
    for e, f, sig in results:
        if f is None:
            continue
        groups[("features", fingerprint(f))].add(e["ep"])
        if e.get("sha256"):
            groups[("media", e["sha256"])].add(e["ep"])
    conflicts = {}
    for ids in groups.values():
        if len(ids) < 2:
            continue
        # One pre-existing trusted assignment can be preserved when a new episode copies it.
        drop = ids - previous if len(ids & previous) == 1 else ids
        for n in drop:
            conflicts[n] = (
                "与同剧其他集内容重复，需核对集号（" + ",".join(map(str, sorted(ids)[:10])) + "）"
            )
    for i, (desc, f, sig) in enumerate(results):
        if desc["ep"] in conflicts:
            desc.update(reason=conflicts[desc["ep"]], indexed=False)
            results[i] = (desc, None, "")
    return len(conflicts)


def blocked(reason):
    return bool(re.search(r"HTTP (?:401|403|429)\b", reason))


def evaluate(episodes, index, pool, workers, *, sample=False, numbers=None, existing=None, saved=None):
    """Probe one episode or the first, middle and last of each source's missing range."""
    if existing is None:
        existing = {e["ep"] for e in episodes if e.get("cache_key")}
    batches = defaultdict(list)
    settled = {}
    for e in episodes:
        url = e.get("url") or ""
        if url:
            key = e.get("provider", "")
            if url.startswith(("https://", "http://")):
                from urllib.parse import urlsplit

                try:
                    key = key + "|" + (urlsplit(url).hostname or "")
                except ValueError:
                    pass
            batches[key].append(e)

    def record(items):
        if not items:
            return []
        results = list(pool.map(index, items))
        settled.update({r[0]["ep"]: r for r in results})
        return results

    def skip(items, reason):
        for e in items:
            if e["ep"] not in settled:
                old = (saved or {}).get(e["ep"])
                if old and old.get("cache_key"):
                    settled[e["ep"]] = index(dict(old, page=e.get("page", "")))
                    existing.add(e["ep"])
                else:
                    settled[e["ep"]] = index(dict(e, url="", fallback_url="", reason=reason))

    record([e for e in episodes if not e.get("url")])
    for items in batches.values():
        items.sort(key=lambda e: e["ep"])
        if numbers is not None:
            skip([e for e in items if e["ep"] not in numbers], "本轮未选择该集")
            items = [e for e in items if e["ep"] in numbers]
            if not items:
                continue
        if sample:
            record(items[:1])
            skip(items[1:], "样本模式，本轮未读取")
            continue
        web = items[0]["url"].startswith(("https://", "http://"))
        if web and len(items) > 3:
            probes = [items[0], items[len(items) // 2], items[-1]]
            res = record(probes)
            if any(not d["indexed"] for d, _, _ in res) or len(
                {fingerprint(f) for d, f, _ in res}
            ) != len(res):
                skip(items, "首、中、尾样本未全部通过，已暂停该组下载")
                continue
        rest = [e for e in items if e["ep"] not in settled]
        for i in range(0, len(rest), workers):
            res = record(rest[i : i + workers])
            if web and any(blocked(d.get("reason", "")) for d, _, _ in res):
                skip(rest, "来源受限或限流，已暂停该组下载")
                break
    results = [settled[e["ep"]] for e in episodes]
    screen_duplicates(results, existing)
    return results


def audit_rows(groups):
    rows = [
        [
            "剧目键",
            "剧名",
            "剧场",
            "外部剧ID",
            "版本备注",
            "集号",
            "来源",
            "目录时长秒",
            "实际时长秒",
            "状态",
            "字节数",
            "视频SHA256",
            "音画指纹SHA256",
            "备用来源",
            "说明",
        ]
    ]
    for g in groups:
        for e in g["episodes"]:
            rows.append(
                [
                    g["key"],
                    g["title"],
                    g.get("platform", ""),
                    g.get("external_id", ""),
                    g.get("version", ""),
                    e["ep"],
                    e.get("provider", ""),
                    e.get("expected_seconds") or "",
                    e["duration"] if e["indexed"] else "",
                    "已索引" if e["indexed"] else "缺口",
                    e.get("bytes", ""),
                    e.get("sha256", ""),
                    e.get("feature_hash", ""),
                    "是" if e.get("fallback_used") else "",
                    e.get("reason", ""),
                ]
            )
    return rows
