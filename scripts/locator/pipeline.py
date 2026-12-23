"""Resumable batch. Cache media features separately from matches and final reports."""

from __future__ import annotations

import csv
import json
import shutil
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from . import acquisition, bank, engine, intake, library, media, report, shared


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(path.name + "." + uuid4().hex + ".part")
    pending.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf8")
    pending.replace(path)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def table(rows, path):
    def literal(v):
        return "'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows([literal(v) for v in r] for r in rows)


def page_url(value):
    if not value:
        return ""
    try:
        u = urlsplit(value)
        if u.scheme in ("http", "https") and u.hostname:
            return urlunsplit((u.scheme, u.hostname, u.path, "", ""))
    except ValueError:
        pass
    return ""


def source_table(groups, out):
    result = [
        [
            "剧名",
            "剧场",
            "外部剧ID",
            "版本备注",
            "原剧链接",
            "集数",
            "时长秒",
            "原片地址",
            "分集页面",
            "状态",
            "目录来源",
            "媒体目录",
            "公开集数",
            "公开依据",
            "封面线索数",
            "线索对应素材原表行号",
            "YC剧ID",
            "语种",
            "备用剧页",
        ]
    ]
    for g in groups:
        clues = {}
        for video in g.get("videos", []):
            if video.get("poster"):
                clues.setdefault(video["poster"]["ep"], []).append(str(video["rows"]))
        for ep in g["episodes"] or [{}]:
            rows = clues.get(ep.get("ep"), [])
            result.append(
                [
                    g["title"],
                    g["platform"],
                    g["external_id"],
                    g["version"],
                    g.get("page") or page_url(g.get("source", "")),
                    ep.get("ep", ""),
                    ep.get("duration") or "",
                    "",
                    ep.get("page", ""),
                    "已索引"
                    if ep.get("indexed")
                    else ep.get("reason") or g.get("reason") or "待补原片",
                    ep.get("provider", ""),
                    g.get("media_page", ""),
                    g.get("free_limit", ""),
                    g.get("evidence", ""),
                    len(rows) or "",
                    "、".join(rows),
                    g.get("yc_id", ""),
                    g.get("locale", ""),
                    g.get("partner_page", ""),
                ]
            )
    # Surface the most useful unindexed episodes first, without dropping the other catalog entries.
    result[1:] = sorted(result[1:], key=lambda row: -(row[14] or 0) if row[9] != "已索引" else 0)
    table(result, out / "source-check.csv")
    report.source_book(result, out / "source-check.xlsx")


def discover(g, explicit, disabled, *, cache=None, refresh=False, deep=False, offline=False):
    manual = explicit.get(g["key"], {})
    # Do not export signed media addresses or index a web preview as a full episode.
    if disabled or g["title"] == "缺少剧名" or (manual and not g["source"] and not g["external_id"]):
        return dict(
            page=page_url(g["source"]),
            episodes=list(manual.values()),
            reason="使用指定的分集清单" if manual else "未提供可用的原片地址",
        )
    from . import catalog

    try:
        info = library.restore(cache, g, offline=offline) if cache is not None and not refresh else None
        if info is None and offline:
            return dict(
                page=page_url(g.get("source")),
                episodes=list(manual.values()),
                reason="离线模式，未找到可复用目录",
            )
        if info is None:
            kw = (
                {
                    "enrich": True,
                    **{k: g[k] for k in ("media_page", "free_limit", "evidence") if g.get(k)},
                }
                if deep
                else {}
            )
            info = catalog.discover(g["title"], g["platform"], g["external_id"], g["source"], **kw)
    except Exception as exc:
        return dict(
            page="", episodes=list(manual.values()), reason=f"未能读取剧目目录（{type(exc).__name__}）"
        )
    if manual:
        info["manual"] = True
        combined = {e["ep"]: e for e in info["episodes"]}
        for ep, e in manual.items():
            if info.get("expected") and (
                ep > info["expected"] or e.get("library_total") not in (None, 0, info["expected"])
            ):
                return dict(
                    page=info.get("page", ""),
                    episodes=[],
                    reason="目录与所选分集编号或总集数不一致，请核对版本",
                )
            if ep not in combined:
                combined[ep] = e
                continue
            published = combined[ep]
            seconds = float(published.get("duration") or 0)
            if seconds and e["duration"] and abs(seconds - e["duration"]) > max(2, seconds * 0.03):
                return dict(
                    page=info.get("page", ""),
                    episodes=[],
                    reason=f"第 {ep} 集的目录时长与手工清单冲突，请核实剪辑版本",
                )
            if e["url"]:
                e.setdefault("provider", "指定分集")
                e["duration"] = seconds or e["duration"]
                e["page"] = e["page"] or published.get("page", "")
                combined[ep] = e
            elif not seconds:
                published["duration"] = e["duration"]
        info["episodes"] = [combined[k] for k in sorted(combined)]
        if any(e.get("url") for e in manual.values()):
            info["reason"] = "合并指定清单与同版本公开分集"
    return info


