"""Entry point. Use -h or <command> -h to see the stable batch interface."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["OMP_NUM_THREADS"] = "1"
from locator import intake, library, pipeline


def episode_set(value):
    numbers = set()
    try:
        for part in value.replace("，", ",").split(","):
            lo, sep, hi = part.strip().partition("-")
            start = int(lo)
            end = int(hi) if sep else start
            if not 1 <= start <= end <= 2000:
                raise ValueError()
            numbers.update(range(start, end + 1))
    except ValueError:
        raise argparse.ArgumentTypeError("集号范围应为 1,3-8 形式，限 1 至 2000") from None
    return numbers


def path(value):
    return Path(value).expanduser().resolve()


def storage_root():
    config = Path(__file__).resolve().parents[1]
    pointer = config / "project-root.txt"
    if pointer.is_file():
        root = Path(pointer.read_text(encoding="utf-8-sig").strip())
        if not root.is_absolute() or not root.is_dir():
            raise ValueError("共享项目根目录不可用，请检查 project-root.txt")
        return root.resolve()
    if config.parent.name == "skills" and config.parent.parent.name == ".agents":
        return config.parents[2]
    return config


def parser():
    p = argparse.ArgumentParser(description="短剧定位与引用统计")
    cmds = p.add_subparsers(dest="cmd", required=True)
    cmds.add_parser("yc-status", help="仅检查个人 YC 配置状态，不联网")
    cmds.add_parser("yc-setup", help="在本机输入并保存个人 YC 只读连接")
    cmds.add_parser("yc-forget", help="清除系统凭据管理器中的 YC 配置")
    for name, what in [
        ("plan", "离线检查输入"),
        ("probe", "限制读取文件头，或实际提取指纹"),
        ("sources", "按剧核对目录并建立原片指纹，不读取素材媒体"),
        ("run", "批量匹配并导出"),
        ("resume", "更新目录，重试未完成项"),
        ("report", "使用已有 results.json 离线重绘"),
    ]:
        c = cmds.add_parser(name, help=what, description=what)
        if name in {"resume", "report"}:
            c.add_argument("--job", type=path, required=True, help="已有批次目录")
        else:
            c.add_argument("--input", type=path, required=True, help="素材表 .csv/.tsv/.xlsx")
            c.add_argument("--out", type=path, help="输出目录，默认 runs 下新批次")
        if name in {"run", "resume", "report"}:
            c.add_argument("--bin-sec", type=int, help="每个统计区间的秒数，默认 10")
        if name in {"run", "resume", "sources"}:
            c.add_argument("--index", type=path, help="导入此前的 reference.dli 分集指纹库")
            c.add_argument(
                "--export-index",
                action="store_true",
                help="显式另存本批次的可携带 reference.dli，默认只更新共享库",
            )
            c.add_argument("--yc", action="store_true", help="用个人 YC 只读连接查找缺集，首次可运行 yc-setup")
            c.add_argument(
                "--yc-plaintext",
                action="store_true",
                help="仅本次允许 YC 普通 MySQL 明文传输，需与 --yc 一起使用",
            )
            c.add_argument("--partners", action="store_true", help="读取所选备用剧页的公开分集")
            c.add_argument("--recovery", type=path, help="历史缓存映射 CSV")
            c.add_argument("--recovery-root", type=path, help="可信历史缓存的根目录")
            c.add_argument("--acquire-episodes", type=episode_set, help="只为指定集号补源，如 1,3-8")
            c.add_argument(
                "--sample", action="store_true", help="每剧每来源只抽首个候选，保留已索引分集"
            )
            connectivity = c.add_mutually_exclusive_group()
            connectivity.add_argument(
                "--offline", action="store_true", default=None, help="仅访问指纹缓存和本地素材，不联网"
            )
            connectivity.add_argument(
                "--online",
                action="store_false",
                dest="offline",
                default=None,
                help="恢复联网，例如给离线批次补源",
            )
            c.add_argument(
                "--norta-root", type=path, help="按需调用已核实的本地 norta-drama-downloader 根目录"
            )
            c.add_argument("--norta-limit", type=int, help="每剧本轮最多补查几集，默认 1，0 为全部缺集")
            c.add_argument("--norta-episodes", type=episode_set, help="只补查指定集号，如 1,3-8")
            c.add_argument("--norta-timeout", type=int, help="外部程序单集超时秒数，默认 240")
            if name != "sources":
                c.add_argument(
                    "--prefetch",
                    action="store_true",
                    default=None,
                    help="缺少分集时仍提取素材指纹，供下次补源复用",
                )
                c.add_argument(
                    "--posters",
                    action="store_true",
                    default=None,
                    help="尝试用分集封面提供复核线索，单独导出",
                )
            c.add_argument(
                "--library", type=path, help="已有可信原片库，可按剧名/集号或验证侧文件自动配对"
            )
            c.add_argument("--sources", type=path, help="原剧页或按集提供的本地文件、HTTP(S) 媒体清单")
            c.add_argument(
                "--no-discovery", action="store_true", default=None, help="只用清单，不检索官方目录"
            )
        if name in {"probe", "run", "resume", "sources"}:
            c.add_argument(
                "--cache", type=path, help="共享库及素材缓存，默认 <项目根目录>/.cache/drama-locator"
            )
            c.add_argument(
                "--allow-local", action="store_true", default=None, help="允许可信素材表引用本地文件"
            )
            c.add_argument("--refresh", action="store_true", help="重提指纹和重算匹配")
            c.add_argument("--workers", type=int, choices=range(1, 9), help="并发数，默认 3")
        if name == "probe":
            c.add_argument("--per-show", type=int, default=0, help="各剧取前 N 条，0 为全部")
            c.add_argument(
                "--extract", action="store_true", help="完整读取样本并提取指纹，默认只读文件头"
            )
    return p


def execute(a):
    if getattr(a, "bin_sec", None) is not None and not 1 <= a.bin_sec <= 3600:
        raise ValueError("统计区间应在 1 到 3600 秒之间")
    if getattr(a, "per_show", 0) < 0:
        raise ValueError("每剧样本数须非负")
    if a.cmd == "report":
        a.out = a.job
        sec = a.bin_sec or pipeline.read(a.job / "summary.json")["bin_sec"]
        return pipeline.render(pipeline.read(a.job / "results.json"), a.out, sec)
    a.legacy_index = None
    if a.cmd == "resume":
        previous = pipeline.read(a.job / "job.json")
        if previous.get("storage") != "shared-v1" and not a.refresh:
            legacy = a.job / "reference.dli"
            if legacy.is_file():
                a.legacy_index = legacy
            old = previous.get("index")
            if not a.index and old and Path(old).is_file():
                a.index = path(old)
        if previous.get("mode") == "sources":
            a.cmd = "sources"
        a.input = path(previous["input"])
        a.out = a.job
        for name in [
            "bin_sec",
            "workers",
            "allow_local",
            "no_discovery",
            "cache",
            "sources",
            "library",
            "offline",
            "prefetch",
            "posters",
        ]:
            if getattr(a, name) is None:
                val = previous.get(name)
                if name in {"cache", "sources", "library"}:
                    val = path(val) if val else None
                setattr(a, name, val)
    groups, total = intake.ingest(a.input)
    if a.out is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        a.out = a.input.parent / "runs" / (stamp + "-" + a.cmd)
    a.out.mkdir(exist_ok=True, parents=True)
    if a.cmd == "plan":
        details = intake.summarize(groups, total)
        pipeline.save(a.out / "plan.json", details)
        pipeline.source_table(groups, a.out)
        return details
    a.workers = a.workers or 3
    root = storage_root()
    a.cache = a.cache or root / ".cache" / "drama-locator"
    if a.cmd == "probe":
        return pipeline.probe(a, groups)
    if a.yc_plaintext and not a.yc:
        raise ValueError("--yc-plaintext 必须与 --yc 同时显式指定")
    if bool(a.recovery) != bool(a.recovery_root):
        raise ValueError("--recovery 与 --recovery-root 需要同时提供")
    if a.recovery and (not a.recovery.is_file() or not a.recovery_root.is_dir()):
        raise ValueError("历史缓存映射文件或根目录不存在")
    if a.offline and (a.refresh or a.norta_root or a.yc or a.partners):
        raise ValueError("离线运行不可联网刷新或启动外部取源程序")
    if a.yc_plaintext:
        print("本次 YC 使用普通 MySQL，查询与返回信息未经 TLS 加密", file=sys.stderr)
    if not a.norta_root and any(
        v is not None for v in [a.norta_limit, a.norta_episodes, a.norta_timeout]
    ):
        raise ValueError("请用 --norta-root 明确指定可信的下载技能目录")
    if a.norta_timeout is not None and not 1 <= a.norta_timeout <= 3600:
        raise ValueError("取源超时应为 1 至 3600 秒")
    if a.index and a.index == a.out / "reference.dli":
        raise ValueError("请把输入指纹库放在本批次目录外，以免覆盖")
    a.bin_sec = getattr(a, "bin_sec", None) or 10
    default = root / "sources" / "catalog.csv"
    if not a.sources and default.is_file() and not a.no_discovery:
        a.sources = default
    a.bundled = None
    bundled = default.with_name("index.dli")
    if (
        not a.index
        and not a.refresh
        and not a.no_discovery
        and bundled.is_file()
        and a.cache == root / ".cache" / "drama-locator"
    ):
        a.bundled = bundled
    if (
        a.sources
        and a.sources.parent == a.out
        and a.sources.name.lower() in {"source-check.xlsx", "source-check.csv", "results.xlsx"}
    ):
        raise ValueError("来源表会被本批结果覆盖。请先将编辑后的清单另存到批次目录之外。")
    explicit = intake.references(groups, a.sources)
    library.include(a.library, groups, explicit)
    if a.cmd in {"run", "sources"} and not getattr(a, "job", None) and (a.out / "job.json").exists():
        raise ValueError("该目录已有任务，请使用 resume 或指定新的 --out")
    return pipeline.process_job(a, groups, total, explicit)


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    a = parser().parse_args()
    started = time.monotonic()
    try:
        if a.cmd.startswith("yc-"):
            from locator.yc_credentials import manage

            print(json.dumps(manage(a.cmd), ensure_ascii=False))
            return 0
        summary = execute(a)
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)[:400]}, ensure_ascii=False), file=sys.stderr)
        return 2
    summary.update(out=str(a.out), elapsed=round(time.monotonic() - started, 2))
    if len(summary.get("shows", [])) > 12:
        summary["shows"] = summary["shows"][:12]
        summary["truncated"] = True
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
