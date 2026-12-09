# -*- coding: utf-8 -*-
"""PhotoWall 自动化测试程序入口。

做四件事：
1. 在临时目录造一套隔离环境（数据目录 + 图库），起一个真实的 tag_server 子进程；
2. 用标准库 unittest 跑 cases\\ 下的用例，全部通过真实 HTTP 请求完成；
3. 用 known_issues.json 把"已确认但还没修"的缺陷标成「已知缺陷」，不计入本次失败，
   这样退出码才有意义，能当提交门禁用；
4. 输出控制台摘要 + report\\report.html（可自动打开）+ report.json。

用法（在 src 目录下）：
    tests\\run_tests.bat                 一键跑，跑完自动打开报告
    .venv\\Scripts\\python tests\\run_tests.py
    ... --suite tags -v                 只跑某类，看每条请求
    ... --keep                          保留临时目录，排查失败用
    ... --allow-recycle                 允许跑"真删进回收站"的用例
退出码：0 = 没有新增失败（已知缺陷不算），1 = 有新增失败或异常，2 = 环境起不来。
"""
import argparse
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import webbrowser

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
CASES_DIR = os.path.join(TESTS_DIR, "cases")
KNOWN_FILE = os.path.join(TESTS_DIR, "known_issues.json")
sys.path.insert(0, TESTS_DIR)

from testlib import context, report  # noqa: E402


def test_key(name):
    """把 'cases.test_tags.Tags.test_x' 收敛成 'Tags.test_x'：模块改名也不影响基线匹配。"""
    parts = name.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else name


