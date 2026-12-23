"""Map verified local session files onto known, missing episodes without reading media URLs."""

from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter, defaultdict
from pathlib import Path, PureWindowsPath

from .catalog import _norm

_REQUIRED = {"剧名", "剧场", "总集数", "文件模板"}
_FIELDS = _REQUIRED | {"外部剧ID", "版本备注", "选择集号", "清单相对路径", "槽位", "清单剧名"}
_TOKEN = re.compile(r"\{ep(?::0([1-6])d)?\}")
_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", re.I)


class _Invalid(Exception):
    """Static messages only; filenames and manifest values may contain confidential data."""


def _local(value):
    if not value or str(value).replace("\\", "/").startswith("//"):
        raise _Invalid("需要本地目录和本地映射表")
    path = Path(value).resolve(strict=True)
    if str(path).replace("\\", "/").startswith("//"):
        raise _Invalid("不接受网络共享目录")
    return path


def _inside(root, name, exts):
    path = name.replace("\\", "/")
    parts = path.split("/")
    if (
        PureWindowsPath(path).drive
        or re.search(r'[\x00-\x1f:*?"<>|]', path)
        or any(
            not p or p in {".", ".."} or p.endswith((" ", ".")) or _DEVICE.fullmatch(p) for p in parts
        )
        or Path(path).suffix.lower() not in exts
    ):
        raise _Invalid("文件路径或模板不符合本地缓存约定")
    # Check each directory before descending into it, including Windows junctions.
    target = root
    for part in parts:
        step = target / part
        if step.is_symlink() or getattr(step, "is_junction", lambda: False)():
            raise _Invalid("缓存路径含符号链接或目录联接")
        target = step.resolve(strict=True)
        if not target.is_relative_to(root):
            raise _Invalid("文件超出缓存目录")
    if not target.is_file() or not target.stat().st_size:
        raise _Invalid("缓存文件为空或不可用")
    return target


def _rows(mapping):
    path = _local(mapping)
    if not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
        raise _Invalid("映射表无效或过大")
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("gb18030")
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    fields = reader.fieldnames or []
    if len(fields) != len(set(fields)) or not _REQUIRED <= set(fields) <= _FIELDS:
        raise _Invalid("请核对历史缓存映射表的表头")
    records = []
    for row in reader:
        if None in row or None in row.values() or len(records) >= 10000:
            raise _Invalid("映射表列数异常或行数过多，请用双引号包裹含逗号的字段")
        records.append({k: (row.get(k) or "").strip() for k in _FIELDS})
    return records


def _int(value):
    if not re.fullmatch(r"[0-9]{1,9}", str(value)):
        raise _Invalid("编号必须为非负整数")
    return int(value)


def _selection(value, total):
    if not value:
        return set(range(1, total + 1))
    selected = set()
    for token in value.replace("，", ",").split(","):
        a, sep, b = token.partition("-")
        lo = _int(a.strip())
        hi = _int(b.strip()) if sep else lo
        if not 1 <= lo <= hi <= total or selected.intersection(range(lo, hi + 1)):
            raise _Invalid("选择集号重复或超出目录")
        selected.update(range(lo, hi + 1))
    return selected


def _manifest(root, row, total):
    name = row["清单相对路径"]
    if not name and not row["槽位"] and not row["清单剧名"]:
        return
    if not name or not row["槽位"]:
        raise _Invalid("清单相对路径与槽位必须同时提供")
    slot = _int(row["槽位"])
    title = row["清单剧名"] or row["剧名"]
    path = _inside(root, name, {".json"})
    if path.stat().st_size > 32 * 1024 * 1024:
        raise _Invalid("缓存清单过大")
    records = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(records, list):
        raise _Invalid("清单必须是分集数组")
    seen = []
    for r in records:
        if not isinstance(r, dict) or "n" not in r:
            raise _Invalid("清单缺少槽位")
        if _int(r["n"]) == slot:
            if r.get("title") != title:
                raise _Invalid("清单槽位中的剧名不一致")
            seen.append(_int(r.get("ep")))
    if sorted(seen) != list(range(1, total + 1)):
        raise _Invalid("清单集号不完整、重复或越界")


def _render(template, ep):
    # Never evaluate arbitrary Python format strings from a spreadsheet.
    tokens = list(_TOKEN.finditer(template))
    if len(tokens) != 1 or re.search(r"[{}]", _TOKEN.sub("", template)):
        raise _Invalid("文件模板需且仅含一个 {ep} 或 {ep:02d} 集号占位符")
    width = int(tokens[0][1] or 1)
    return _TOKEN.sub(str(ep).zfill(width), template)


