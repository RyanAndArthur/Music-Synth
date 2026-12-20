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
从 [GitHub Releases](https://github.com/RyanAndArthur/Music-Synth/releases/latest) 下载最新版的 `MusicLibrary_vX.Y.Z.exe`，放到任意目录直接双击运行即可（无需安装 Python）。

### 方式二：从源码运行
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
python build.py --version 1.1.1
```

### 自动发布到 GitHub Releases

将 `version.py` 的 `__version__` 改为新的版本号（例如 `1.1.2`），随代码一起推送或合并到 `main`。如需更新说明，可在同一次推送中加入 `releases/v1.1.2.md`。

[Windows EXE 工作流](https://github.com/RyanAndArthur/Music-Synth/actions/workflows/windows.yml) 比较整次推送前后的版本号。版本变化后，工作流会在 Windows 上打包、测试并启动 EXE。检查通过后，自动为该提交创建 `v1.1.2` 标签和 Release，上传已测试的 `MusicLibrary_v1.1.2.exe`，并在发布说明中提供 SHA-256 校验值。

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
Get-AuthenticodeSignature .\dist\MusicLibrary_v1.1.1.exe | Format-List Status, SignerCertificate
```

构建脚本使用 SHA-256 签名并请求 RFC 3161 时间戳，默认使用 DigiCert，支持 `--timestamp-url`。指定 `--sign` 后，签名或验证失败会返回非零退出码并保留 `dist` 中的旧文件。请先确认本次构建成功，再分发相应版本。

## 项目结构

```text
music-library-tool/
├── gui_app.py          # CustomTkinter Windows 桌面图形界面
├── ui_theme.py         # 黑金主题与窗口图标
├── assets/MusicLibrary.ico  # 多尺寸 Windows 图标
├── organize_music.py   # 多源联网检索、递归扫描、标签写入与统一命名引擎
├── search_music.py     # 命令行交互式曲库检索工具
├── db.py               # SQLite 索引读写与重建模块
├── app_config.py       # 便携式配置管理（兼容源码与 PyInstaller 打包）
├── version.py          # 统一版本号定义
├── build.py            # 带版本号的 PyInstaller 打包脚本
├── build_exe.bat       # Windows 一键打包入口
├── config.yaml         # 默认配置文件
└── requirements.txt    # Python 依赖列表
```

## License

MIT License
