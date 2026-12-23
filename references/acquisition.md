# 分集补源

## 公开版的可选数据源

使用本地文件、已有指纹或分集清单时可跳过 YC。只读数据库接口默认查询 titles 与 episodes 两个表或视图。若名称不同，在本机进程中设置 YC_TITLE_TABLE 和 YC_EPISODE_TABLE。名称只能含 ASCII 字母、数字和下划线，首位不能是数字，最长 64 个字符。只使用管理员为你授权的只读视图。

- 剧目视图字段为 id、title、locale_code、episode_count、platform。
- 分集视图字段为 playlet_id、serial_no、mp4_url、m3u8_url。playlet_id 对应剧目 id。
- yc-status 只检查连接配置是否存在。启用前应确认表名和字段映射与授权环境一致。

## 选择范围

共享库默认位于项目根目录的 `.cache/drama-locator`，来源表默认读取 `sources/catalog.csv`。旧 `sources/index.dli` 仅用于首次导入库中尚未登记的剧目。手工地址优先，之后复用已有目录、指纹及上次任务结果。对仍无地址的集按历史缓存、YC、备用剧页、已授权的外部工具的次序查找。文件损坏、404 等可恢复缺口会交给下一项已启用的来源。拒绝访问、限流、加密或重复冲突不会自动换源。只补某几集用 `--acquire-episodes 1,3-5`。已入库的其他集保留。

`--offline` 禁止联网，可配合本地清单、历史缓存、缓存目录和指纹库。`--no-discovery` 跳过默认目录发现与默认指纹库，仍可显式给出来源表、指纹库和取源参数。若原批次离线，联网续跑要加 `--online`。续跑不会自动重启 YC、普通 MySQL、备用剧页、历史恢复或外部下载器。样本和限定集号也只影响当次命令。

## YC 只读连接

`yc-status` 仅报告配置来源，不测试登录。请在本机交互终端运行 `yc-setup`，按提示输入受信任的主机、端口（默认 3306）、库名、个人只读账号及密码。密码输入时不显示。连接信息整体保存在当前系统用户的 Windows 凭据管理器、macOS 钥匙串或 Linux Secret Service 中。同一系统用户下的技能副本共用此配置。再次配置会覆盖旧值，`yc-forget` 清除已保存配置。首次在交互终端直接使用 `--yc` 而无配置时，输入仅本次有效。不要将密码发到聊天或写入命令行、表格、日志或仓库。

也可由可信运行环境同时注入 `YC_MYSQL_HOST`、`YC_MYSQL_DATABASE`、`YC_MYSQL_USER`、`YC_MYSQL_PASSWORD`，可选 `YC_MYSQL_PORT`。旧配置需补齐库名。设置上述任一变量时只使用环境变量，缺项时请补齐或清除后再用系统凭据。两种方式均可通过 `YC_MYSQL_CA` 指定可信 CA 文件路径。若密钥环不可用，请检查依赖和登录会话，或使用完整的环境配置。配置和清除命令均不修改环境变量。

```powershell
.\run.ps1 sources --input clips.xlsx --sources catalog.csv --yc --sample --out runs/yc-check
.\run.ps1 resume --job runs/yc-check --yc --acquire-episodes 2-5
```

`--yc` 要求 TLS、验证主机名及证书，连接后确认会话使用加密。仅在用户明确接受本次查询和媒体地址可被沿途读取的风险时使用 `--yc --yc-plaintext`。这两个参数需一起指定，不会因服务器不支持 TLS 而自动改为普通连接。两种模式均关闭本地文件导入，显式开启只读事务，使用参数化查询，完成后回滚并断开。

用“YC剧ID”查询主键，留空时按剧名查找。近似检索只生成候选。核对规范化剧名、剧场、语种、集数和版本。若 YC 没有可识别的单一平台标签，已核实的 YourChannel 原生剧目须在“YC剧ID”和“外部剧ID”显式填写同一主键，同时核实语种和基准集数。其他平台不套用此规则。不得用任务 ID 代替主键。长编号在 Excel 中使用文本单元格。拒绝零号、越界、重复集号与跨集共用的媒体地址。优先 MP4，可用同集的完整 HLS 备选。

## 历史缓存

```csv
剧名,剧场,外部剧ID,总集数,版本备注,选择集号,文件模板,清单相对路径,槽位,清单剧名
示例剧,平台,0001,20,,"1-3,8",episodes/示例剧 - E{ep:02d}.mp4,,,
另一部剧,平台,0002,36,,,archive/2-{ep}/episode.m3u8,manifest.json,2,另一部剧
```

```powershell
.\run.ps1 sources --input clips.xlsx --offline --index existing.dli --recovery recovery.csv --recovery-root D:\trusted-cache --out runs/restored
```

需已有同剧同版目录。选择集号为空时尝试所有缺集。文件模板相对于显式指定的本地根目录，必须包含一个集号占位符。可选 JSON 清单为分集记录数组，按 n 选择槽位，核对 title 和 ep 的完整范围。禁止绝对路径、父目录、链接逃逸和同一文件对应多集。支持同目录、无加密、完整点播的 .m3u8 和普通 .ts 文件。只读原始缓存，不移动或清理用户文件。

## 公开备用页与验证

```powershell
.\run.ps1 sources --input clips.xlsx --sources catalog.csv --partners --sample --out runs/sample
.\run.ps1 resume --job runs/sample --partners
.\run.ps1 run --input clips.xlsx --prefetch --posters
```

“原剧链接”保留已核验的基准目录。“备用剧页”填同版本的公开作品页。支持 DramaDog、DramaKoala、WatchDrama 及 Narto 的指定页面格式。只解析页面已提供的媒体候选。页面、剧名、集数和分集顺序须通过校验。遇到登录、付费、加密、限流或无法正常读取时保留缺口。不要添加浏览器凭据。网页结构会变化，需核实本批次的实际结果。

新来源可先每剧每组取一集。批量取源对超过三集的远程组先检验首、中、尾，失败时暂停该组其余集。临时网络故障最多三次尝试，遵守重试等待时间。核验音画、集长和同剧重复内容。对没有基准时长的来源，需抽查剧情、语言、片头片尾和同一集的已知版本。字节或指纹完全相同的分集会被标为疑点。重编码、拼接和少量改动仍可能需要人工检查。

`acquisition.csv` 每集一行。视频 SHA256 对应该次实际取得的媒体字节，HLS 使用按序拼接的 TS。早期指纹没有原始字节证明时该栏为空，音画指纹 SHA256 仍可用于比对。显式传入 --export-index 才生成的 reference.dli 保留可用的来源名、版本信息、时长、指纹和校验信息，不包含可播放媒体、签名链接或数据库凭据。
