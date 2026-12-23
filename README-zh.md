# 短剧片段定位 Skill

[English](README.md) · [下载 Skill 安装包](https://github.com/kentozzh/drama-locator/releases/latest/download/drama-locator.zip)

一条混剪可能跨过几集。给出素材表和同版本的分集原片，drama-locator 会把每段剪辑对应的集数、起止时间和待复核项写入 Excel，并按剧生成引用曲线。

## 产品功能

- 读取 CSV、TSV 或 XLSX，按剧目版本去重，保留原表行号。
- 比对声音和画面，按素材播放顺序列出跨集、跳剪片段。相同原片的指纹可重复使用。
- 分开显示已确认、部分确认和仅有候选的素材。引用曲线只统计已确认的片段。

## 适用人群

剪辑人员可以按时间码回看原片。内容分析人员可以查看哪段剧情被多条素材使用，并从待处理清单开始复核。

## 快速开始

将 [ZIP](https://github.com/kentozzh/drama-locator/releases/latest/download/drama-locator.zip) 导入支持本地命令的 Skill 平台，或把它解压到新建的 `drama-locator` 目录。以下命令在含有 `SKILL.md` 的新目录中运行。准备 Python 3.10+、FFmpeg 和 ffprobe。其他系统参见[安装说明](references/install.md)。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
@('剧名,素材视频地址','Demo,https://example.org/clip.mp4','Demo,https://example.org/clip.mp4') | Set-Content clips.csv -Encoding utf8
.\.venv\Scripts\python.exe -X utf8 scripts/run.py plan --input clips.csv --out runs/demo
```

预检只读取表格，不访问示例网址。两行相同的素材会得到 `rows: 2`、`dramas: 1` 和 `unique_pairs: 1`。在 `runs/demo/plan.json` 查看结果。

实际使用时复制 [Excel 空模板](assets/input.xlsx)，填写剧名和授权素材链接。准备同版本分集或可信指纹库，按[来源清单说明](references/contracts.md)指定片源。

> 请用 $drama-locator 分析这份表格，按播放顺序列出素材对应的集数和起止时间，并把需要复核的行单独列出。

## 完整示例

**一条 18 秒的素材，为什么有两条定位明细？** 在仓库源码根目录安装上述依赖后运行以下命令。示例会在独立目录生成两段测试视频，拼接成一条跨集素材并离线比对。

```powershell
.\.venv\Scripts\python.exe -X utf8 tests/demo.py
```

打开终端打印的 `results.xlsx`，查看「定位明细」。在本地验证中，程序确认了同一条素材的两个片段。

| 素材时间 | 原片集数 | 集内时间 |
| --- | --- | --- |
| 00:00–00:06 | 第 1 集 | 00:08–00:14 |
| 00:06–00:18 | 第 2 集 | 00:00–00:12 |

同目录的 `charts.zip` 包含一张引用曲线。实际素材的剪辑、转码和音轨差异会影响定位结果。

## 交付内容

安装包包含 [Skill 说明](SKILL.md)、平台配置、空模板、Python 脚本、PowerShell 入口和[片源配置](references/acquisition.md)。示例和离线测试随仓库源码提供。在 Python 3.11+ 环境中运行测试。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -q
```

## 使用要求与限制

- 仅处理有权使用的素材和分集。表格中的剧名、版本及可用原片范围会影响匹配结果。变速、大幅裁切、重复镜头和缺集需要人工复核。
- 本地比对可使用 `--offline`。仅对可信表格启用 `--allow-local`。可选的 YC 数据源需要自行配置只读连接与表名。安装包不含业务数据、登录信息、片源清单或指纹库。
- 每个时间格内同一条素材只计一次，跨格合并需重新去重。曲线反映引用次数，不能直接推断播放表现。

## 许可与支持

此版本未附许可文件。确认使用授权或反馈问题请通过 [GitHub Issues](https://github.com/kentozzh/drama-locator/issues) 联系维护者。提交前请移除素材、剧名、签名链接、账号和本机路径。
