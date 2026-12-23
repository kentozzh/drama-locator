"""Bounded temporary media, link checks and restartable, pickle-free fingerprints."""

from __future__ import annotations

import hashlib
import ipaddress
import os
import socket
import subprocess
import sys
import time
import uuid
import zipfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import numpy as np

from . import engine, hls, transport
from .intake import digest, fb_id, norm

MAX_BYTES = 512 * 1024 * 1024


def remote(s):
    return s.startswith(("https://", "http://"))


def check_url(url):
    p = urlsplit(url)
    if p.scheme not in {"http", "https"} or not p.hostname or p.username or p.password:
        raise ValueError("需要公开 HTTP(S) 媒体地址")
    if p.port not in {None, 80, 443}:
        raise ValueError("媒体端口不受支持")
    ips = socket.getaddrinfo(p.hostname, p.port or 443, type=socket.SOCK_STREAM)
    if not ips or any(not ipaddress.ip_address(r[4][0]).is_global for r in ips):
        raise ValueError("跳过非公网地址")


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if req.full_url.startswith("https://") and not newurl.startswith("https://"):
            raise ValueError("媒体地址不允许降级到 HTTP")
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def stream(url, probe=False):
    check_url(url)
    headers = {
        "User-Agent": "DramaLocator/1.0",
        "Accept-Encoding": "identity",
    }
    if probe:
        headers["Range"] = "bytes=0-63"
    return build_opener(SafeRedirect()).open(Request(url, headers=headers), timeout=25)


def fetch(url, dest=None):
    with stream(url, probe=dest is None) as res:
        kind = res.headers.get_content_type()
        first = res.read(64)
        if first.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"#EXTM3U"):
            if dest is None:
                return {"http": res.status, "media_type": "hls", "bytes_read": len(first), "mp4": False}
            return {
                "hls_duration": hls.download(
                    url, dest, max_bytes=MAX_BYTES, first=(first + res.read(hls.MAX_LIST), res.geturl())
                )
            }
        if kind.startswith("text/") or "json" in kind or "mpegurl" in kind:
            raise ValueError("返回网页或错误响应，需可直接读取的媒体文件")
        if not first or first.lstrip().lower().startswith((b"<", b"{")):
            raise ValueError("无可解码媒体")
        if dest is None:
            return {
                "http": res.status,
                "media_type": kind,
                "bytes_read": len(first),
                "mp4": first[4:8] in {b"ftyp", b"moov", b"mdat"},
            }
        claimed = int(res.headers.get("Content-Length", 0))
        if claimed > MAX_BYTES:
            raise ValueError("单文件超过 512 MiB，请按集拆分")
        length = len(first)
        with dest.open("wb") as fp:
            fp.write(first)
            while data := res.read(256 * 1024):
                length += len(data)
                if length > MAX_BYTES:
                    raise ValueError("单文件超过 512 MiB")
                fp.write(data)
        if claimed and length != claimed:
            raise OSError("媒体传输不完整")
        return length


def describe(exc):
    if isinstance(exc, HTTPError):
        return f"媒体端 HTTP {exc.code}"
    if isinstance(exc, subprocess.TimeoutExpired):
        return "媒体解码或链接解析超时"
    if isinstance(exc, FileNotFoundError):
        return "本地文件不存在或 FFmpeg 未安装"
    if isinstance(exc, OSError):
        return f"媒体读写失败（{type(exc).__name__}）"
    if isinstance(exc, ValueError) and not str(exc).startswith(("ffmpeg", "ffprobe")):
        return str(exc)[:120] if "://" not in str(exc) else "无效媒体地址"
    return f"提取或匹配失败（{type(exc).__name__}）"


def facebook(post):
    """Resolve one public post to a progressive video. Do not import browser credentials."""
    hostname = (urlsplit(post).hostname or "").lower()
    if not (hostname in {"facebook.com", "fb.watch"} or hostname.endswith(".facebook.com")):
        raise ValueError("需要 Facebook 原帖或直接素材地址")
    check_url(post)
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--ignore-config",
        "--no-playlist",
        "--no-cache-dir",
        "--no-warnings",
        "--socket-timeout",
        "15",
        "--retries",
        "1",
        "-f",
        "best[protocol=https][height<=720]/best[protocol=https]",
        "--get-url",
        "--",
        post,
    ]
    p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=65, check=False)
    if p.returncode or not p.stdout.strip():
        raise ValueError("无法读取此 Facebook 帖子，请补充授权素材直链")
    return p.stdout.decode("utf-8").strip().splitlines()[0]


def signature(location, local=False):
    if not remote(location):
        if not local:
            raise ValueError("本地素材需显式允许并使用可信文件")
        p = Path(location).resolve(strict=True)
        if not p.is_file():
            raise ValueError("不是媒体文件")
        location = f"{p}:{p.stat().st_size}:{p.stat().st_mtime_ns}"
        if p.suffix.lower() in (".m3u8", ".m3u"):
            parts, duration = hls.local_parts(p)
            location += str(duration) + "|".join(
                f"{f.name}:{f.stat().st_size}:{f.stat().st_mtime_ns}" for f in parts
            )
    return digest(engine.VERSION + "|" + location)


def post_alias(cache, title, post):
    """A paired FB post and direct clip may be reused when a later export only contains the post."""
    ident = fb_id(post or "")
    if not ident or not title or title == "缺少剧名":
        return None
    key = digest(engine.VERSION + "|post|" + norm(title) + "|" + ident)
    return Path(cache) / "posts" / (key + ".ref")


def post_features(cache, alias):
    if alias is not None:
        try:
            if alias.is_file() and alias.stat().st_size == 64:
                sig = alias.read_text(encoding="ascii")
                features = cached_features(cache, sig)
                if features is not None:
                    return sig, features
        except (OSError, UnicodeError):
            pass
    return None, None


