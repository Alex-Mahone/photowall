# -*- coding: utf-8 -*-
"""测试专用服务进程：用独立数据目录启动 tag_server，端口由系统分配。

为什么不直接 `python app\\tag_server.py`：
- 那样会把 tags.db / thumbs / dims.json 写在 app\\ 里，会污染真实程序数据；
- 端口写死 8765，本机已开着的 PhotoWall 会抢不到端口；
- 还会自动打开浏览器。
"""
import argparse
import json
import os
import sys
import threading


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", required=True, help="运行数据目录（tags.db/thumbs 等落这里）")
    ap.add_argument("--lib-dir", required=True, help="初始图库目录")
    a = ap.parse_args()

    data_dir = os.path.abspath(a.data_dir)
    lib_dir = os.path.abspath(a.lib_dir)
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(lib_dir, exist_ok=True)
    os.environ["PHOTOWALL_DATA_DIR"] = data_dir

    # 必须在 import 之前写好 libs.json：tag_server 导入时就会 load_libs() + scan_lib()，
    # 先指向临时图库，避免去遍历真实的 C:\Users\...\Pictures\整理库。
    with open(os.path.join(data_dir, "libs.json"), "w", encoding="utf-8") as f:
        json.dump({"items": [{"name": os.path.basename(lib_dir) or "测试库",
                              "path": lib_dir}], "current": 0}, f, ensure_ascii=False)

    app_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
    sys.path.insert(0, app_dir)
    import tag_server as ts

    ts.init_db()
    srv = ts.ThreadingHTTPServer(("127.0.0.1", 0), ts.Handler)
    srv.daemon_threads = True
    port = srv.server_address[1]
    print("READY %d" % port, flush=True)

    def watchdog():
        for line in sys.stdin:
            if line.strip() in ("quit", "exit"):
                break
        try:
            srv.shutdown()
        except Exception:
            pass

    threading.Thread(target=watchdog, daemon=True).start()
    try:
        srv.serve_forever(poll_interval=0.2)
    finally:
        try:
            srv.server_close()
        except Exception:
            pass


if __name__ == "__main__":
    main()