def index_one(e, cache, refresh, local, offline=False):
    result = _index(e, cache, refresh, local, offline)
    fallback = e.get("fallback_url", "")
    if (
        result[1] is None
        and e.get("url")
        and media.remote(fallback)
        and fallback != e["url"]
        and not acquisition.blocked(result[0]["reason"])
    ):
        result = _index(dict(e, url=fallback), cache, refresh, False, offline)
        result[0]["fallback_used"] = True
    return result


def _index(e, cache, refresh, local, offline):
    d = dict(
        ep=int(e["ep"]),
        duration=float(e.get("duration") or 0),
        page=page_url(e.get("page", "")),
        indexed=False,
        reason=e.get("reason", ""),
        provider=e.get("provider", "指定分集" if local else ""),
        free=e.get("free", e.get("public_unlocked")),
        expected_seconds=float(e.get("expected_seconds", e.get("duration")) or 0),
    )
    url = e.get("url")
    if url or e.get("cache_key"):
        try:
            if url:
                proof = {}
                f, hit = media.features(
                    cache, url, local=local, refresh=refresh, offline=offline, proof=proof
                )
                d.update(proof)
                sig = media.signature(url, local)
            else:
                sig = e["cache_key"]
                d.update(bank.provenance(e))
                f, hit = media.cached_features(cache, sig), True
                if f is None:
                    raise ValueError("原剧指纹缺失，需刷新目录")
                if e.get("shared") and bank._digest(bank._fingerprint(f)) != sig:
                    raise ValueError("共享指纹校验失败，请重新补源")
            seconds = float(f["duration"][0])
            if d["duration"] and abs(seconds - d["duration"]) > max(2, d["duration"] * 0.03):
                raise ValueError("与目录时长不符，未作为完整原片")
            if seconds < engine.WINDOW / engine.FPS:
                raise ValueError("短于最小匹配窗口")
            if not f["audio"].any() or not f["video"].any():
                raise ValueError("缺少有效视频或音频")
            d.update(
                indexed=True,
                reason="",
                duration=seconds,
                cached=hit,
                feature_hash=acquisition.fingerprint(f).hex(),
            )
            return d, f, sig
        except Exception as exc:
            d["reason"] = media.describe(exc)
    return d, None, ""


def _completed(path):
    """A successful job already contains all outcomes, indexed by the exact input digests."""
    completed = {}
    try:
        for g in read(path)["groups"]:
            by_id = {}
            for m in g["matches"]:
                by_id.setdefault(m["id"], []).append(m)
            for v in g["videos"]:
                if v.get("match_key"):
                    completed[v["match_key"]] = dict(state=v, matches=by_id.get(v["id"], []))
    except (KeyError, TypeError, AttributeError, ValueError, OSError):
        return {}
    return completed


def _restore_match(path, video, sigs):
    """An interrupted or stale checkpoint is a cache miss, not a failed clip."""
    try:
        item = path if isinstance(path, dict) else read(path)
        state = item["state"]
        matches = item["matches"]
        if (
            not isinstance(state, dict)
            or not isinstance(matches, list)
            or state.get("status")
            not in ("confirmed", "partial", "no_match", "missing_source", "review")
            or not 0 < float(state["duration"]) <= 21600
            or not isinstance(state["reason"], str)
        ):
            return None
        valid_eps = {ep for ep, _ in sigs}
        for m in matches:
            if (
                m["ep"] not in valid_eps
                or m["id"] != video["id"]
                or m["status"] not in ("confirmed", "review")
                or not 0 <= m["q_start"] < m["q_end"] <= float(state["duration"]) + 0.001
                or not 0 <= m["start"] < m["end"] <= 21600
                or not isinstance(m["method"], str)
                or not -1 <= m["score"] <= 1.001
            ):
                return None
        if bool(matches) != (state["status"] in ("confirmed", "partial", "review")):
            return None
        video.update({k: state[k] for k in ("duration", "status", "reason", "cached")}, resumed=True)
        return matches
    except (KeyError, ValueError, TypeError, AttributeError, OSError, OverflowError):
        return None