def remember_post(alias, sig):
    if alias is None:
        return
    pending = alias.with_name(uuid.uuid4().hex + ".part")
    try:
        if alias.is_file() and alias.stat().st_size == 64 and alias.read_bytes() == sig.encode("ascii"):
            return
        alias.parent.mkdir(parents=True, exist_ok=True)
        pending.write_text(sig, encoding="ascii")
        pending.replace(alias)
    except OSError:
        # A read-only alias directory must not invalidate a usable query fingerprint.
        pass
    finally:
        if pending.is_file():
            pending.unlink(missing_ok=True)


def reference_key(cache, key):
    """Reference URL/path aliases hold only the digest, never a second array."""
    if len(key) == 64 and all(c in "0123456789abcdef" for c in key):
        try:
            alias = Path(cache) / "references" / (key + ".ref")
            if alias.stat().st_size == 64:
                dest = alias.read_text(encoding="ascii")
                if len(dest) == 64 and all(c in "0123456789abcdef" for c in dest):
                    return dest
        except (OSError, UnicodeError):
            pass
    return key


def cached_features(cache, key):
    if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        return None
    try:
        path = Path(cache) / (key + ".npz")
        if not path.is_file():
            path = Path(cache) / (reference_key(cache, key) + ".npz")
        with np.load(path, allow_pickle=False) as z:
            data = {k: z[k] for k in ("duration", "audio", "video")}
        duration = data["duration"]
        if duration.shape != (1,) or not 0 < float(duration[0]) <= 21600:
            return None
        frames = int(np.ceil(duration[0] * engine.FPS))
        if data["audio"].shape != (frames, 32) or data["video"].shape != (frames, 100):
            return None
        return data
    except (OSError, ValueError, TypeError, KeyError, EOFError, zipfile.BadZipFile):
        return None


def content_hash(source):
    sha = hashlib.sha256()
    with source.open("rb") as media_file:
        for block in iter(lambda: media_file.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def features(cache, location, *, post=False, local=False, refresh=False, offline=False, proof=None):
    key = signature(location, local)
    cache = Path(cache)
    cache.mkdir(exist_ok=True, parents=True)
    resolved = reference_key(cache, key) if proof is not None else key
    target = cache / (resolved + ".npz")
    if target.exists() and not refresh:
        data = cached_features(cache, resolved)
        if data is not None and resolved != key:
            from . import bank

            if bank._digest(bank._fingerprint(data)) != resolved:
                data = None
        if data is not None:
            if proof is not None:
                with np.load(target, allow_pickle=False) as z:
                    if "media_digest" in z and "media_bytes" in z:
                        proof.update(
                            sha256=z["media_digest"].tobytes().hex(), bytes=int(z["media_bytes"][0])
                        )
            return data, True
    if offline and remote(location):
        raise ValueError("离线模式未找到该媒体的指纹")
    tmp = cache / (uuid.uuid4().hex + ".mp4")
    pending = tmp.with_suffix(".npz")
    transfer = None
    try:
        if remote(location):
            url = facebook(location) if post else location

            def receive():
                tmp.unlink(missing_ok=True)
                return fetch(url, tmp)

            transfer = transport.retry(receive)
            source = tmp
        else:
            source = Path(location)
            if source.suffix.lower() in (".m3u8", ".m3u"):
                transfer = {"hls_duration": hls.local_copy(source, tmp, MAX_BYTES)}
                source = tmp
        if proof is not None:
            proof.update(sha256=content_hash(source), bytes=source.stat().st_size)
        values = (
            engine.extract(str(source), strict=True)
            if proof is not None
            else engine.extract(str(source))
        )
        if isinstance(transfer, dict) and "hls_duration" in transfer:
            expected = transfer["hls_duration"]
            if abs(float(values["duration"][0]) - expected) > max(1, expected * 0.015):
                raise ValueError("HLS 片段解码时长与清单不符")
            if not values["video"].any() or not values["audio"].any():
                raise ValueError("HLS 缺少有效视频或音频")
        meta = (
            {}
            if proof is None
            else dict(
                media_digest=np.frombuffer(bytes.fromhex(proof["sha256"]), dtype=np.uint8),
                media_bytes=np.array([proof["bytes"]], dtype=np.int64),
            )
        )
        if proof is not None:
            from . import bank

            digest_key = bank._digest(bank._fingerprint(values))
            target = cache / (digest_key + ".npz")
            old = cached_features(cache, digest_key)
            if old is None or bank._digest(bank._fingerprint(old)) != digest_key:
                np.savez_compressed(pending, **values, **meta)
                os.replace(pending, target)
            remember_post(cache / "references" / (key + ".ref"), digest_key)
        else:
            np.savez_compressed(pending, **values, **meta)
            os.replace(pending, target)
        return values, False
    finally:
        tmp.unlink(missing_ok=True)
        pending.unlink(missing_ok=True)


def inspect_video(v, cache=None, allow_local=False, refresh=False):
    start = time.perf_counter()
    result = {"id": v["id"], "rows": v["rows"]}
    try:
        if not cache:
            result.update(fetch(v["media"] or facebook(v["url"])))
        else:
            f, hit = features(
                cache, v["media"] or v["url"], post=not v["media"], local=allow_local, refresh=refresh
            )
            result.update(
                duration=float(f["duration"][0]),
                cached=hit,
                audio=bool(f["audio"].any()),
                video=bool(f["video"].any()),
            )
        result["ok"] = True
    except Exception as exc:
        result.update(ok=False, reason=describe(exc))
    result["seconds"] = round(time.perf_counter() - start, 3)
    return result