def load_known():
    try:
        with open(KNOWN_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return {i["key"]: i for i in (d.get("issues") or []) if i.get("key")}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print("！known_issues.json 读不出来（%s），本次按无基线处理" % e)
        return {}


class _FilterStream:
    """吞掉 unittest 自己的 OK / FAILED 结尾行：它只认 assertion，会把已知缺陷也算成失败，
    和下面按基线判定的结论矛盾。"""

    def __init__(self, stream):
        self.stream = stream

    def write(self, s):
        t = s.strip()
        if t in ("OK", "FAILED") or t.startswith("FAILED (") or t.startswith("(failures=") \
                or t.startswith("(errors="):
            return
        self.stream.write(s)

    def flush(self):
        self.stream.flush()


class RecordingResult(unittest.TextTestResult):
    """在标准结果上补一份结构化记录，用来出报告。"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.records = []
        self._t0 = 0.0

    def startTest(self, test):
        self._t0 = time.time()
        super().startTest(test)

    def _rec(self, test, status, message=""):
        # test.id() 形如 cases.test_tags.Tags.test_write_then_read_back，比 str(test) 干净
        self.records.append({
            "suite": test.__class__.__module__,
            "name": test.id(),
            "key": test_key(test.id()),
            "status": status,
            "ms": (time.time() - self._t0) * 1000,
            "message": message,
        })

    def addSuccess(self, test):
        super().addSuccess(test)
        self._rec(test, "pass")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._rec(test, "fail", self._exc_info_to_string(err, test))

    def addError(self, test, err):
        super().addError(test, err)
        self._rec(test, "error", self._exc_info_to_string(err, test))

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self._rec(test, "skip", reason)


class Server:
    """tag_server 子进程：读 READY 拿端口，退出时用 stdin 发 quit 优雅关闭。"""

    def __init__(self, workdir):
        self.workdir = workdir
        self.data_dir = os.path.join(workdir, "data")
        self.lib_dir = os.path.join(workdir, "lib00")
        self.proc = None
        self.port = 0
        self.lines = []

    def start(self, timeout=90):
        os.makedirs(self.lib_dir, exist_ok=True)
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        cmd = [sys.executable, os.path.join(TESTS_DIR, "server_launcher.py"),
               "--data-dir", self.data_dir, "--lib-dir", self.lib_dir]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, env=env, text=True,
                                     encoding="utf-8", errors="replace", bufsize=1,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        q = queue.Queue()

        def pump(stream, tag):
            for line in stream:
                q.put((tag, line.rstrip("\n")))

        threading.Thread(target=pump, args=(self.proc.stdout, "out"), daemon=True).start()
        threading.Thread(target=pump, args=(self.proc.stderr, "err"), daemon=True).start()

        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                tag, line = q.get(timeout=0.5)
            except queue.Empty:
                if self.proc.poll() is not None:
                    break
                continue
            self.lines.append("[%s] %s" % (tag, line))
            if tag == "out" and line.startswith("READY "):
                self.port = int(line.split()[1])
                threading.Thread(target=self._drain, args=(q,), daemon=True).start()
                return self.port
        raise RuntimeError("服务没能启动：\n" + "\n".join(self.lines[-20:]))

    def _drain(self, q):
        while True:
            try:
                tag, line = q.get(timeout=1)
            except queue.Empty:
                if self.proc.poll() is not None:
                    return
                continue
            self.lines.append("[%s] %s" % (tag, line))

    def stop(self):
        if not self.proc:
            return
        try:
            self.proc.stdin.write("quit\n")
            self.proc.stdin.flush()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def apply_known(records, known):
    """把已知缺陷从"本次失败"里摘出来；已知缺陷变绿则记为"该从基线删掉"。"""
    fixed, known_hits = [], []
    for r in records:
        issue = known.get(r["key"])
        if not issue:
            continue
        if r["status"] in ("fail", "error"):
            r["status"] = "known"
            r["issue"] = issue
            known_hits.append(r)
        elif r["status"] == "pass":
            r["fixed_hint"] = True
            fixed.append(r)
    return fixed, known_hits


def main():
    ap = argparse.ArgumentParser(description="PhotoWall 自动化测试")
    ap.add_argument("--suite", action="append", default=[],
                    help="只跑名字里包含该关键字的用例，可重复，如 --suite tags")
    ap.add_argument("--verbose", "-v", action="store_true", help="显示每条请求日志")
    ap.add_argument("--keep", action="store_true", help="保留临时目录（图库/数据目录），便于排查")
    ap.add_argument("--allow-recycle", action="store_true",
                    help="允许真实删除（进回收站）的用例，默认跳过")
    ap.add_argument("--no-video", action="store_true", help="不生成测试视频（省几秒）")
    ap.add_argument("--open", action="store_true", help="跑完用默认浏览器打开报告")
    ap.add_argument("--list", action="store_true", help="只列出用例，不执行")
    ap.add_argument("--report-dir", default=os.path.join(TESTS_DIR, "report"))
    a = ap.parse_args()

    suite = unittest.TestLoader().discover(CASES_DIR, pattern="test_*.py", top_level_dir=TESTS_DIR)

    def flatten(s):
        for t in s:
            if isinstance(t, unittest.TestSuite):
                yield from flatten(t)
            else:
                yield t

    cases = list(flatten(suite))
    if a.suite:
        cases = [c for c in cases if any(k.lower() in str(c).lower() for k in a.suite)]
    if a.list:
        known = load_known()
        for c in cases:
            mark = " [已知缺陷]" if test_key(c.id()) in known else ""
            print(c.id(), mark)
        print("共 %d 条" % len(cases))
        return 0
    if not cases:
        print("没有匹配的用例")
        return 2

    known = load_known()
    workdir = tempfile.mkdtemp(prefix="photowall-test-")
    srv = Server(workdir)
    t_start = time.time()
    result = None
    try:
        port = srv.start()
        base = "http://127.0.0.1:%d" % port
        print("服务已就绪：%s" % base)
        print("临时环境：%s" % workdir)
        if known:
            print("已知缺陷 %d 条（不判失败，见 tests\\known_issues.json）" % len(known))
        print("-" * 72)
        from testlib.client import Client
        context.setup(client=Client(base), workdir=workdir,
                      allow_recycle=a.allow_recycle, with_video=not a.no_video)
        runner = unittest.TextTestRunner(stream=_FilterStream(sys.stdout), verbosity=2,
                                         resultclass=RecordingResult)
        result = runner.run(unittest.TestSuite(cases))
    except Exception as e:
        print("环境没起来：%s" % e)
        return 2
    finally:
        srv.stop()

    elapsed = time.time() - t_start
    fixed, known_hits = apply_known(result.records, known)
    new_bad = [r for r in result.records if r["status"] in ("fail", "error")]
    passed = [r for r in result.records if r["status"] == "pass"]
    skipped = [r for r in result.records if r["status"] == "skip"]

    meta = {
        "target": "PhotoWall tag_server (127.0.0.1:%d)" % srv.port,
        "python": sys.version.split()[0],
        "elapsed": round(elapsed, 1),
        "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t_start)),
        "known": len(known_hits),
        "new_failures": len(new_bad),
        "fixed_hint": [r["key"] for r in fixed],
        "args": {k: v for k, v in vars(a).items() if k != "report_dir"},
    }
    html_path, _ = report.build(result.records, meta, a.report_dir)

    print("-" * 72)
    if new_bad:
        print("新增失败 %d 条：" % len(new_bad))
        for r in new_bad:
            first = (r["message"].strip().splitlines() or [""])[-1]
            print("  ✗ %s  %s" % (r["key"], first[:140]))
    if known_hits:
        print("已知缺陷 %d 条（不算失败）：%s" % (
            len(known_hits), "、".join(r["key"].split(".")[-1] for r in known_hits)))
    if fixed:
        print("↑ %d 条已知缺陷已经变绿，记得从 known_issues.json 删掉：%s" % (
            len(fixed), "、".join(r["key"] for r in fixed)))
    if a.verbose:
        print("请求日志 %d 条" % len(context.api().log))
        for row in context.api().log:
            print("  %-6s %-42s %s %.0fms %s" % (row["method"], row["path"][:42],
                                                 row["status"], row["ms"], row["error"]))
    if srv.lines and new_bad:
        print("服务输出（末 20 行）：")
        for line in srv.lines[-20:]:
            print("  " + line)

    if not a.keep:
        shutil.rmtree(workdir, ignore_errors=True)
    else:
        print("临时环境保留在：%s" % workdir)

    print("\n结果：%d 条用例 ｜ 通过 %d ｜ 新增失败 %d ｜ 已知缺陷 %d ｜ 跳过 %d ｜ 用时 %.1fs" % (
        len(result.records), len(passed), len(new_bad), len(known_hits), len(skipped), elapsed))
    print("报告：%s" % html_path)
    if a.open:
        try:
            webbrowser.open("file:///" + html_path.replace("\\", "/"))
        except Exception:
            pass

    return 0 if not new_bad else 1


if __name__ == "__main__":
    sys.exit(main())