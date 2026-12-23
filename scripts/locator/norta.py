"""Optional bridge to the trusted local Norta CLI. Use only its public fetch-title command."""

from __future__ import annotations

import hashlib
import html
import json
import math
import os
import re
import shutil
import signal
import subprocess
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import numpy as np

from . import catalog, engine, intake, media

ADAPTERS = {
    "narto",
    "hotplot",
    "watchdrama",
    "dramakizz",
    "vdrama_fans",
    "dramaexpress",
    "onshort",
    "v_drama_net",
    "qlax",
}
STATUS = {
    "restricted": "受限",
    "identity_mismatch": "剧目或版本不符",
    "validation_failed": "媒体未通过验证",
    "browser_required": "需浏览器",
    "unavailable": "不可读取",
    "not_found": "无同名剧目",
}
PROVIDERS = {
    "flickreels": "FlickReels",
    "dramabox": "DramaBox",
    "stardusttv": "StarDustTV",
    "netshort": "NetShort",
    "shortmax": "ShortMax",
    "yourchanneldrama": "YourChannel",
}


def _provider(label):
    return PROVIDERS.get(catalog._norm(label or ""), label or "")


class Rejected(Exception):
    """Only explicitly sanitized reasons are eligible to appear in reports."""


@contextmanager
def _temporary(store):
    # On managed Windows, tempfile's explicit owner-only ACL can exclude the sandbox.
    # Inherit the project cache's Windows ACL; keep owner-only permissions on POSIX.
    path = store / ("tmp-" + uuid4().hex)
    path.mkdir(mode=0o755 if os.name == "nt" else 0o700)
    try:
        yield path
    finally:
        shutil.rmtree(path)


