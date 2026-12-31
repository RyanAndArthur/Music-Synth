# MusicLibrary — 本地音乐曲库刮削、统一命名与检索工具

一款轻量、开源、免安装的 Windows 本地音乐曲库整理与检索工具，专为**中文曲库（含网络/抖音热歌）与国际曲目**优化，提供现代桌面图形界面（支持打包单文件绿色 `.exe`）和命令行双模式。

## 核心特性

- **多源刮削与时长校验**支持配置网易云音乐、酷狗音乐、iTunes 和 LRCLIB 的顺序、查询条件与采用字段。歌曲时长与歌词时间轴共同校验，默认允许 10 秒误差。
- **支持「保存到源目录」与统一归档双模式**：
  - **保存到源目录（就地刮削）**：开启后只需选择 `input` 目录，递归遍历所有子文件夹，直接在每首歌原所在文件夹重命名并生成完全同名的 `.lrc`（歌词）、`.json`（歌曲信息）与 `.jpg`（封面图），不挪动目录层级；
  - **独立曲库归档**：支持按自定义模板（默认 `{artist} - {title}`）归档为每首歌独立子文件夹或单目录平铺，所有配套文件（`.mp3 / .lrc / .json / .jpg`）均与歌曲同名，多首混放永不覆盖。
- **曲库检索**可按歌曲名、歌手、专辑、歌词或全部字段搜索，配合风格筛选。后台查询，每页显示 100 首，点击表头对整组结果排序。选中歌曲可查看封面、播放、定位文件或编辑风格。
- **绿色便携桌面应用**：支持在 UI 中自由选择任意读取/存储目录与全部参数，自动生成同级 `config.yaml`，可打包成带版本号的单文件 `MusicLibrary_vX.Y.Z.exe` 直接拷贝到任意 Windows 电脑运行。

---

## 快速开始

