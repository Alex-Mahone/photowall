# -*- coding: utf-8 -*-
"""PhotoWall 自动化测试程序入口。

做三件事：
1. 在临时目录造一套隔离环境（数据目录 + 图库），起一个真实的 tag_server 子进程；
2. 用标准库 unittest 跑 cases\\ 下的用例，全部通过真实 HTTP 请求完成；
3. 输出控制台摘要 + report\\report.html（可用浏览器直接打开）+ report.json。

用法（在 src 目录下）：
    .venv\\Scripts\\python tests\\run_tests.py
    .venv\\Scripts\\python tests\\run_tests.py --suite tags --verbose
    .venv\\Scripts\\python tests\\run_tests.py --keep          # 保留临时图库便于排查
    .venv\\Scripts\\python tests\\run_tests.py --allow-recycle # 允许跑"真删进回收站"的用例
"""
import argparse
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
CASES_DIR = os.path.join(TESTS_DIR, "cases")
sys.path.insert(0, TESTS_DIR)

from testlib import context, report  # noqa: E402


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
        self.records.append({
            "suite": test.__class__.__module__,
            "name": str(test),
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

    def __init__(self, workdir, log=print):
        self.workdir = workdir
        self.data_dir = os.path.join(workdir, "data")
        self.lib_dir = os.path.join(workdir, "lib00")
        self.proc = None
        self.port = 0
        self.lines = []
        self.log = log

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
                # 把剩余输出继续排空，避免管道写满卡住子进程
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


def main():
    ap = argparse.ArgumentParser(description="PhotoWall 自动化测试")
    ap.add_argument("--suite", action="append", default=[],
                    help="只跑名字里包含该关键字的用例，可重复，如 --suite tags")
    ap.add_argument("--verbose", "-v", action="store_true", help="显示每条请求日志")
    ap.add_argument("--keep", action="store_true", help="保留临时目录（图库/数据目录），便于排查")
    ap.add_argument("--allow-recycle", action="store_true",
                    help="允许真实删除（进回收站）的用例，默认跳过")
    ap.add_argument("--no-video", action="store_true", help="不生成测试视频（省几秒）")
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
        for c in cases:
            print(c)
        print("共 %d 条" % len(cases))
        return 0
    if not cases:
        print("没有匹配的用例")
        return 2

    workdir = tempfile.mkdtemp(prefix="photowall-test-")
    srv = Server(workdir)
    t_start = time.time()
    result = None
    try:
        port = srv.start()
        base = "http://127.0.0.1:%d" % port
        print("服务已就绪：%s" % base)
        print("临时环境：%s" % workdir)
        print("-" * 72)
        context.setup(client=__import__("testlib.client", fromlist=["Client"]).Client(base),
                      workdir=workdir, allow_recycle=a.allow_recycle,
                      with_video=not a.no_video)
        runner = unittest.TextTestRunner(stream=sys.stdout, verbosity=2,
                                         resultclass=RecordingResult)
        result = runner.run(unittest.TestSuite(cases))
    finally:
        srv.stop()

    elapsed = time.time() - t_start
    meta = {
        "target": "PhotoWall tag_server (127.0.0.1:%d)" % srv.port,
        "python": sys.version.split()[0],
        "elapsed": round(elapsed, 1),
        "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t_start)),
        "args": vars(a),
    }
    if result is not None:
        html_path, json_path = report.build(result.records, meta, a.report_dir)
        print("-" * 72)
        print("报告：%s" % html_path)
        if a.verbose:
            print("请求日志 %d 条" % len(context.api().log))
            for row in context.api().log:
                print("  %-6s %-42s %s %.0fms %s" % (row["method"], row["path"][:42],
                                                     row["status"], row["ms"], row["error"]))
        if srv.lines and (result.errors or a.verbose):
            print("服务输出（末 20 行）：")
            for line in srv.lines[-20:]:
                print("  " + line)

    if not a.keep:
        shutil.rmtree(workdir, ignore_errors=True)
    else:
        print("临时环境保留在：%s" % workdir)

    if result is None:
        return 2
    bad = len(result.failures) + len(result.errors)
    print("\n结果：%d 条用例，通过 %d，失败/异常 %d，跳过 %d，用时 %.1fs" % (
        result.testsRun, result.testsRun - bad - len(result.skipped), bad,
        len(result.skipped), elapsed))
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())