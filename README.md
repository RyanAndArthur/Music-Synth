# MusicLibrary — 本地音乐曲库刮削、统一命名与检索工具

一款轻量、开源、免安装的 Windows 本地音乐曲库整理与检索工具，专为**中文曲库（含网络/抖音热歌）与国际曲目**优化，提供现代桌面图形界面（支持打包单文件绿色 `.exe`）和命令行双模式。

## 核心特性

- **多源联网自动刮削 + 双重时长校验**：串联 **网易云音乐 → 酷狗音乐 → iTunes / LRCLIB**，自动清洗混乱文件名并支持读取音频内嵌标签兜底；内置**「音源曲目总时长 + LRC 歌词时间轴」双重时长验证**（默认允许 ±10s 尾奏静音误差，可自定义），自动区分原版 / Live 版 / 剪辑片段，严防错配不同版本的歌词。
- **支持「保存到源目录」与统一归档双模式**：
  - **保存到源目录（就地刮削）**：开启后只需选择 `input` 目录，递归遍历所有子文件夹，直接在每首歌原所在文件夹重命名并生成完全同名的 `.lrc`（歌词）、`.json`（歌曲信息）与 `.jpg`（封面图），不挪动目录层级；
  - **独立曲库归档**：支持按自定义模板（默认 `{artist} - {title}`）归档为每首歌独立子文件夹或单目录平铺，所有配套文件（`.mp3 / .lrc / .json / .jpg`）均与歌曲同名，多首混放永不覆盖。
- **本地 SQLite 高速检索**：内置图形化检索面板，支持按 **歌曲名 / 歌手 / 风格 / 综合关键词（含歌词）** 毫秒级筛选；点击歌曲即时预览专辑封面，支持双击播放、定位文件夹、弹窗查歌词、在线编辑自定义风格标签（双向同步 `.json` 与音频标签）以及一键重建索引。
- **绿色便携桌面应用**：支持在 UI 中自由选择任意读取/存储目录与全部参数，自动生成同级 `config.yaml`，可打包成带版本号的单文件 `MusicLibrary_vX.Y.Z.exe` 直接拷贝到任意 Windows 电脑运行。

---

## 快速开始

