"""Read finite, clear HLS from public HTTP(S) only. FFmpeg never sees a network URL."""

from __future__ import annotations

import math
import re
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from . import transport

MAX_LIST = 1_048_576
MAX_PART = 48 * 1024**2
MAX_PARTS = 500


def _uri(base, raw):
    url = urljoin(base, raw)
    p = urlsplit(url)
    if p.scheme not in {"http", "https"} or p.username is not None or not p.hostname:
        raise ValueError("无效的 HLS 远程地址")
    if urlsplit(base).scheme == "https" and p.scheme != "https":
        raise ValueError("不接受 HTTPS 降级")
    return url


def parse(data, base):
    """Return a child playlist or a complete transport-stream VOD segment list."""
    if len(data) > MAX_LIST:
        raise ValueError("HLS 播放列表过大")
    lines = [s.strip() for s in data.decode("utf-8-sig").splitlines() if s.strip()]
    if not lines or lines[0] != "#EXTM3U":
        raise ValueError("不是有效的 HLS 播放列表")
    variants = []
    segments = []
    length = 0.0
    waiting = None
    ended = False
    for line in lines[1:]:
        if line.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")):
            if line.partition(":")[2].strip() != "METHOD=NONE":
                raise ValueError("加密 HLS 需要可直接使用的授权片源")
        elif line.startswith(
            (
                "#EXT-X-BYTERANGE",
                "#EXT-X-MAP:",
                "#EXT-X-GAP",
                "#EXT-X-DISCONTINUITY",
                "#EXT-X-PART:",
                "#EXT-X-I-FRAMES-ONLY",
                "#EXT-X-SKIP:",
            )
        ):
            raise ValueError("该 HLS 分片格式暂不支持")
        elif line.startswith("#EXT-X-STREAM-INF:"):
            if waiting is not None or segments:
                raise ValueError("HLS 变体结构异常")
            d = re.search(r"(?:^|[:,])BANDWIDTH=(\d+)", line)
            waiting = (
                "variant",
                int(d[1]) if d else 10**10,
                bool(re.search(r"(?:^|[:,])AUDIO=", line)),
            )
        elif line.startswith("#EXTINF:"):
            if waiting is not None or variants or ended:
                raise ValueError("HLS 分段不完整")
            dur = float(line.split(":", 1)[1].split(",", 1)[0])
            if not math.isfinite(dur) or not 0 < dur <= 600:
                raise ValueError("HLS 分片时长无效")
            waiting = ("part", dur, False)
        elif line == "#EXT-X-ENDLIST":
            ended = True
        elif not line.startswith("#"):
            if waiting is None or ended:
                raise ValueError("HLS 存在未标识的分片")
            kind, value, separate_audio = waiting
            link = _uri(base, line)
            if kind == "variant":
                if not separate_audio:
                    variants.append((value, link))
            else:
                length += value
                segments.append(link)
            waiting = None
    if waiting is not None:
        raise ValueError("缺少 HLS 分片地址")
    if variants and not segments:
        return min(variants)[1], [], 0.0
    if not ended or not 0 < len(segments) <= MAX_PARTS or length > 21600:
        raise ValueError("需完整的 HLS 点播列表，不能使用直播或截断清单")
    return None, segments, length


def _read(url, limit):
    return transport.part(url, limit)


def local_parts(source):
    """Accept only complete local VOD with flat, unique, ordinary TS filenames."""
    path = Path(source).resolve(strict=True)
    if path.stat().st_size > MAX_LIST:
        raise ValueError("本地播放列表过大")
    raw = path.read_bytes()
    parts = []
    for line in raw.decode("utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,179}\.ts", line, re.I):
            raise ValueError("本地 HLS 仅接受同目录 TS 分片文件名")
        part = path.parent / line
        if part.is_symlink() or not part.is_file() or part.resolve().parent != path.parent:
            raise ValueError("本地分片缺失或路径不安全")
        size = part.stat().st_size
        if size < 376 or size > MAX_PART or size % 188:
            raise ValueError("本地 MPEG-TS 分片不完整")
        with part.open("rb") as f:
            if f.read(189)[::188] != b"GG":
                raise ValueError("本地分片不是 MPEG-TS")
        parts.append(part)
        if len(parts) > MAX_PARTS:
            raise ValueError("分片过多")
    child, links, length = parse(raw, "https://local.invalid/playlist.m3u8")
    if child or len(parts) != len(links) or len(set(parts)) != len(parts):
        raise ValueError("本地清单含重复分片或存在嵌套")
    return parts, length


def local_copy(path, dest, max_bytes):
    parts, seconds = local_parts(path)
    size = 0
    with dest.open("xb") as output:
        for part in parts:
            with part.open("rb") as f:
                while chunk := f.read(1024 * 1024):
                    size += len(chunk)
                    if size > max_bytes:
                        raise ValueError("单集总大小超限")
                    output.write(chunk)
    return seconds


def download(url: str, dest: Path, *, max_bytes: int, first=None):
    try:
        return _download(url, dest, max_bytes=max_bytes, first=first)
    finally:
        transport.close()


def _download(url: str, dest: Path, *, max_bytes: int, first=None):
    """Download into the caller's disposable file, always checking each nested URL."""
    data, base = first if first else _read(url, MAX_LIST)
    child, parts, duration = parse(data, base)
    if child:
        data, base = _read(child, MAX_LIST)
        child, parts, duration = parse(data, base)
        if child:
            raise ValueError("HLS 嵌套层级过深")
    size = 0
    try:
        with dest.open("xb") as target:
            for link in parts:
                part, _ = _read(link, min(MAX_PART, max_bytes - size))
                if len(part) < 376 or part[0] != 0x47 or part[188] != 0x47 or len(part) % 188:
                    raise ValueError("不是完整的 MPEG-TS 分片")
                size += len(part)
                if size > max_bytes:
                    raise ValueError("HLS 文件过大")
                target.write(part)
    except FileExistsError:
        raise
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    return duration
