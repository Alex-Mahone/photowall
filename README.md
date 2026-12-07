# PhotoWall · 照片墙

本机照片/视频的**标签管理器**：不复制、不上传、不改动原片，读取一个图库文件夹，按目录树和标签浏览、筛选、打标签、评分、批量删除，图片和视频都在窗口内直接看。

Windows 桌面程序（Python + pywebview/WebView2，后端是本机 HTTP 服务，视频用 mpv 内嵌渲染）。

## 功能

- **瀑布流照片墙**：按原图真实比例排版（宽高取自 `dims.json` 缓存），虚拟滚动，七千张级别仍然流畅
- **两种视图**：按文件夹 / 按相册（标签）浏览，目录树可钉住
- **标签体系**：多标签、隐藏标签、按标签过滤、评分、备注
- **筛选与搜索**：顶部搜索框支持文件名/分类/标签/备注，`筛选`面板按扩展名、标签、评分、时间组合
- **灯箱**：大图/视频、胶片条、方向键翻页、`1` 键 1:1 原图、拖动平移、铺满窄边自动滚动（适合长截图与全景图）
- **视频**：mpv 内嵌在窗口内播放（`--wid` 渲染到 WinForms 面板），自制控制栏（进度、时间、音量滑块、静音、全屏、画中画）、H.264 缩略图转码缓存
- **HEIC / RAW / GIF**：pillow-heif 解码 HEIC；RAW 走内嵌预览图 + 大图解码缓存；GIF 悬停播放动图
- **批量操作**：多选、全选、批量打标签、批量删除（动画可在设置里关掉）
- **删除安全**：二次确认（可关），删除走系统回收站；只读浏览不会写原片
- **外部同步**：Billfish 素材库同步（`sync_billfish.py`）、Lightroom XMP 侧车读写（`lr_xmp_sync.py`，改写前自动备份）
- **外观**：浅色/深色/跟随系统，缩略图尺寸可调，树面板可钉住

## 快速开始（使用打包版）

1. 从 [Releases](../../releases) 下载 `PhotoWall-v1.0-win64.zip`
2. 解压到任意目录（不要在压缩包里直接双击）
3. 双击 `PhotoWall.exe`

程序所有数据都写在**程序目录内**（`tags.db`、`thumbs\`、`settings.json` 等），复制整个文件夹就是迁移/备份。原片目录只读取。

需要 Windows 10/11 x64 与 WebView2 Runtime（Win11 自带；Win10 若缺，装 [Evergreen Runtime](https://developer.microsoft.com/microsoft-edge/webview2/)）。

## 从源码运行

```bash
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

还需要两个外部二进制（仓库不放，体积太大）：

| 依赖 | 用途 | 放哪里 |
|---|---|---|
| `mpv.exe`（含 `d3dcompiler_43.dll`、`LICENSE.GPL`） | 视频播放 | `app\mpv\` |
| `ffmpeg.exe` | 视频探测/缩略图转码 | `app\ffmpeg.exe` |

mpv 用 [shinchiro 的 Windows 构建](https://sourceforge.net/projects/mpv-player-windows/files/)，ffmpeg 用 [gyan.dev 构建](https://www.gyan.dev/ffmpeg/builds/)（选 `ffmpeg-release-essentials`）。

启动：

```bash
.venv\Scripts\python app\desktop_app.py
```

首次启动会在 `app\` 下建 `tags.db`、`thumbs\` 等运行数据（已在 `.gitignore` 里排除）。

## 打包

```bash
.venv\Scripts\pip install pyinstaller
.venv\Scripts\python build.py
```

`build.py` 会调用 `build.spec` 产出 `dist\PhotoWall\`（onedir），并把 `ffmpeg.exe`、`使用说明.txt` 一起放进去。打包前确认 `app\mpv\` 与 `app\ffmpeg.exe` 就位。

> 用 onedir 而不是 onefile：每次启动不用解压几百 MB 到临时目录；`tag_gallery.html` 留在外部，改界面样式不用重新打包。

## 目录结构

```
app/
  desktop_app.py       程序入口：起 HTTP 服务、创建 WebView2 窗口、挂 mpv 面板与音量浮层
  tag_server.py        后端：图库扫描、缩略图、标签、筛选、删除、视频转码调度
  transcode_helper.py  独立 helper 进程：视频转码 + mpv 启动（绕开 WebView2 的 Job 限制）
  tag_gallery.html     全部前端（CSS/JS 内联，单文件）
  sync_billfish.py     Billfish 素材库同步
  lr_xmp_sync.py       Lightroom XMP 侧车同步
  photowall.ico        图标
docs/
  使用说明.md          给使用者的说明（随分发包一起发）
  交接说明.md          架构、构建、已知问题，给后续维护者
```

## 已知问题

- **首次启动偶发黑屏**：WebView2 第一次创建用户数据目录（`webview_data\`）时，个别机器会渲染不出内容，窗口全黑但服务正常。关掉再开一次即可。程序已加 `--no-sandbox` 兜底。
- **窗口尺寸记忆**：某些情况下重启后窗口会变成极小尺寸，拖一下或最大化即可。
- 视频区是 mpv 原生面板，盖在网页之上，所以视频画面里不能用网页浮层（音量滑块做在控制栏里，不在画面上）。

## 许可

主程序 MIT。分发包内 `mpv\` 为 GPLv2+ 的第三方二进制（附 `LICENSE.GPL`），`ffmpeg.exe` 为 LGPL/GPL 构建，均以独立进程调用，仅作分发附带。
