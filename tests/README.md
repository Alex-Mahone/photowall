# PhotoWall 自动化测试程序

针对 `app\tag_server.py` 的接口层测试：起一个**真实的服务进程**，用**真实 HTTP 请求**验证扫描、标签、相册、缩略图、视频、删除和安全边界。

不碰你的真实数据：每次运行都在临时目录里造一套数据目录和图库，跑完自动删掉。

## 运行

```bat
:: 提交前用这个：不弹浏览器，只回"通过 / 未通过"
tests\check.bat

:: 要看报告用这个：跑完自动打开 report.html
tests\run_tests.bat

:: 等价于
.venv\Scripts\python tests\run_tests.py
```

流程（什么时候跑、红了怎么查、已知缺陷怎么管）写在 `docs\测试流程.md`。

常用参数：

| 参数 | 作用 |
|---|---|
| `--suite tags` | 只跑名字含 `tags` 的用例，可重复多次 |
| `-v` | 额外打印每条请求的状态码与耗时 |
| `--keep` | 保留临时目录（图库、tags.db），排查失败时用 |
| `--open` | 跑完用默认浏览器打开报告（`run_tests.bat` 已默认带） |
| `--allow-recycle` | 打开"真删进回收站"的用例（默认跳过，避免污染回收站） |
| `--no-video` | 不生成测试视频，省几秒 |
| `--list` | 只列出用例，已知缺陷会标注出来 |

退出码：`0` 没有新增失败（已知缺陷不算）、`1` 有新增失败、`2` 服务没起来。

## 输出

- 控制台：逐条 `... ok / FAIL`，末尾给总数
- `tests\report\report.html`：结果总览、按模块分组、失败原因、发现的问题清单（浏览器直接打开）
- `tests\report\report.json`：同上，结构化，便于接 CI

## 隔离怎么做的

1. `server_launcher.py` 用独立 `PHOTOWALL_DATA_DIR` 起服务，`tags.db`、`thumbs\`、`settings.json`、`dims.json` 全落在临时目录；
2. 起服务前先把 `libs.json` 指向临时图库，避免导入时去遍历真实的 `Pictures\整理库`；
3. 端口用系统分配的 0 号端口，不会和已经开着的 PhotoWall 抢 8765；
4. 每个用例自己 `new_lib()` 建一套图库（路径唯一），所以标签/相册等写操作互不干扰，也不用清数据库；
5. 需要真删的用例把文件送进回收站会在系统里留痕，所以默认 `skip`。

## 目录

```
tests/
  run_tests.py        入口：起服务 → 跑用例 → 套基线 → 出报告
  server_launcher.py  测试专用服务进程（隔离数据目录 + 随机端口）
  run_tests.bat       双击运行，跑完打开报告
  check.bat           提交前门禁：只回通过/未通过
  known_issues.json   已知缺陷基线（唯一允许"暂时红着"的地方）
  testlib/
    client.py         HTTP 客户端（标准库，无第三方依赖）
    fixture.py        造图库：真图/GIF/截断的坏图/中文名/视频/非媒体文件
    context.py        运行上下文：客户端 + new_lib()/use()/item_of()
    report.py         HTML + JSON 报告
  cases/
    test_health.py    健康检查、首页下发、数据目录隔离
    test_lib.py       多图库切换、离线库、增删文件后重扫
    test_files.py     列表字段契约、分类、作用域、排序、中文名、id 稳定性
    test_tags.py      标签/评分/备注写入读回、覆盖、批量导入、库间隔离
    test_albums.py    相册建/改名/加图/移图/换封面/删除
    test_settings.py  默认值、范围夹取、白名单、落盘、老客户端兼容
    test_media.py     缩略图、大图预览、GIF 缩略、EXIF、宽高缓存
    test_video.py     Range 播放、首帧缩略图、未转码时 404
    test_delete.py    非法目标拒绝、批量上限、真删（可选）
    test_robustness.py 畸形输入应回 4xx 而不是断连接
  report/             运行产物（可删）
```

## 加一条用例

在 `cases\` 里新建 `test_xxx.py`，或往已有模块加方法：

```python
from testlib import context

class MyArea(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = context.api()          # HTTP 客户端
        cls.lib = context.ctx().new_lib()   # 一套全新图库

    def test_something(self):
        r = self.c.get("/api/health")
        self.assertEqual(r.status, 200)
```

约定：`new_lib()` 换过库的用例，结尾用 `context.ctx().use(原库)` 切回去，否则同模块后面的用例会拿到失效的路径。

## 已知缺陷基线

`known_issues.json` 里登记"已确认但这次不修"的用例，跑的时候标成 `已知缺陷`、**不计入失败**，退出码照样是 0，这样 `check.bat` 才能当提交门禁用。

- 修好变绿 → 控制台提示"已变绿，记得从 known_issues.json 删掉"，删掉即转成正常回归用例；
- 新冒出来的失败**不许**直接塞进去，先当缺陷处理。

## 首次运行结果（v1.3.0）

94 条用例：通过 91、已知缺陷 2、跳过 1（真删那条，需 `--allow-recycle`），全套约 6 秒，退出码 0。

两条已知缺陷都在 `tag_server.py` 的 `do_POST` 里，修法也写在 json 里了：

1. `POST /api/tag` 畸形 JSON → `json.loads` 抛 `JSONDecodeError` 无人接，连接被直接断开、服务端刷 traceback；
2. 同接口 `rating` 传非数字 → `int(...)` 抛 `ValueError`，同样断连接。

统一包一层 `try` 回 `{"ok": false, "error": ...}` 即可，改完这两条会自动变绿。