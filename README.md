# Drama Locator Skill

[简体中文](README-zh.md) · [Download the Skill ZIP](https://github.com/kentozzh/drama-locator/releases/latest/download/drama-locator.zip)

Trace a short edit back to the episodes it came from. Given a clip list and matching source episodes, Drama Locator exports an Excel workbook with timestamps, a review queue and a reference chart for each series.

## What it does

- Reads CSV, TSV and XLSX files, deduplicates clips per series version and retains source row numbers.
- Matches audio and visual fingerprints in playback order, including cuts between episodes. Reuses fingerprints for later batches.
- Separates confirmed, partial and candidate matches. Only confirmed segments contribute to the charts.

## Who it’s for

Editors can jump to the relevant scene in a source episode. Content analysts can find scenes used in multiple edits and start their review with uncertain matches.

## Quick start

Import the [ZIP](https://github.com/kentozzh/drama-locator/releases/latest/download/drama-locator.zip) into a Skill host that supports local commands, or extract it into a new `drama-locator` folder. In a fresh directory containing `SKILL.md`, use Python 3.10 or later with FFmpeg and ffprobe on PATH. The commands below use PowerShell. See the [installation guide](references/install.md) for other platforms.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
@('剧名,素材视频地址','Demo,https://example.org/clip.mp4','Demo,https://example.org/clip.mp4') | Set-Content clips.csv -Encoding utf8
.\.venv\Scripts\python.exe -X utf8 scripts/run.py plan --input clips.csv --out runs/demo
```

The preflight reads the table without contacting the sample URL. Both input rows refer to one clip. Look for `rows: 2`, `dramas: 1` and `unique_pairs: 1` in `runs/demo/plan.json`. The two column names in the example mean “series title” and “clip URL”.

For a real batch, copy the [blank workbook](assets/input.xlsx), enter titles and authorized clip links, and supply the same edition of the source episodes or a trusted fingerprint index. See the [input and source formats](references/contracts.md).

> Use $drama-locator to list each clip’s source episodes and timestamps in playback order. Flag the rows that need review.

## Worked example

**Why does one 18-second clip produce two matches?** From the source checkout with the dependencies above installed, run the following command. It generates two test videos in a separate folder, joins parts of both into one edit and matches it offline.

```powershell
.\.venv\Scripts\python.exe -X utf8 tests/demo.py
```

Open the printed `results.xlsx` path and select the segment detail sheet (定位明细). A verified run found two segments in the same clip.

| Clip time | Episode | Source time |
| --- | --- | --- |
| 00:00–00:06 | 1 | 00:08–00:14 |
| 00:06–00:18 | 2 | 00:00–00:12 |

The adjacent `charts.zip` contains one reference chart. Editing, transcoding and soundtrack changes can affect real-world matches.

## What’s included

The ZIP provides [Skill instructions](SKILL.md), a host configuration, the blank template, Python scripts, a PowerShell launcher and [source configuration notes](references/acquisition.md). The demo and offline tests ship with the source checkout. Use Python 3.11 or later for the tests.

```powershell
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -q
```

## Requirements and limitations

- Use only authorized media. Match the title and edition, and check episode coverage. Speed changes, heavy cropping, repeated shots and missing episodes warrant manual review.
- Use `--offline` for local matching and enable `--allow-local` only for trusted input. The optional YC adapter requires your own read-only connection and table mapping. No business records, credentials, source catalogs or fingerprint libraries are bundled.
- Each clip counts once per time bin. Deduplicate again when merging bins. Reference counts alone cannot predict viewing performance.

## License and support

This release includes no license file. Contact the maintainer through [GitHub Issues](https://github.com/kentozzh/drama-locator/issues) for usage permissions or support. Remove private titles, media, signed links, account details and local paths before posting.