### 方式一：直接使用绿色版 EXE（推荐）
从 [GitHub Releases](https://github.com/RyanAndArthur/Music-Synth/releases/latest) 下载最新版的 `MusicLibrary_vX.Y.Z.exe`，放到可写目录直接双击运行即可。Windows x64 版已内置 FFmpeg 和 FFprobe，使用时只需这一个 EXE。

### 批量刮削速度

在「偏好设置 → 同时刮削歌曲数」中选择 1～16。默认同时检索 **12 首**，设为 1 可逐首检索。旧配置没有该选项时也使用 12。命令行可用 `python organize_music.py --workers 4` 临时调整，或在 `config.yaml` 的 `organize` 分组中修改 `scrape_workers`。

- 每首歌沿用原有的音源顺序、匹配评分、歌曲时长和歌词时间轴校验。多首歌可同时查资料和下载封面，同一批次内复用近期相同网址的封面。文件写入、重名处理和索引更新仍按扫描顺序执行。
- `request_delay_sec` 现在控制每个工作线程查完一首到开始下一首的间隔，默认 0.35 秒。并发数越高，总请求频率越高。遇到 HTTP 429 时程序会暂缓访问对应站点，若频繁出现，可将并发数调到 2～4 或增加间隔。
- 点击「停止」后不再开始新的检索，正在写入的歌曲会完成处理。未写入的预取结果会丢弃，已发出的网络请求可能需要等到返回或超时。转码和 CUE 分轨仍逐首执行。

开发者可以运行 `python tools/benchmark_scrape.py --workers 1` 和 `python tools/benchmark_scrape.py --workers 12` 对比速度。脚本使用 48 首临时静音 WAV，每首模拟 6 次 HTTP 请求，每次延迟 40 毫秒，实际写入并核对音频标签、歌词、封面、JSON 和 SQLite 记录。测试不访问在线音源或本地曲库。实际速度取决于音源响应、限流、文件大小和磁盘性能。

### 查看收录进度和待处理歌曲

整理过程中，左侧「曲库收录」随每批写入更新，显示当前索引中的歌曲总数。重复、覆盖或未匹配的歌曲不会重复计数。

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

从旧版升级会自动扩展原来的六种默认后缀。自定义列表会保留，可到「偏好设置 → 支持的音频后缀」中添加。播放仍调用 Windows 默认播放器，需要播放器能解码对应格式。受 DRM 保护的文件不支持转码。

### CUE 自动分轨

1. 将外部 `.cue` 与它引用的音频放在同一目录。可以批量扫描文件夹，也可以在「选择歌曲整理」中选择曲目表或原盘音频。
2. 保持「CUE 自动分轨」开启。默认生成 FLAC，打开「压缩为 MP3」后，分轨会直接输出所选码率的 MP3。需要 MP3 时请先关闭「保存到源目录」。FLAC 不会提升有损音源的音质。
3. 点击「开始批量整理」。分轨始终保留原盘和曲目表。独立曲库沿用歌手归档、命名和同名策略。保存到源目录时会在原盘旁生成「曲目表名 (分轨)」文件夹，批量整理会跳过该输出目录。

支持单个或多个 `FILE` 的音频曲目表。按每秒 75 帧将 `INDEX 01` 换算为采样位置，后一轨起点就是前一轨终点，最后一轨到文件末尾。首轨前的隐藏音频不会单独导出。每轨优先采用 CUE 的曲名、表演者和专辑，按单轨时长匹配歌词和封面。没有在线匹配时仍可使用曲目表入库。

- 建议使用 UTF-8，也可读取带 BOM 的 UTF-16 及常见的 GBK / GB18030 编码。若文字显示异常，请将 CUE 另存为 UTF-8。
- `FILE` 请填写同目录文件名。若仍指向转换前的 WAV，程序会尝试同名且唯一的其他音频。引用缺失、索引越界、时间倒序或存在数据轨时，跳过该表并在日志中提示。
- WavPack 混合模式的 `.wvc` 校正文件与原件一同保留。归档为 WV 时会复制同名校正文件，转码和分轨只解码 WV 主音轨。
- 命令行可运行 `python organize_music.py "D:/Music/专辑.cue"`。配置项 `organize.split_cue` 默认为 `true`。关闭后，扫描时按普通音频文件处理，适用常规移动设置。

### 按歌手归档与音频压缩

「按歌手归档」和「压缩为 MP3」默认关闭，可在首页或「偏好设置 → 曲库归档与音频优化」开启。先关闭「保存到源目录」，再选择独立的存储目录。新设置在下次整理时生效，已有曲库不会自动迁移。

| 按歌手归档 | 每首歌创建独立子文件夹 | 路径示例 |
| --- | --- | --- |
| 关闭 | 关闭 | `曲库/周杰伦 - 晴天.mp3` |
| 开启 | 关闭 | `曲库/周杰伦/周杰伦 - 晴天.mp3` |
| 关闭 | 开启 | `曲库/周杰伦 - 晴天/周杰伦 - 晴天.mp3` |
| 开启 | 开启 | `曲库/周杰伦/周杰伦 - 晴天/周杰伦 - 晴天.mp3` |

合唱歌曲按第一位歌手归档，标签保留完整歌手信息。缺少歌手时使用「未知歌手」。歌曲、歌词、封面和 JSON 使用同一目录。仅开启歌手归档时仍沿用原先的移动或复制设置。

**压缩为 MP3** 可选 128、192、256 和 320 kbps，默认 320 kbps。APE、无损 WV、FLAC、ALAC、WMA Lossless 和 PCM 音频会生成 MP3 副本。普通有损单曲仅在码率高于目标时转码，其他歌曲保留原编码和扩展名。开启写入标签后，副本仍会更新歌曲信息。

- 开启压缩会关闭原件和未匹配歌曲的移动操作，关闭压缩后如需移动请手动重新开启。源目录模式和压缩模式互斥，存储目录不能包含待压缩的原件。
- 转码后先校验格式、码率、时长和解码结果，再替换目标音频。默认同名策略会跳过已有音频。如果下调码率后希望重新生成已有 MP3，请从原件整理并选择「覆盖」或「自动编号」。
- FLAC 在转码或分轨时如遇解码错误，程序会对整个音源做一次兼容性重试。临时 FLAC 的采样总数、声道、采样率、位深和音频 MD5 必须与原文件记录一致，之后才会重新严格转码。请为临时文件预留磁盘空间。如果缺少校验信息或结果不一致，程序会保留原件和已有副本，不写入失败的曲目。可从「选择歌曲整理」单独重试。
- 日志按成功归档的音频统计原件和副本的体积差异，不包含配套文件。原件仍占用磁盘空间。MP3 为有损格式，部分低码率无损源转码后体积可能增大。

命令行同样读取 `config.yaml`，可以在对应分组里设置 `naming.artist_folder`、`organize.compress_audio` 和 `organize.bitrate_kbps`。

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
├── ui_theme.py         # 黑金主题与窗口图标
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
