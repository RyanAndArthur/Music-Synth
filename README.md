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
从 GitHub **Releases** 页面下载最新版的 `MusicLibrary_vX.Y.Z.exe`，放到任意目录直接双击运行即可（无需安装 Python）。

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

版本号统一维护在 [version.py](version.py) 中的 `__version__`：

```bash
# 按 version.py 当前版本号打包 -> 输出 dist/MusicLibrary_v1.0.0.exe
build_exe.bat

# 或命令行指定新版本号（自动更新 version.py 并打包）
python build.py --version 1.1.0
```

---

## 项目结构

```text
music-library-tool/
├── gui_app.py          # CustomTkinter Windows 桌面图形界面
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