def process_job(args, groups, total, explicit):
    if not all(shutil.which(cmd) for cmd in ("ffprobe", "ffmpeg")):
        raise ValueError("需安装 FFmpeg 及 ffprobe，并加入 PATH")
    out = args.out
    cache = args.cache
    offline = bool(args.offline)
    want_posters = bool(getattr(args, "posters", False))
    prefetch = bool(getattr(args, "prefetch", False))
    shared_rows = shared.lookup(cache, groups)
    snapshots = bank.read(args.index, groups, cache)
    if args.bundled:
        missing = [g for g in groups if g["key"] not in shared_rows]
        if missing:
            snapshots.update(bank.read(args.bundled, missing, cache))
    previous = {}
    if args.legacy_index:
        previous = bank.read(args.legacy_index, groups, cache)
    sources = (shared_rows, snapshots, previous)
    updates = 0
    keys = {}
    client = None
    if args.yc:
        from .yc import Client

        client = Client.from_env(plaintext=args.yc_plaintext)
    router = None
    if args.norta_root:
        from .norta import Router

        router = Router(
            args.norta_root,
            cache,
            limit=1 if args.norta_limit is None or args.sample else args.norta_limit,
            timeout=args.norta_timeout or 240,
            refresh=args.refresh,
        )
    audit = []
    save(
        out / "job.json",
        {
            "input": str(args.input),
            "sources": str(args.sources or ""),
            "cache": str(cache),
            "bin_sec": args.bin_sec,
            "no_discovery": args.no_discovery,
            "allow_local": args.allow_local,
            "workers": args.workers,
            "library": str(args.library or ""),
            "storage": "shared-v1",
            "offline": offline,
            "prefetch": prefetch,
            "posters": want_posters,
            "mode": args.cmd,
        },
    )
    checkpoint = out / ".matches"
    completed = (
        _completed(out / "results.json") if getattr(args, "job", None) and not args.refresh else {}
    )
    pending_files = []

    def catalog_for(g):
        complete = any(
            snap
            and snap["expected"]
            and len(snap["items"]) == snap["expected"]
            and all(e.get("cache_key") for e in snap["items"].values())
            for snap in (mapping.get(g["key"]) for mapping in sources)
        )
        return discover(
            g,
            explicit,
            args.no_discovery,
            cache=cache,
            refresh=args.refresh,
            deep=True,
            offline=offline or (complete and not args.refresh),
        )

    with ThreadPoolExecutor(args.workers) as pool:
        infos = list(pool.map(catalog_for, groups))
        for g, info in zip(groups, infos):
            for snapshot in sources:
                bank.merge(
                    info,
                    snapshot.get(g["key"]),
                    explicit.get(g["key"], {}),
                    args.refresh,
                    offline=offline,
                    cache=cache,
                )
            g["page"] = info.get("page", "")

            def audit_source(outcome, g=g):
                audit.append(dict(key=g["key"], **outcome))
                save(out / "supplement.json", audit)

            indexed = {}
            sigs = []

            def index(e, g=g):
                local = e.get("recovered", False) or explicit.get(g["key"], {}).get(e["ep"]) is e
                return index_one(e, cache, args.refresh, local, offline)

            preserved = {
                n: r
                for snap in reversed(sources)
                for n, r in snap.get(g["key"], {}).get("items", {}).items()
                if r.get("cache_key")
            }
            results = acquisition.collect(
                g, info, args, client, router, pool, index, preserved, audit_source
            )
            g["reason"] = info.get("reason", "") or ""
            g["expected"] = info.get("expected", 0)
            episodes = info.get("episodes", [])
            for desc, features, sig in results:
                g["episodes"].append(desc)
                if features is not None:
                    sig = shared.canonical(cache, features, sig)
                    indexed[desc["ep"]] = features
                    sigs.append((desc["ep"], sig))
                    desc["cache_key"] = sig
                    keys[g["key"], desc["ep"]] = sig
            updates += shared.publish(cache, g, shared_rows.get(g["key"]))
            library.remember(cache, g, info, g["episodes"])
            for desc in g["episodes"]:
                desc.pop("cache_key", None)
            g["catalog_reused"] = bool(info.get("reused"))
            g["index_reused"] = info.get("bank_reused", 0)
            if args.cmd == "sources":
                if indexed:
                    g["reason"] = f"目录 {len(episodes)} 集，已核验并索引 {len(indexed)} 集"
                elif any(e.get("url") for e in episodes):
                    g["reason"] = "候选分集均未通过校验，详见来源清单"
                continue
            posters = {}
            if want_posters:
                from . import poster

                posters = poster.prepare(
                    g, cache, refresh=args.refresh, workers=args.workers, offline=offline
                )
                g["poster_count"] = len(posters)
            detail = ""
            if not indexed:
                reasons = Counter(e["reason"] for e in g["episodes"] if e["reason"])
                detail = g["reason"] or "需要提供带集号的完整原片文件或媒体直链"
                if reasons:
                    detail += " · " + reasons.most_common(1)[0][0]
                if not posters and not prefetch:
                    for v in g["videos"]:
                        if v["status"] == "pending":
                            v.update(status="missing_source", reason=detail)
                    continue
            else:
                g["reason"] = f"目录 {len(episodes)} 集，已核验并索引 {len(indexed)} 集"
            idx = engine.build_index(indexed) if indexed else None
            ref_hash = intake.digest(engine.MATCH_VERSION + json.dumps(sorted(sigs)))
            del indexed

            def locate(v, g=g, ref_hash=ref_hash, idx=idx, sigs=sigs, detail=detail):
                if v["status"] == "invalid":
                    return []
                media_url = v["media"] or v["url"]
                try:
                    if v["media"] and not media.remote(media_url) and args.allow_local:
                        if media_url.replace("\\", "/").startswith("//"):
                            raise ValueError("仅支持本地文件或公开媒体链接")
                        media_url = str((args.input.parent / media_url).resolve())
                    clip_key = media.signature(media_url, args.allow_local)
                    alias = media.post_alias(cache, g["title"], v["url"])
                    q = None
                    if not v["media"] and not args.refresh:
                        linked, q = media.post_features(cache, alias)
                        if linked:
                            clip_key = linked
                            v["post_reused"] = True
                    v["_query_key"] = clip_key
                    key = intake.digest(g["key"] + "|" + v["id"] + "|" + ref_hash + "|" + clip_key)
                    file = checkpoint / (key + ".json")
                    v["match_key"] = key
                    if not args.refresh and (key in completed or file.exists()):
                        if (
                            not (want_posters or prefetch)
                            or media.cached_features(cache, clip_key) is not None
                        ):
                            restored = _restore_match(
                                file if file.exists() else completed.get(key, file), v, sigs
                            )
                            if restored is not None:
                                if media.remote(media_url) and (cache / (clip_key + ".npz")).is_file():
                                    media.remember_post(alias, clip_key)
                                if idx is None:
                                    v["reason"] = detail
                                return restored
                    if q is None:
                        q, cached = media.features(
                            cache,
                            media_url,
                            post=not v["media"],
                            local=args.allow_local,
                            refresh=args.refresh,
                            offline=offline,
                        )
                    else:
                        cached = True
                    if media.remote(media_url):
                        media.remember_post(alias, clip_key)
                except Exception as exc:
                    v.update(status="unavailable", reason=media.describe(exc))
                    return []
                try:
                    matches = (
                        [dict(m, id=v["id"]) for m in engine.match(q, idx)] if idx is not None else []
                    )
                    duration = float(q["duration"][0])
                    covered = sum(
                        m["q_end"] - m["q_start"] for m in matches if m["status"] == "confirmed"
                    )
                    if idx is None:
                        status, reason = "missing_source", detail
                    elif covered and (
                        covered < duration - 0.5 or any(m["status"] == "review" for m in matches)
                    ):
                        status, reason = (
                            "partial",
                            f"仅确认 {covered:.2f} / {duration:.2f} 秒，其余不计",
                        )
                    elif covered:
                        status, reason = "confirmed", ""
                    elif matches:
                        status, reason = "review", "存在候选片段，证据不足或多解"
                    else:
                        status, reason = "no_match", f"仅检索已建索引的 {len(sigs)} 集，未找到可靠片段"
                    state = dict(status=status, reason=reason, duration=duration, cached=cached)
                    v.update(state)
                    save(file, dict(state=state, matches=matches))
                    pending_files.append(file)
                    return matches
                except Exception as exc:
                    v.update(status="error", reason=media.describe(exc))
                    return []

            for matches in pool.map(locate, g["videos"]):
                g["matches"].extend(matches)
            if posters:
                # Cover clues are re-evaluated even when the clip match was resumed.
                for v in g["videos"]:
                    if v["status"] not in {"missing_source", "no_match", "review"}:
                        continue
                    try:
                        q = media.cached_features(cache, v["_query_key"])
                        clue = poster.suggest(q, posters) if q is not None else None
                    except (OSError, ValueError, KeyError, TypeError):
                        continue
                    if clue:
                        v["poster"] = clue
    if args.export_index:
        bank.write(out / "reference.dli", groups, cache, keys)
    table(acquisition.audit_rows(groups), out / "acquisition.csv")
    report.gaps(groups, out)
    if args.cmd == "sources":
        source_table(groups, out)
        stats = coverage(groups)
        stats["updated_episodes"] = updates
        save(out / "summary.json", stats)
        return stats
    # Do not persist raw media URLs, even in a job checkpoint.
    for g in groups:
        g.pop("source", None)
        for v in g["videos"]:
            v.pop("_query_key", None)
            v.pop("media", None)
            v["url"] = report._fb_url(v.get("url", ""))
    state = dict(
        rows=total,
        groups=groups,
        algorithm=engine.VERSION,
        matcher=engine.MATCH_VERSION,
        updated_episodes=updates,
        created=datetime.now(timezone.utc).isoformat(),
    )
    save(out / "results.json", state)
    # Only retire files created by this execution, after the atomic results commit.
    for file in pending_files:
        try:
            file.unlink(missing_ok=True)
        except OSError:
            pass
    if pending_files:
        try:
            checkpoint.rmdir()
        except OSError:
            pass
    source_table(groups, out)
    return render(state, out, args.bin_sec)