### 方式一：直接使用绿色版 EXE（推荐）
从 [GitHub Releases](https://github.com/RyanAndArthur/Music-Synth/releases/latest) 下载最新版的 `MusicLibrary_vX.Y.Z.exe`，放到可写目录直接双击运行即可。Windows x64 版已内置 FFmpeg 和 FFprobe，使用时只需这一个 EXE。

### 偏好设置

「批量整理」的三张规则卡可直接打开对应设置。侧栏切换页面时保留未保存的输入，窗口尺寸不变。选择「保存设置」提交所有分组，「撤销更改」恢复上次保存的值。「恢复默认」需再次保存才生效。首页快捷项和侧栏外观即时保存，正在运行的整理批次沿用启动时的设置。

- **整理与归档**管理路径、扫描格式、目录规则、命名模板、文件移动和冲突策略。切换目录规则后可先查看示例路径。
- **刮削与匹配**管理数据源、并发数、请求间隔、时长校验、音频标签和封面文件。
- **音频处理**管理 CUE 分轨、MP3 压缩与目标码率，并显示本地音频工具状态。

### 编辑刮削数据源

在「刮削与匹配 → 刮削数据源」中调整查询顺序，启停来源，选择何时查询、采用哪些字段。至少保留一个启用的来源。歌曲信息始终用于识别歌曲，歌词、封面、风格和语言按各接口的能力选取。先前来源没有匹配时，会继续尝试后面的启用来源。离线预演可以查看假定缺少歌词、封面或风格时的查询顺序。

新增来源时，请使用可信且与所选接口类型兼容的搜索地址。搜索词会发给该地址，详情、歌词等独立请求仍使用所选平台的接口。完成编辑后还需保存设置。命令行和桌面共用 `organize.scrape_sources`，旧配置缺少此项时沿用四个内置来源。

### 批量刮削速度

在「刮削与匹配 → 匹配与校验 → 同时检索」选择 1～16 首，默认 **12 首**。命令行可用 `python organize_music.py --workers 4` 临时调整，或修改 `organize.scrape_workers`。

- 歌曲之间并行检索。网易云的独立详情、歌词与风格请求共享同一并发上限。批次内复用近期相同网址的封面。
- `request_delay_sec` 控制每个工作线程在两首歌之间的间隔，默认 0.35 秒。遇到 HTTP 429 时会暂停该站点的请求。若频繁限流，可将并发数调到 2～4 或增加间隔。
- 独立曲库的压缩与分轨会并行准备临时副本。并行数受检索并发、逻辑核心数的一半和 6 路上限共同约束，至少 1 路。原地分轨逐首处理。最终文件和索引按扫描顺序写入。
- 停止后不再启动新检索。已发出的请求或正在运行的音频命令可能需要等待结束，未提交的预处理结果会被清理。日志末尾显示总耗时、平均速度、请求数和平均请求时间。

离线复测使用临时静音 WAV 和模拟 HTTP，校验标签、歌词、封面、JSON 及 SQLite 索引。加 `--repeat` 可计时第二次处理。真实联网速度受响应时间、服务限流和磁盘性能影响。

```bash
python tools/benchmark_scrape.py --workers 12
python tools/benchmark_scrape.py --songs 240 --latency-ms 1 --delay 0
python tools/benchmark_scrape.py --compress --seconds 12 --songs 24 --latency-ms 2 --delay 0
```

### 查看收录进度和待处理歌曲

「整理队列」按扫描顺序展示处理进度，每页最多 100 首。左侧「曲库收录」随每批写入更新，点击可进入检索。重复、覆盖或未匹配的歌曲不会重复计数。

遇到网络异常、未命中、时长不符、文件占用、分轨或归档失败时，点「整理日志」旁的「待处理」查看歌曲和原因。整理完成或手动停止后，如果本批有待处理项，程序会自动显示清单。尚未处理的歌曲不会被记为失败。

- 选中一行可查看完整原因和当前路径。双击该行或点「定位文件」可在资源管理器中找到文件。已移到未匹配目录的歌曲会显示移动后的路径，分轨问题可定位到 CUE 曲目表。
- 「清空日志」会保留待处理清单。开始下一次整理或退出程序前，可点「导出清单」将本批记录保存为 CSV。命令行模式会在整理汇总下方单独列出待处理项。

### 目标曲库已有歌曲时

默认的「跳过重复音频」会先查本地。程序根据文件名、内嵌标签和当前归档规则定位目标，必要时通过 SQLite 时长索引查找少量候选。确认歌曲信息、音频格式、时长、JSON、歌词时间轴及需要单独保存的封面后，直接同步索引，跳过联网和等待。已有文件与输入原件均保持原样，日志会显示本地核实的数量。

如果缺少歌词、JSON 或所需封面，或者无法确认是同一版本，仍会联网匹配和补全。新版 JSON 会记录原文件大小、修改时间及归档音频大小，便于识别归档后改过名字的副本。旧曲库无需重建。选择「覆盖」或「自动编号」时仍执行原有流程。

可以运行 `python tools/benchmark_scrape.py --repeat` 复测。脚本会先生成临时曲库并保留输入，再计时第二次整理，报告跳过数量和模拟 HTTP 请求数。

### 支持的音频格式

| 类型 | 文件后缀 | 主要标签 |
| --- | --- | --- |
| Monkey’s Audio、WavPack | `.ape`、`.wv` | APEv2 |
| AIFF、WAV | `.aif`、`.aiff`、`.aifc`、`.wav` | 容器内的 ID3 |
| Windows Media Audio | `.wma` | ASF |
| AAC、MP3 | `.aac`（ADTS）、`.mp3` | ID3 |
| FLAC、Ogg Vorbis、Opus | `.flac`、`.ogg`、`.opus` | Vorbis Comment |
| AAC、ALAC | `.m4a` | MP4 |

从旧版升级会自动扩展原来的六种默认后缀。自定义列表会保留，可到「整理与归档 → 路径与扫描 → 编辑扩展名」中添加。播放调用 Windows 默认播放器。受 DRM 保护的文件不支持转码。

### CUE 自动分轨

1. 将外部 `.cue` 与它引用的音频放在同一目录。可以批量扫描文件夹，也可以在「选择歌曲整理」中选择曲目表或原盘音频。
2. 保持「CUE 自动分轨」开启。默认生成 FLAC，打开「压缩为 MP3」后，分轨会直接输出所选码率的 MP3。需要 MP3 时请先关闭「保存到源目录」。FLAC 不会提升有损音源的音质。
3. 点击「开始批量整理」。分轨始终保留原盘和曲目表。独立曲库沿用歌手归档、命名和同名策略。保存到源目录时会在原盘旁生成「曲目表名 (分轨)」文件夹，批量整理会跳过该输出目录。

支持单个或多个 `FILE` 的音频曲目表。按每秒 75 帧将 `INDEX 01` 换算为采样位置，后一轨起点就是前一轨终点，最后一轨到文件末尾。首轨前的隐藏音频不会单独导出。每轨优先采用 CUE 的曲名、表演者和专辑，按单轨时长匹配歌词和封面。没有在线匹配时仍可使用曲目表入库。

- 建议使用 UTF-8，也可读取带 BOM 的 UTF-16 及常见的 GBK / GB18030 编码。若文字显示异常，请将 CUE 另存为 UTF-8。
- `FILE` 请填写同目录文件名。若仍指向转换前的 WAV，程序会尝试同名且唯一的其他音频。引用缺失、索引越界、时间倒序或存在数据轨时，跳过该表并在日志中提示。
- WavPack 混合模式的 `.wvc` 校正文件与原件一同保留。归档为 WV 时会复制同名校正文件，转码和分轨只解码 WV 主音轨。
- 命令行可运行 `python organize_music.py "D:/Music/专辑.cue"`。配置项 `organize.split_cue` 默认为 `true`。关闭后，扫描时按普通音频文件处理，适用常规移动设置。

### 歌手目录与智能升级

关闭「保存到源目录」后，打开「整理与归档 → 归档与命名」。例如，关闭「每首歌单独建文件夹」时，同一首文件按下表存放。

| 归档方式 | `naming.archive_mode` | 曲库内相对路径 |
| --- | --- | --- |
| 直接平铺 | `flat` | `林屿 - 海风.flac` |
| 按歌手 | `artist` | `林屿/林屿 - 海风.flac` |
| 按首字母 | `letter` | `L/林屿 - 海风.flac` |
| 首字母 + 歌手 | `both` | `L/林屿/林屿 - 海风.flac` |
| 智能混合 | `smart` | 起初放在 `L/`，升级后放在 `L/林屿/` |

合唱按首位歌手归档，标签保留完整名单。中文取拼音首字母，多音字可能有误。数字放进 `0-9`，符号和未知歌手放进「其他」。旧配置未指定模式时沿用 `artist_folder`。切换模式并保存后，已有文件保持原位。默认跳过策略会尝试在原目录核实已有歌曲并补缺。

智能混合的独立目录门槛 `artist_threshold` 默认 5 首。目录预览中的模拟入库只改变示例。**实际升级会移动歌曲和配套文件并更新索引**，请确认曲库路径和备份。只处理所选曲库标准布局下已索引的文件，未知歌手不升级。

- **手动升级**（默认，`upgrade_mode: manual`）点击「预览已有曲库升级」，根据当前页面的路径和门槛查看清单，选中歌手并确认后立即执行。撤销偏好不会还原移动的文件。
- **自动升级**（`upgrade_mode: auto`）在批次正常结束时检查本批涉及的歌手，达标后将该歌手的新旧歌曲一起移入独立目录。遇到目标重名等问题会保留文件并列入待处理。

### 音频压缩


**压缩为 MP3** 可选 128、192、256 和 320 kbps，默认 320 kbps。APE、无损 WV、FLAC、ALAC、WMA Lossless 和 PCM 音频会生成 MP3 副本。普通有损单曲仅在码率高于目标时转码，其他歌曲保留原编码和扩展名。开启写入标签后，副本仍会更新歌曲信息。

- 开启压缩会关闭原件和未匹配歌曲的移动操作，关闭压缩后如需移动请手动重新开启。源目录模式和压缩模式互斥，存储目录不能包含待压缩的原件。
- 转码后先校验格式、码率、时长和解码结果，再替换目标音频。默认同名策略会跳过已有音频。如果下调码率后希望重新生成已有 MP3，请从原件整理并选择「覆盖」或「自动编号」。
- FLAC 在转码或分轨时如遇解码错误，程序会对整个音源做一次兼容性重试。临时 FLAC 的采样总数、声道、采样率、位深和音频 MD5 必须与原文件记录一致，之后才会重新严格转码。请为临时文件预留磁盘空间。如果缺少校验信息或结果不一致，程序会保留原件和已有副本，不写入失败的曲目。可从「选择歌曲整理」单独重试。
- 日志按成功归档的音频统计原件和副本的体积差异，不包含配套文件。原件仍占用磁盘空间。MP3 为有损格式，部分低码率无损源转码后体积可能增大。

命令行同样读取 `config.yaml`，压缩选项对应 `organize.compress_audio` 和 `organize.bitrate_kbps`。

### 方式二：从源码运行

从源码使用分轨或压缩功能时，需将包含 libmp3lame 的 FFmpeg 和 FFprobe 加入 PATH，或先在 Windows 上运行一次打包脚本。
```bash
git clone https://github.com/RyanAndArthur/Music-Synth.git
cd Music-Synth
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

# 启动 Windows 图形界面
python gui_app.py

# 或使用命令行模式
python organize_music.py
python search_music.py
```

---

## 打包带版本号的 EXE

版本号统一维护在 [version.py](version.py) 中的 `__version__`。

```bash
# 按 version.py 当前版本号打包，输出到 dist 目录
build_exe.bat

# 或命令行指定新版本号（自动更新 version.py 并打包）
python build.py --version 1.1.3
```

### 自动发布到 GitHub Releases

将 `version.py` 的 `__version__` 改为新的版本号（例如 `1.1.3`），随代码一起推送或合并到 `main`。如需更新说明，可在同一次推送中加入 `releases/v1.1.3.md`。

[Windows EXE 工作流](https://github.com/RyanAndArthur/Music-Synth/actions/workflows/windows.yml) 比较整次推送前后的版本号。版本变化后，工作流会在 Windows 上打包、测试并启动 EXE。检查通过后，自动为该提交创建 `v1.1.3` 标签和 Release，上传已测试的 `MusicLibrary_v1.1.3.exe`，并在发布说明中提供 SHA-256 校验值。

版本号未变化或手动运行工作流时只构建和测试。已有版本不会被覆盖。如果发布时遇到临时错误，可在对应的 Actions 运行记录中重试失败的任务。

### Windows 图标与可选代码签名

请在 Windows 上打包。程序默认采用黑金配色，保留浅色模式和已有的外观设置。资源管理器、任务栏和程序窗口共用 [MusicLibrary.ico](assets/MusicLibrary.ico)。替换图标后请重新打包。

默认构建不签名，不需要证书。若希望 Windows 显示已验证的发布者，需要用目标电脑信任的代码签名证书签署最终的 EXE。显示的身份来自证书，SmartScreen 仍可能根据文件信誉发出提醒。

1. 安装 Windows SDK，确保开发者命令提示符中能运行 `signtool.exe`。将带私钥或已连接硬件令牌的代码签名证书配置在当前用户的「个人」证书库。请勿把私钥、PFX 或口令提交到仓库。
2. 在 PowerShell 中列出可用证书，核对签名人、有效期和指纹。

```powershell
Get-ChildItem Cert:\CurrentUser\My -CodeSigningCert | Format-List Subject, Thumbprint, NotAfter
```

3. 用所选证书的 40 位指纹替换下方占位符，再构建和查看签名。

```powershell
python build.py --sign "<证书指纹>"
Get-AuthenticodeSignature .\dist\MusicLibrary_v1.1.3.exe | Format-List Status, SignerCertificate
```

构建脚本使用 SHA-256 签名并请求 RFC 3161 时间戳，默认使用 DigiCert，支持 `--timestamp-url`。指定 `--sign` 后，签名或验证失败会返回非零退出码并保留 `dist` 中的旧文件。请先确认本次构建成功，再分发相应版本。

## 项目结构

```text
music-library-tool/
├── gui_app.py          # CustomTkinter Windows 桌面图形界面
├── ui_theme.py         # 桌面主题与窗口图标
├── preferences.py      # 偏好草稿、校验和目录预览
├── archive_rules.py    # 目录规则、升级预检和迁移
├── source_editor.py    # 刮削数据源编辑器
├── scrape_sources.py   # 来源配置、字段与查询条件
├── assets/MusicLibrary.ico  # 多尺寸 Windows 图标
├── organize_music.py   # 多源联网检索、递归扫描、标签写入与统一命名引擎
├── scrape_pool.py      # 批量并发检索、站点限流退避及封面复用
├── audio_tools.py      # 音轨检测、分轨转码与归档校验
├── audio_tags.py       # 音频格式、标签和封面
├── cue_sheet.py        # CUE 解析与分轨边界计算
├── tools/build-audio.sh  # Windows 音频工具交叉编译脚本
├── search_music.py     # 命令行交互式曲库检索工具
├── db.py               # SQLite 索引读写与重建模块
├── app_config.py       # 便携式配置管理（兼容源码与 PyInstaller 打包）
├── version.py          # 统一版本号定义
├── build.py            # 带版本号的 PyInstaller 打包脚本
├── build_exe.bat       # Windows 一键打包入口
├── config.yaml         # 默认配置文件
└── requirements.txt    # Python 依赖列表
```

## 内置音频工具

Windows 版使用独立进程运行 [FFmpeg 8.1.4](https://ffmpeg.org/) 和 FFprobe（LGPL 2.1 或更高版本），MP3 编码使用 [LAME 3.100](https://lame.sourceforge.io/)（LGPL）。本项目使用精简构建配置，未修改这两个上游项目的源码。第三方组件沿用各自许可证。

每个 Release 的 `audio-tools.zip` 包含本次打包所用程序、许可证、对应源码压缩包和构建脚本。首次本地打包会下载并核验 v1.1.3 工具包，离线环境可用 `python build.py --audio-tools audio-tools.zip` 指定已下载的工具包。在 Linux 上安装 MinGW-w64、make、curl、xz 和 zip 后，运行 `bash tools/build-audio.sh` 可重新构建。在 Windows 上用 `python build.py --audio-tools 路径` 可指定自己构建的可信工具包。

## License

MIT License