def supplement(g, info, mapping, root, *, numbers=None):
    """Assign local filenames only. The caller still validates, hashes and decodes each candidate."""
    stats = dict(source="recovery", status="skipped", attempted=0, added=0, failed=0, errors=[])

    def skip(message, status="skipped"):
        stats.update(status=status, skip_reason=message)
        return stats

    eps = info.get("episodes") or []
    if not eps or not g.get("title") or not g.get("platform"):
        return skip("历史缓存需要已核验的剧名、剧场和目录")
    total = info.get("expected") or len(eps)
    entries = {e.get("ep"): e for e in eps}
    if (
        type(total) is not int
        or not 1 <= total <= 2000
        or len(eps) != total
        or any(type(ep) is not int for ep in entries)
        or set(entries) != set(range(1, total + 1))
        or any(e.get("library_total") not in (0, None, total) for e in eps)
    ):
        return skip("当前目录集号缺失、重复或总集数冲突", "invalid_catalog")
    missing = {
        n
        for n, e in entries.items()
        if (numbers is None or n in numbers)
        and not any(e.get(k) for k in ("cache_key", "url", "indexed"))
    }
    if not missing:
        return skip("目标集已覆盖")
    plan = defaultdict(list)
    try:
        root = _local(root)
        if not root.is_dir():
            raise _Invalid("历史缓存根目录无效")
        rows = [
            row
            for row in _rows(mapping)
            if _norm(row["剧名"]) == _norm(g["title"]) and _norm(row["剧场"]) == _norm(g["platform"])
        ]
        if not rows:
            return skip("映射表无同名同平台剧目", "not_found")
        external = str(g.get("external_id") or "")
        version = str(g.get("version") or "")
        matches = [
            r
            for r in rows
            if _int(r["总集数"]) == total
            and r["版本备注"] == version
            and (not r["外部剧ID"] or r["外部剧ID"] == external)
        ]
        if not matches or (
            len({(r["外部剧ID"], r["版本备注"]) for r in rows}) > 1
            and any(not r["外部剧ID"] for r in matches)
        ):
            return skip("历史映射与剧目 ID、版本或总集数不符，或版本不唯一", "mismatch")
        for idx, row in enumerate(matches):
            for ep in _selection(row["选择集号"], total) & missing:
                plan[ep].append(idx)
    except _Invalid as exc:
        return skip(str(exc), "invalid_mapping")
    except (OSError, ValueError, RuntimeError, csv.Error):
        return skip("无法读取本地缓存目录或映射表", "invalid_mapping")
    if not plan:
        return skip("指定范围内没有可恢复的缺集")
    info["manual"] = True
    validated = {}
    paths = {}
    errors = {}
    for ep, indices in sorted(plan.items()):
        if len(indices) != 1:
            errors[ep] = "同集存在多个缓存映射"
            continue
        idx = indices[0]
        row = matches[idx]
        if idx not in validated:
            try:
                _manifest(root, row, total)
                validated[idx] = ""
            except _Invalid as exc:
                validated[idx] = str(exc)
            except (OSError, ValueError, RuntimeError):
                validated[idx] = "缓存清单无法读取或格式异常"
        if validated[idx]:
            errors[ep] = validated[idx]
            continue
        try:
            path = _inside(root, _render(row["文件模板"], ep), {".mp4", ".m3u8"})
            stat = path.stat()
            paths[ep] = (path, (stat.st_dev, stat.st_ino) if stat.st_ino else path)
        except _Invalid as exc:
            errors[ep] = str(exc)
        except (OSError, ValueError, RuntimeError):
            errors[ep] = "缓存缺失或不可读取"
    counts = Counter(k for p, k in paths.values())
    for ep, (path, key) in paths.items():
        if counts[key] > 1:
            errors[ep] = "多集指向同一缓存文件"
            continue
        entries[ep].update(url=str(path), provider="历史缓存", recovered=True, reason="")
        stats["added"] += 1
    for ep, message in sorted(errors.items()):
        entries[ep]["reason"] = message
        stats["errors"].append(dict(ep=ep, reason=message))
    stats.update(
        status="candidates" if stats["added"] else "empty", attempted=len(plan), failed=len(errors)
    )
    return stats
