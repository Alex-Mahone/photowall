# PhotoWall Roadmap

> 本地图库应用（PhotoWall / 照片墙）。当前是零构建单文件前端 + Python/Bottle 后端 + PyInstaller 打包。
> 原则：先把可度量、可回归的基础补上；模块拆分等服务端/前端功能真正变复杂时再做，不引入前端框架。

## 现在（P0）

- [x] **启动性能打点**：`startup.log` 所有行改为毫秒时间戳 + `[+Nms]` 启动后耗时；新增：
  - `data: ready`（图库索引/首屏数据加载完成，前端经 `POST /api/boot_log` 写入）
  - `ui: first_paint`（首屏卡片实际画出第一帧）
  - 目的：启动速度从“体感快”变成可对比的回归指标。
- [x] **把现有检查串成一条命令**：新增 `check_all.py` = `check_build.py` + 前端 `<script>` 的 `node --check` + 运行中页面 smoke（页面能开、`/api/lib` 返回、无头浏览器确认首屏计数已渲染）。提交前可跑 `--skip-build`，构建部署后跑完整版。
- [x] **手机导入收尾**：MTP 重试前清掉半截目标目录，`ErrorWatch` 自动处理「确认文件夹替换」弹框；超时/中途报错的文件夹标成部分完成并在提示里写明（超时未拷全 / 中途报错），便于单独补导（如 `202610_a`、`202609_a`）。

## 接下来（P1）

- [x] **纯函数回归测试**：`tests/pure_logic.test.cjs`（`node --test`）覆盖 `rawStem`、时长格式化与分桶；`tests/bench_large_search.cjs` 用合成 27,000 条元数据测冷建/缓存命中耗时。已接入 `check_all.py`。
- [x] **UI smoke 截图回归**：外部 `C:\Users\Jeff\Code\tests\projects\photowall_visual` 留存基线截图并自动对比；`photowall_ui` / `photowall_webview` / `photowall_fluency` 覆盖页面交互与真机窗口。
- [x] **依赖可复现**：新增 `requirements.lock.txt` 锁定当前发版/回归环境的 Python 依赖版本。
- [x] **滤镜回归测试**：`tests/filter_regression.py`（隔离临时图库＋无头 Edge）覆盖 4 典型图×21 预设矩阵（CPU/WebGL/异常指标阈值）、每预设 50% 强度、2 图×21 预设真实 `/api/export_image` 与预览比对、透明 PNG/HEIC/6:1 宽幅/1:6 竖幅/160px 小图/RAW 拦截、JPG/PNG/缩放/批量导出与 3 组编辑组合；已接入 `check_all.py`（可用 `--skip-filters` 跳过）。
- [x] **错误日志收口**：后端写 `DATA_DIR/app.log`（>2MB 轮转 `.1`），收 `threading.excepthook` / `sys.excepthook` / 请求线程未捕获异常；前端 `clientLog()` 上报 `POST /api/client_log`，`apiFetch()` 统一超时与错误上报。
- [x] **基础性能与稳定性**：SQLite 开启 WAL + 统一 `db_conn()`（busy_timeout/synchronous=NORMAL）；后台元数据探测经 `_META_IO_GATE` 限并发；首次空闲分片预热搜索串；首页带 ETag/304、HTTP/1.1 长连接、大 JSON 响应 gzip；文档路径与运行目录 HTML 哈希纳入同步门禁。

## 以后（P2，等新功能顺势做）

- [x] **前端模块化起步**：不一次性重写；请求统一走 `apiFetch()`，新增纯逻辑优先写无 DOM 函数并配回归测试，边界与拆分顺序见 `docs/ADR-001-单文件前端与拆分边界.md`。
- [ ] **地图/位置浏览**：按 GPS 聚类看照片，支持按地点筛图。
- [ ] **相似图选优**：连拍/相似组里快速保留一张，其余批量处理。
- [ ] **增量索引**：`/api/files` 从全目录遍历改为按目录 mtime + 新增/删除队列增量更新，降低 2.7 万张库的启动扫描成本。
- [ ] **流程文档轻量化**：关键架构决策已落地 `docs/ADR-001-单文件前端与拆分边界.md`，后续新增决策继续记短 ADR。

## 暂时不做

- 引入 React/Vue 等前端框架或重型构建链：会破坏现在一天改三版的节奏。
- 在文件还没明显变难维护前提前大拆文件：等新模块落地时顺势拆。