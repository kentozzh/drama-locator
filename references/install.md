# 安装短剧片段定位技能

新建 `drama-locator` 目录并将公开版 ZIP 解压到该目录。把这个目录放进个人技能目录（例如 `~/.agents/skills/`）或项目的 `.agents/skills/`。确保 `drama-locator/SKILL.md` 可读，避免重复嵌套。重新加载技能或开启新对话。

在解压的 `drama-locator` 目录打开终端。准备 Python 3.10 或更新版本，把 ffmpeg 和 ffprobe 加入 PATH。Windows PowerShell 可运行

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\run.ps1 --help
.\run.ps1 yc-status
```

若 PowerShell 不允许执行脚本，用 `.\.venv\Scripts\python.exe -X utf8 .\scripts\run.py` 替代 `.\run.ps1`。macOS 或 Linux 可运行

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python scripts/run.py --help
.venv/bin/python scripts/run.py yc-status
```

首次调用 `$drama-locator` 时，按 Agent 提示在本机运行 `yc-setup` 或跳过 YC。详情见 [YC 只读连接](acquisition.md)。复制 `assets/input.xlsx` 到工作目录，填入剧名和链接后交给 Agent。离线预检可运行 `plan --input <表格路径>`。

包内不含业务表、原片、来源清单、指纹缓存或外部下载器。已有可信来源表和指纹库可通过 `--sources` 和 `--index` 指定。项目安装共用项目根目录，独立解压默认使用技能目录。个人安装如需单独指定共享数据目录，可在技能目录创建仅一行的 `project-root.txt`，填写已存在的可写目录绝对路径。迁移时只分享原始发行包。
