"""Confirmed intervals -> episode-local bins, one PNG per edition, XLSX and ZIP."""

import math
import os
import re
import zipfile
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from PIL import Image, ImageDraw, ImageFont

STATUS = {
    "confirmed": "已确认",
    "partial": "部分确认",
    "review": "待复核",
    "unavailable": "无法读取",
    "missing_source": "缺少原片",
    "no_match": "已查范围未命中",
    "invalid": "输入有误",
    "error": "处理异常",
    "pending": "待处理",
}
NAVY, MUTED, TEAL = "#122E49", "#50667B", "#006F76"
GRID, GAP, AMBER = "#DFE7ED", "#E7EDF3", "#AB4B19"


def _ms(value):
    return round(float(value or 0) * 1000)


def _time(ms):
    m, s = divmod(ms // 1000, 60)
    tail = f".{ms % 1000:03d}".rstrip("0") if ms % 1000 else ""
    return f"{m:02d}:{s:02d}{tail}"


def aggregate(group, bin_sec=10):
    """Millisecond half-open intervals. None means unknown, never a zero."""
    if not isinstance(bin_sec, int) or bin_sec <= 0:
        raise ValueError("bin_sec must be a positive integer")
    width = 1000 * bin_sec
    episodes, offset, previous = {}, 0, 0
    for e in sorted(group["episodes"], key=lambda x: x["ep"]):
        ep = e["ep"]
        if ep in episodes:
            raise ValueError(f"Duplicate episode number: {ep}")
        if ep != previous + 1:
            offset = None
        length = max(0, _ms(e.get("duration")))
        episodes[ep] = dict(length=length, offset=offset, indexed=bool(e["indexed"] and length))
        offset = offset + length if length and offset is not None else None
        previous = ep

    hits, confirmed = defaultdict(set), set()
    for m in group["matches"]:
        if m["status"] != "confirmed":
            continue
        ep = m["ep"]
        e = episodes.get(ep)
        if not e or not e["indexed"]:
            continue
        a, b = max(0, _ms(m["start"])), min(e["length"], _ms(m["end"]))
        if a >= b:
            continue
        confirmed.add(m["id"])
        for idx in range(a // width, (b - 1) // width + 1):
            hits[ep, idx].add(m["id"])

    bins, peaks = [], {}
    searched = bool(confirmed) or any(v["status"] == "no_match" for v in group["videos"])
    for ep, e in episodes.items():
        for a in range(0, e["length"], width):
            n = len(hits[ep, a // width]) if e["indexed"] and searched else None
            row = dict(ep=ep, start=a, end=min(a + width, e["length"]), count=n)
            bins.append(row)
            if n and (ep not in peaks or peaks[ep]["count"] < n):
                peaks[ep] = row
    return dict(
        episodes=episodes,
        total=offset,
        bins=bins,
        confirmed=len(confirmed),
        peaks=sorted(peaks.values(), key=lambda r: -r["count"])[:3],
        indexed=sum(e["indexed"] for e in episodes.values()),
        views=sum(int(v.get("views") or 0) for v in group["videos"]),
        statuses=Counter(v["status"] for v in group["videos"]),
        bin_sec=bin_sec,
    )


@lru_cache(maxsize=64)
def _font(size, bold):
    win = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    names = [
        os.getenv("DRAMA_FONT"),
        win / ("msyhbd.ttc" if bold else "msyh.ttc"),
        win / "msyh.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "NotoSansCJK-Regular.ttc",
        "DejaVuSans.ttf",
    ]
    for name in filter(None, names):
        try:
            return ImageFont.truetype(str(name), size * 2)
        except OSError:
            continue
    return ImageFont.load_default(size=size * 2)


class _Canvas:
    def __init__(self):
        self.image = Image.new("RGB", (3840, 2160), "white")
        self.draw = ImageDraw.Draw(self.image)

    def text(self, x, y, value, size=24, color=NAVY, bold=False, align="l", width=1740):
        value = " ".join(str(value).split())[:500]
        font = _font(size, bold)
        while font.getlength(value) > width * 2 and size > 19:
            size -= 2
            font = _font(size, bold)
        if font.getlength(value) > width * 2:
            while value and font.getlength(value + "…") > width * 2:
                value = value[:-1]
            value += "…"
        self.draw.text((x * 2, y * 2), value, font=font, fill=color, anchor=align + "m")

    def rect(self, x, y, x1, y1, fill):
        self.draw.rectangle((x * 2, y * 2, x1 * 2, y1 * 2), fill=fill)

    def rule(self, y):
        self.rect(84, y, 1836, y + 1, GRID)


def _overview(c, g, data):
    stats = data["statuses"]
    if not data["indexed"]:
        why = "缺少可用的原剧索引"
        todo = "补充可读取的原剧分集来源并建立索引后，重新运行定位。"
    elif stats["pending"]:
        why = "视频定位尚未完成"
        todo = "继续处理剩余素材，完成后重新导出。"
    else:
        why = "当前没有可确认的引用片段"
        todo = "查看工作簿中的待处理记录，核对来源、剧集版本和匹配证据。"
    c.text(84, 260, "本批素材概览", 31, bold=True)
    items = [
        ("去重素材数", f"{len(g['videos']):,}"),
        ("表内累计播放量", f"{data['views']:,}" if data["views"] else "—"),
        ("已索引集数 / 目录集数", f"{data['indexed']} / {len(data['episodes']) or '未知'}"),
    ]
    for i, (label, number) in enumerate(items):
        x = 84 + i * 597
        c.text(x, 359, label, 25, MUTED)
        c.text(x, 437, number, 59, TEAL, True, width=530)
    c.rule(526)
    clues = Counter(v["poster"]["ep"] for v in g["videos"] if v.get("poster"))
    if clues:
        c.text(84, 580, "分集封面线索", 29, bold=True)
        c.text(
            1836,
            580,
            f"{sum(clues.values())} 条素材需复核    /    已比对 {g.get('poster_count', 0)} 张分集封面",
            24,
            MUTED,
            align="r",
        )
        for i, (ep, n) in enumerate(sorted(clues.items(), key=lambda pair: (-pair[1], pair[0]))[:5]):
            x = 84 + i * 354
            c.rect(x, 628, x + 334, 722, "#EEF6F6")
            c.text(x + 24, 675, f"第 {ep} 集", 27, NAVY, True, width=152)
            c.text(x + 307, 675, f"{n} 条", 26, TEAL, True, "r", 120)
        c.rect(84, 781, 1836, 990, "#F3F6F9")
        c.rect(84, 781, 92, 990, AMBER)
        c.text(130, 843, why + "，暂不绘制引用曲线", 34, AMBER, True, width=1640)
        c.text(
            130,
            923,
            "上方最多列出 5 个候选集号。封面没有集内时间戳，请按工作簿「封面线索」核对原片。",
            27,
            MUTED,
            width=1640,
        )
        return
    c.text(84, 593, "定位状态", 30, bold=True)
    c.text(
        84,
        676,
        "      ·      ".join(f"{STATUS.get(k, k)}  {v:,} 条" for k, v in stats.most_common()),
        30,
    )
    c.rect(84, 765, 1836, 990, "#F3F6F9")
    c.rect(84, 765, 92, 990, AMBER)
    c.text(130, 833, why + "，暂不绘制引用曲线", 35, AMBER, True, width=1640)
    if data["indexed"] and data["indexed"] < len(data["episodes"]):
        todo = f"当前只检索了 {data['indexed']} 集。其余 {len(data['episodes']) - data['indexed']} 集尚无可用原片，不能判断引用情况。"
    c.text(130, 915, todo, 27, MUTED, width=1640)


def _plot_range(data):
    """Expand a readable prefix if a long inaccessible tail would hide the signal."""
    eps = data["episodes"]
    last = max(ep for ep, meta in eps.items() if meta["indexed"])
    visible = {ep: e for ep, e in eps.items() if ep <= last}
    if (
        len(visible) * 2 <= len(eps)
        and len(visible) == last
        and all(e["indexed"] and e["offset"] is not None for e in visible.values())
    ):
        label = f"第 1–{last} 集" if last > 1 else "第 1 集"
        return (
            visible,
            sum(e["length"] for e in visible.values()),
            f"仅显示{label}，其余 {len(eps) - last} 集未索引",
        )
    note = "灰色为未索引时段，不计为零引用" if data["indexed"] < len(eps) else ""
    return eps, data["total"], note


def _curve(c, g, data):
    eps, total, note = _plot_range(data)
    peaks = data["peaks"]
    x0, x1, top, base = 138, 1810, 335, 687
    c.text(84, 242, f"每 {data['bin_sec']} 秒的引用视频数（条）", 29, bold=True, width=600)
    summary = (
        f"去重后 {len(g['videos']):,} 条视频    /    {data['confirmed']:,} 条有确认片段"
        f"    /    已索引 {data['indexed']} 集（目录共 {len(data['episodes'])} 集）"
    )
    c.text(1836, 242, summary, 25, MUTED, align="r", width=1090)
    # If an episode length is unknown, equal-width panels avoid inventing an offset.
    positions = {}
    last_label = -100
    for i, (ep, meta) in enumerate(eps.items()):
        lo = meta["offset"] / total if total else i / len(eps)
        hi = (meta["offset"] + meta["length"]) / total if total else (i + 1) / len(eps)
        a, b = x0 + lo * (x1 - x0), x0 + hi * (x1 - x0)
        positions[ep] = a, b
        c.rect(a, 282, b, 322, "#F1F4F7" if i % 2 else "#F9FAFC")
        if not meta["indexed"]:
            c.rect(a, top, b, base, GAP)
        mid = (a + b) / 2
        if mid - last_label > 82 and (len(eps) < 22 or not i or ep % 5 == 0):
            c.text(mid, 302, f"第 {ep} 集" if b - a > 85 else ep, 21, MUTED, align="m", width=80)
            last_label = mid
            c.rect(a, top, a + 0.5, base, GRID)
    maximum = peaks[0]["count"]
    step = max(1, math.ceil(maximum * 1.18 / 5))
    lines = 5 if maximum >= 5 else maximum + 1

    def y(n):
        return base - n * (base - top) / (lines * step)

    for i in range(lines + 1):
        c.rect(x0, y(i * step), x1, y(i * step) + 0.5, GRID)
        c.text(x0 - 20, y(i * step), i * step, 23, MUTED, align="r", width=100)

    def x(row, field):
        ep = row["ep"]
        a, b = positions[ep]
        return a + (b - a) * row[field] / eps[ep]["length"]

    paths = []
    previous = None
    for row in data["bins"]:
        if row["count"] is None:
            previous = None
            continue
        a, b, h = x(row, "start"), x(row, "end"), y(row["count"])
        if previous is None or (row["ep"] != previous and (not total or previous + 1 != row["ep"])):
            paths.append([])
        paths[-1].extend([(2 * a, 2 * h), (2 * b, 2 * h)])
        previous = row["ep"]
    for path in paths:
        c.draw.polygon([(path[0][0], 2 * base), *path, (path[-1][0], 2 * base)], "#D6EFEC")
        c.draw.line(path, TEAL, width=5, joint="curve")
    labels = []
    for i, p in enumerate(peaks):
        xx, yy = (x(p, "start") + x(p, "end")) / 2, y(p["count"])
        col = TEAL if i else AMBER
        c.draw.ellipse((2 * xx - 14, 2 * yy - 14, 2 * xx + 14, 2 * yy + 14), col, "white", width=3)
        if not any(abs(xx - px) < 105 and abs(yy - py) < 49 for px, py in labels):
            c.text(xx, yy - 29, p["count"], 27, col, True, "m", 96)
            labels.append((xx, yy))
    if total:
        unit = next(
            (
                s * 1000
                for s in (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600)
                if s * 10000 >= total
            ),
            math.ceil(total / 10),
        )
        for t in [t for t in range(0, total, unit) if t < total - unit * 0.65] + [total]:
            c.text(x0 + (x1 - x0) * t / total, 726, _time(t), 22, MUTED, align="m", width=108)
        axis = "累计时间（分:秒）   ·   上沿为集数"
    else:
        axis = "分集展示（上沿为集数）   ·   部分集数或时长未知，集内时间等比例展示"
    c.text(x0, 781, axis, 22, MUTED, width=1050)
    if note:
        c.text(
            x1,
            781,
            note,
            22,
            AMBER if len(eps) != len(data["episodes"]) else MUTED,
            align="r",
            width=605,
        )
    c.rule(827)
    c.text(84, 870, "各集引用峰值排名", 27, bold=True)
    c.text(1836, 870, "每集取一个最高区间，同一视频在区间内只计一次", 23, MUTED, align="r")
    for i, p in enumerate(peaks):
        left = 84 + 600 * i
        c.text(left, 941, f"0{i + 1}", 34, TEAL if i else AMBER, True)
        c.text(
            left + 70,
            941,
            f"第 {p['ep']} 集    {_time(p['start'])} – {_time(p['end'])}",
            30,
            bold=True,
            width=480,
        )
        c.text(
            left + 70,
            997,
            f"{p['count']:,} 条视频    ·    占已确认视频的 {p['count'] / data['confirmed']:.1%}",
            23,
            MUTED,
            width=485,
        )


def _render(g, data, path):
    c = _Canvas()
    platform = g.get("platform") or ""
    brand = {
        "yourchannel_drama": "YourChannel",
        "shortmax": "ShortMax",
        "dramabox": "DramaBox",
        "netshort": "NetShort",
        "stardusttv": "StarDustTV",
        "flickreels": "FlickReels",
    }.get(platform.lower(), platform)
    c.text(84, 60, "DRAMA LOCATOR    /    FACEBOOK", 23, TEAL, True)
    label = "短剧引用分布" if data["confirmed"] else "素材概览   ·   数据不足"
    c.text(
        1836,
        60,
        "    /    ".join(filter(None, [brand, g.get("version"), label])),
        24,
        MUTED,
        align="r",
        width=1190,
    )
    c.text(84, 129, g["title"], 51, bold=True)
    c.rule(195)
    (_curve if data["confirmed"] else _overview)(c, g, data)
    c.image.resize((1920, 1080), Image.Resampling.LANCZOS).save(path)


def _fb_url(text):
    try:
        u = urlsplit(str(text))
        host = u.hostname or ""
        if u.scheme not in ("http", "https") or not (
            host in ("facebook.com", "fb.watch", "fb.com") or host.endswith(".facebook.com")
        ):
            return ""
        query = urlencode(
            [
                (k, v)
                for k, v in parse_qsl(u.query)
                if k in ("v", "story_fbid", "id", "fbid", "video_id")
            ]
        )
        return urlunsplit(("https", host, u.path, query, ""))
    except ValueError:
        return ""


def _append(ws, values):
    cells = []
    for value in values:
        if isinstance(value, str):
            value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", value)
        cell = WriteOnlyCell(ws, value=value)
        if isinstance(value, str):
            cell.data_type = "s"  # Keep untrusted strings literal, including "=..." and "#REF!".
        elif isinstance(value, float):
            cell.number_format = "0.000"
        elif isinstance(value, int):
            cell.number_format = "#,##0"
        cells.append(cell)
    ws.append(cells)
    if ws.cell(1, len(cells)).value == "原帖链接" and cells[-1].value:
        cells[-1].hyperlink = cells[-1].value
        cells[-1].style = "Hyperlink"


def _tables(posters=False):
    book = Workbook()
    book.remove(book.active)
    for title, headers in [
        (
            "剧目汇总",
            "剧名 剧目键 剧场 外部剧ID 去重视频 累计播放 目录集数 已索引集数 有确认片段的视频 已确认片段数 图片类型 图片文件 版本备注",
        ),
        ("视频状态", "剧名 剧目键 视频ID 原表行号 累计播放 状态 原因 原帖链接"),
        (
            "定位明细",
            "剧名 剧目键 视频ID 集数 素材起点秒 素材终点秒 集内起点秒 集内终点秒 全剧起点秒 全剧终点秒 状态 方法 匹配得分 证据 集内区间（分:秒） 原帖链接",
        ),
        (
            "区间统计",
            "剧名 剧目键 集数 集内起点秒 集内终点秒 全剧起点秒 全剧终点秒 检索范围 引用视频数",
        ),
        ("待处理", "剧名 剧目键 视频ID 原表行号 状态 原因 原帖链接"),
        *(
            [
                (
                    "封面线索",
                    "剧名 剧目键 视频ID 原表行号 候选集号 相似度 候选差距 证据 复核说明 原帖链接",
                )
            ]
            if posters
            else []
        ),
    ]:
        ws = book.create_sheet(title)
        ws.append(headers.split())
        ws.freeze_panes = "C2"
        ws.sheet_view.showGridLines = False
        ws.row_dimensions[1].height = 24
        for c in ws[1]:
            c.fill = PatternFill("solid", fgColor="16394D")
            c.font = Font(bold=True, color="FFFFFF")
            c.alignment = Alignment(vertical="center")
            ws.column_dimensions[c.column_letter].width = {
                "剧名": 42,
                "剧目键": 20,
                "视频ID": 42,
                "外部剧ID": 27,
                "原因": 64,
                "复核说明": 58,
                "原帖链接": 68,
                "证据": 60,
                "图片文件": 65,
                "有确认片段的视频": 24,
                "状态": 20,
                "原表行号": 24,
                "集内区间（分:秒）": 27,
                "版本备注": 28,
            }.get(c.value, 17)
    return book


def _ranges(numbers):
    groups = []
    for n in sorted(set(numbers)):
        if groups and groups[-1][1] + 1 == n:
            groups[-1][1] = n
        else:
            groups.append([n, n])
    return "、".join(str(a) if a == b else f"{a}–{b}" for a, b in groups)


def gaps(groups, out):
    """Prioritize shows with many unresolved clips. Missing episodes are not zero hits."""
    book = Workbook()
    ws = book.active
    ws.title = "补源优先级"
    _append(
        ws,
        [
            "剧名",
            "剧场",
            "外部剧ID",
            "素材数",
            "未完整定位",
            "有封面线索",
            "已索引集数",
            "目录集数",
            "待补集号",
            "建议先核验",
            "剧目键",
        ],
    )
    choices = []
    for g in groups:
        indexed = {e["ep"] for e in g["episodes"] if e["indexed"]}
        known = {e["ep"] for e in g["episodes"]}
        total = int(g.get("expected") or 0)
        missing = (set(range(1, total + 1)) if total else known) - indexed
        counts = Counter(
            v["poster"]["ep"] for v in g["videos"] if v.get("poster") and v["poster"]["ep"] in missing
        )
        open_count = sum(v["status"] != "confirmed" for v in g["videos"])
        hint = "、".join(f"第 {ep} 集（{n} 条线索）" for ep, n in counts.most_common(5))
        choices.append(
            [
                g["title"],
                g.get("platform", ""),
                str(g.get("external_id", "")),
                len(g["videos"]),
                open_count,
                sum(bool(v.get("poster")) for v in g["videos"]),
                len(indexed),
                total or len(known) or None,
                _ranges(missing) or ("目录待核实" if not total else "已覆盖"),
                hint or ("待补目录" if not known else ""),
                g["key"],
            ]
        )
    for row in sorted(choices, key=lambda r: (-r[4], -r[5], r[0])):
        _append(ws, row)
    for cell, width in zip(ws[1], (54, 21, 26, 12, 18, 18, 16, 16, 46, 79, 20)):
        ws.column_dimensions[cell.column_letter].width = width
        cell.fill = PatternFill("solid", fgColor="16394D")
        cell.font = Font(bold=True, color="FFFFFF")
    ws.sheet_view.showGridLines = False
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions
    ws.row_dimensions[1].height = 24
    book.save(out / "gaps.xlsx")


def source_book(rows, path):
    """Editable copy with text-safe long platform IDs, including leading zeros."""
    book = Workbook()
    ws = book.active
    ws.title = "原片清单"
    ws.freeze_panes = "B2"
    ws.sheet_view.showGridLines = False
    for r in rows:
        _append(ws, r)
    for cell, width in zip(
        ws[1], (46, 18, 25, 15, 30, 10, 14, 42, 38, 55, 36, 40, 14, 45, 17, 46, 29, 16, 56)
    ):
        ws.column_dimensions[cell.column_letter].width = width
        cell.fill = PatternFill("solid", fgColor="16394D")
        cell.font = Font(bold=True, color="FFFFFF")
    ws.row_dimensions[1].height = 24
    for row in ws.iter_rows(min_row=2):
        row[2].number_format = "@"
        row[7].fill = PatternFill("solid", fgColor="FFF0C9")
        row[7].number_format = "@"
        if len(row) >= 19:
            row[16].number_format = "@"
            if row[16].value is not None and not isinstance(row[16].value, str):
                row[16].value = str(row[16].value)
            row[17].number_format = "@"
            row[18].number_format = "@"
        if len(row) >= 16 and row[14].value and row[9].value != "已索引":
            for col in [0, 5, 14, 15]:
                row[col].fill = PatternFill("solid", fgColor="D6EFEC")
                row[col].font = Font(bold=True, color="006F76")
            if str(row[8].value or "").startswith("https://"):
                row[8].hyperlink = row[8].value
                row[8].style = "Hyperlink"
    ws.auto_filter.ref = ws.dimensions
    book.save(path)


def _details(book, g, data, filename):
    prefix = [g["title"], g["key"]]
    _append(
        book["剧目汇总"],
        prefix
        + [
            g.get("platform"),
            str(g.get("external_id") or ""),
            len(g["videos"]),
            data["views"],
            len(data["episodes"]),
            data["indexed"],
            data["confirmed"],
            sum(m["status"] == "confirmed" for m in g["matches"]),
            "引用曲线" if data["confirmed"] else "素材概览",
            filename,
            g.get("version", ""),
        ],
    )
    urls = {}
    for v in g["videos"]:
        url = urls[v["id"]] = _fb_url(v.get("url"))
        base = prefix + [str(v["id"]), str(v["rows"])]
        tail = [STATUS.get(v["status"], v["status"]), v.get("reason", ""), url]
        _append(book["视频状态"], base + [v.get("views")] + tail)
        if v["status"] != "confirmed":
            _append(book["待处理"], base + tail)
        if v.get("poster"):
            clue = v["poster"]
            _append(
                book["封面线索"],
                base
                + [
                    clue["ep"],
                    clue["score"],
                    clue["margin"],
                    clue["evidence"],
                    "仅单帧线索，须核对原集。无时间定位，不计入曲线",
                    url,
                ],
            )

    def timing(ep, a, b):
        offset = data["episodes"].get(ep, {}).get("offset")
        return [ep, a / 1000, b / 1000] + (
            [None, None] if offset is None else [(offset + a) / 1000, (offset + b) / 1000]
        )

    for m in g["matches"]:
        ep, *times = timing(m["ep"], _ms(m["start"]), _ms(m["end"]))
        _append(
            book["定位明细"],
            prefix
            + [
                str(m["id"]),
                ep,
                m["q_start"],
                m["q_end"],
                *times,
                STATUS.get(m["status"], m["status"]),
                m["method"],
                m["score"],
                str(m.get("evidence", "")),
                f"{_time(_ms(m['start']))} – {_time(_ms(m['end']))}",
                urls.get(m["id"], ""),
            ],
        )
    for b in data["bins"]:
        state = (
            "已检索"
            if b["count"] is not None
            else ("暂无确认结果" if data["episodes"][b["ep"]]["indexed"] else "未索引")
        )
        _append(book["区间统计"], prefix + timing(b["ep"], b["start"], b["end"]) + [state, b["count"]])


def export(out: Path, groups: list[dict], bin_sec: int = 10) -> dict:
    """Write the current batch only; never glob stale files into a rerun's archive."""
    out = Path(out)
    (out / "charts").mkdir(parents=True, exist_ok=True)
    book, curves = _tables(any(v.get("poster") for g in groups for v in g["videos"])), 0
    root = out / (".report-" + uuid4().hex)
    root.mkdir()
    try:
        with zipfile.ZipFile(root / "charts.zip", "w", zipfile.ZIP_STORED) as z:
            for g in groups:
                data = aggregate(g, bin_sec)
                curves += bool(data["confirmed"])
                title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", g["title"])[:76].strip(". ")
                key = re.sub(r"[^\w-]", "_", str(g["key"]))[:32]
                name = f"{title}_{key}.png"
                _render(g, data, root / name)
                z.write(root / name, name)
                _details(book, g, data, name)
        for ws in book:
            ws.auto_filter.ref = f"A1:{get_column_letter(ws.max_column)}{ws.max_row}"
        book.save(root / "results.xlsx")
        for path in list(root.iterdir()):
            target = out / "charts" if path.suffix == ".png" else out
            path.replace(target / path.name)
    finally:
        for path in root.iterdir():
            path.unlink()
        root.rmdir()
    return {"charts": len(groups), "curves": curves, "overviews": len(groups) - curves}