def render(state, out, bin_sec):
    groups = state["groups"]
    exported = report.export(out, groups, bin_sec)
    counts = Counter(v["status"] for g in groups for v in g["videos"])
    compact = dict(
        updated_episodes=state.get("updated_episodes", 0),
        rows=state["rows"],
        unique_pairs=sum(counts.values()),
        statuses=dict(counts),
        videos_with_matches=counts["confirmed"] + counts["partial"],
        confirmed_segments=sum(m["status"] == "confirmed" for g in groups for m in g["matches"]),
        review_segments=sum(m["status"] == "review" for g in groups for m in g["matches"]),
        bin_sec=bin_sec,
        **exported,
        shows=[
            dict(
                title=g["title"],
                platform=g["platform"],
                total=len(g["videos"]),
                indexed=sum(e["indexed"] for e in g["episodes"]),
                episodes=len(g["episodes"]),
                matched=sum(v["status"] in ("confirmed", "partial") for v in g["videos"]),
                reason=g.get("reason", ""),
            )
            for g in groups
        ],
    )
    compact["coverage"] = {k: v for k, v in coverage(groups).items() if k != "shows"}
    compact["query_features"] = sum(bool(v.get("duration")) for g in groups for v in g["videos"])
    compact["compared"] = sum(counts[k] for k in ("confirmed", "partial", "no_match", "review"))
    compact["resumed"] = sum(bool(v.get("resumed")) for g in groups for v in g["videos"])
    compact["post_reused"] = sum(bool(v.get("post_reused")) for g in groups for v in g["videos"])
    compact["poster_candidates"] = sum(bool(v.get("poster")) for g in groups for v in g["videos"])
    save(out / "summary.json", compact)
    return compact