def _environment(tmp):
    # No inherited browser profile, personal home directory, cookies, proxies or app secrets.
    env = {
        k: os.environ[k]
        for k in (
            "PATH",
            "PATHEXT",
            "SystemRoot",
            "WINDIR",
            "SYSTEMDRIVE",
            "COMSPEC",
            "ProgramFiles",
            "ProgramFiles(x86)",
            "LANG",
            "LC_ALL",
        )
        if k in os.environ
    }
    for key in ("TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        env[key] = str(tmp)
    env["NORTA_STATE_FILE"] = str(tmp / "state.json")
    return env


def _invoke(command, tmp, timeout):
    """Use a separate process group so a timed-out browser cannot keep writing the temporary episode."""
    windows = os.name == "nt"
    log = tmp / "result.json"
    with (
        log.open("xb") as output,
        subprocess.Popen(
            command,
            cwd=tmp,
            env=_environment(tmp),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.DEVNULL,
            start_new_session=not windows,
            creationflags=subprocess.CREATE_NO_WINDOW if windows else 0,
        ) as proc,
    ):
        try:
            code = proc.wait(timeout=timeout)
        finally:
            if proc.poll() is None:
                try:
                    if windows:
                        tool = Path(os.environ["SystemRoot"]) / "System32/taskkill.exe"
                        subprocess.run(
                            [str(tool), "/T", "/F", "/PID", str(proc.pid)],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=10,
                            check=False,
                            creationflags=subprocess.CREATE_NO_WINDOW,
                        )
                    else:
                        os.killpg(proc.pid, signal.SIGKILL)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                finally:
                    proc.kill()
    return code, _json(log)


def _result(code, doc, ep, audit):
    statuses = set()
    for row in doc.get("failed_attempts") or []:
        if not isinstance(row, dict):
            continue
        source = row.get("source")
        stage = row.get("stage")
        status = row.get("status")
        statuses.add(status)
        audit.append(
            dict(
                ep=ep,
                source=source if source in ADAPTERS else "unknown",
                stage=stage if stage in {"discovery", "resolve_download_validate"} else "other",
                status=status if status in STATUS else "other",
            )
        )
    if code or doc.get("status") != "ok":
        reason = "、".join(v for k, v in STATUS.items() if k in statuses)
        raise Rejected(reason or "取源程序未返回可用分集")
    return doc.get("result")


def _json(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 512 * 1024:
        raise Rejected("缺少有效的验证记录")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise Rejected("验证记录格式异常")
    return data


def _proof(output, result, g, ep, expected):
    """Link the exact output, its evidence sidecar and the CLI response before decoding."""
    proof = _json(output.with_suffix(".mp4.evidence.json"))
    if (
        result != proof
        or proof.get("status") != "validated"
        or proof.get("validation") != "full video-and-audio decode passed"
        or proof.get("reused_existing_file") is not False
        or proof.get("adapter") not in ADAPTERS
        or not proof.get("source_page")
        or not proof.get("identity_basis")
        or not proof.get("validated_at")
    ):
        raise Rejected("未通过音画完整解码或缺少分集依据")
    title = catalog._norm(str(proof.get("title") or ""))
    platform = catalog._norm(_provider(g.get("platform")))
    provider = catalog._norm(_provider(str(proof.get("provider") or "")))
    if (
        not title
        or title != catalog._norm(g["title"])
        or type(proof.get("episode")) is not int
        or proof["episode"] != ep
        or type(proof.get("total_episodes")) is not int
        or proof["total_episodes"] != expected
        or (platform and provider and platform != provider)
    ):
        raise Rejected("剧名、剧场、集号或总集数不符")
    if (
        output.is_symlink()
        or not output.is_file()
        or proof.get("output") != str(output)
        or not 0 < output.stat().st_size <= media.MAX_BYTES
        or proof.get("bytes") != output.stat().st_size
    ):
        raise Rejected("文件与分集凭证不符或超出大小限制")
    return proof


def _duration(features, e, seconds):
    actual = float(features["duration"][0])
    expected = float(e.get("duration") or 0)
    if (
        not 12 <= actual <= 21600
        or not 12 <= seconds <= 21600
        or abs(actual - seconds) > 1.0
        or (expected and abs(actual - expected) > max(2, 0.03 * expected))
        or not features["audio"].any()
        or not features["video"].any()
    ):
        raise Rejected("音画缺失、疑似预告或分集时长不符")
    return actual


class Router:
    """Opt in through CLI only. Never construct this from an input spreadsheet or job file."""

    def __init__(self, root, cache, limit=1, timeout=240, refresh=False):
        if not root or not 0 <= limit <= 2000 or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Norta 需配置可信目录、非负的每剧上限和正超时")
        root = Path(root).resolve()
        router = root / "scripts/source_router.py"
        python = root / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")
        manifest = root / "SKILL.md"
        if (
            str(root).startswith(("//", "\\\\"))
            or not router.is_file()
            or not router.resolve().is_relative_to(root)
            or not manifest.is_file()
            or not manifest.resolve().is_relative_to(root)
            or not re.search(
                r"^name:\s*norta-drama-downloader\s*$",
                manifest.read_text(encoding="utf-8-sig")[:512],
                re.M,
            )
            or not python.is_file()
        ):
            raise ValueError("需要可信的 norta-drama-downloader 技能根目录及其本地 .venv")
        self.command = [str(python), "-E", "-s", "-B", "-X", "utf8", str(router), "fetch-title"]
        self.limit = limit
        self.timeout = timeout
        self.refresh = refresh
        self.cache = Path(cache).resolve()
        self.store = self.cache / "norta"
        self.store.mkdir(parents=True, exist_ok=True)

    def _record(self, g, expected, ep):
        fields = [g.get(name) or "" for name in ("title", "platform", "external_id", "version")]
        identity = [1, engine.VERSION, *fields, expected, ep]
        return self.store / (intake.digest(json.dumps(identity, ensure_ascii=False)) + ".json")

    def _reuse(self, path, e):
        if self.refresh or not path.is_file():
            return False
        try:
            doc = _json(path)
            features = media.cached_features(self.cache, doc["key"])
            if features is None or doc["adapter"] not in ADAPTERS:
                return False
            duration = _duration(features, e, float(doc["duration"]))
        except (Rejected, OSError, ValueError, TypeError, KeyError, OverflowError):
            return False
        e.update(
            cache_key=doc["key"], duration=duration, provider="Norta / " + doc["adapter"], reason=""
        )
        return True

    def _fetch(self, g, e, expected, record, audit):
        with _temporary(self.store) as tmp:
            output = tmp / "episode.mp4"
            cmd = [
                *self.command,
                "--title=" + g["title"],
                "--episode",
                str(e["ep"]),
                "--expected-episodes",
                str(expected),
                "--browser-timeout",
                "10",
                "--out",
                str(output),
            ]
            if g.get("platform"):
                cmd.append("--provider=" + _provider(g["platform"]))
            result = _result(*_invoke(cmd, tmp, self.timeout), e["ep"], audit)
            proof = _proof(output, result, g, e["ep"], expected)
            features = engine.extract(str(output))
            duration = _duration(features, e, float(proof.get("duration_seconds") or 0))
            # Address by actual extracted content. Refreshing changed media invalidates match checkpoints.
            digest = hashlib.sha256(engine.VERSION.encode())
            for k in ("duration", "audio", "video"):
                digest.update(features[k].tobytes())
            key = digest.hexdigest()
            pending = tmp / "features.npz"
            np.savez_compressed(pending, **features)
            pending.replace(self.cache / (key + ".npz"))
            meta = dict(key=key, adapter=proof["adapter"], duration=duration)
            info = tmp / "record.json"
            info.write_text(json.dumps(meta, allow_nan=False), encoding="utf-8")
            info.replace(record)
        e.update(cache_key=key, duration=duration, provider="Norta / " + proof["adapter"], reason="")

    def supplement(self, g, info, *, numbers=None):
        """Reuse all existing verified entries. Apply episode selection only to new requests."""
        stats = dict(attempted=0, added=0, reused=0, failed=0, deferred=0, errors=[], attempts=[])
        expected = info.get("expected") or g.get("expected") or 0
        if type(expected) is not int or not 1 <= expected <= 2000:
            stats["skip_reason"] = "Norta · 缺少可靠的总集数"
            return stats
        title = g.get("title") or ""
        candidates = []
        for e in info.get("episodes", []):
            ep = e.get("ep")
            if e.get("url") or e.get("cache_key") or type(ep) is not int or not 1 <= ep <= expected:
                continue
            record = self._record(g, expected, ep)
            if self._reuse(record, e):
                stats["reused"] += 1
                info["manual"] = True
            elif numbers is None or ep in numbers:
                candidates.append((e, record))
        # Norta strips every non-ASCII letter/digit when searching. An empty key
        # would match unrelated CJK titles. Keep using any verified cache above.
        if candidates and not re.search("[a-z0-9]", html.unescape(title).lower()):
            reason = "Norta · 剧名不含可检索的英文字母或数字，已跳过联网，需补充分集来源"
            stats.update(skip_reason=reason, deferred=len(candidates))
            info["manual"] = True
            for e, _ in candidates:
                e["reason"] = reason
            return stats
        for e, record in candidates:
            if self.limit and stats["attempted"] >= self.limit:
                break
            info["manual"] = True
            stats["attempted"] += 1
            try:
                self._fetch(g, e, expected, record, stats["attempts"])
            except Rejected as exc:
                reason = str(exc)
            except subprocess.TimeoutExpired:
                reason = "本集取源超时"
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                OverflowError,
                subprocess.SubprocessError,
            ):
                reason = "取源程序或分集校验出错"
            else:
                stats["added"] += 1
                continue
            e["reason"] = "Norta · " + reason
            stats["errors"].append({"ep": e["ep"], "reason": e["reason"]})
            stats["failed"] += 1
            break  # Never hammer the rest of a series when no source can validate the current episode.
        stats["deferred"] = len(candidates) - stats["attempted"]
        return stats