def coverage(groups):
    eps = [e for g in groups for e in g["episodes"]]
    return dict(
        dramas=len(groups),
        with_catalog=sum(bool(g["episodes"]) for g in groups),
        with_index=sum(any(e["indexed"] for e in g["episodes"]) for g in groups),
        indexed=sum(e["indexed"] for e in eps),
        episodes=len(eps),
        durations=sum(e["duration"] > 0 for e in eps),
        reused=sum(bool(e.get("cached")) for e in eps),
        imported=sum(g.get("index_reused", 0) for g in groups),
        covers=sum(g.get("poster_count", 0) for g in groups),
        shows=[
            dict(
                title=g["title"],
                platform=g["platform"],
                catalog=len(g["episodes"]),
                indexed=sum(e["indexed"] for e in g["episodes"]),
                reason=g.get("reason", ""),
            )
            for g in groups
        ],
    )


def probe(args, groups):
    start = time.monotonic()
    jobs = [(g["key"], v) for g in groups for v in g["videos"][: args.per_show or None]]

    def check(j):
        key, v = j
        v = v.copy()
        if v["media"] and not media.remote(v["media"]) and args.allow_local:
            v["media"] = str((args.input.parent / v["media"]).resolve())
        return dict(
            key=key,
            **media.inspect_video(
                v, args.cache if args.extract else None, args.allow_local, args.refresh
            ),
        )

    with ThreadPoolExecutor(args.workers) as pool:
        result = list(pool.map(check, jobs))
    summary = dict(
        checked=len(result),
        ok=sum(d["ok"] for d in result),
        mode="features" if args.extract else "header",
        seconds=round(time.monotonic() - start, 3),
    )
    save(args.out / "probe.json", dict(summary=summary, videos=result))
    return summary
