# -*- coding: utf-8 -*-
"""极简 HTTP 客户端：被测服务只在本机 127.0.0.1，用标准库就够，不引第三方依赖。"""
import http.client
import json
import time
import urllib.error
import urllib.request


class Resp:
    def __init__(self, status, headers, body, ms, error=""):
        self.status = status
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.body = body or b""
        self.ms = ms
        self.error = error

    @property
    def text(self):
        return self.body.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.body.decode("utf-8"))

    def header(self, name, default=""):
        return self.headers.get(name.lower(), default)

    def __repr__(self):
        return "<Resp %s %dB %.0fms %s>" % (self.status, len(self.body), self.ms, self.error)


class Client:
    def __init__(self, base):
        self.base = base.rstrip("/")
        self.log = []

    def request(self, method, path, body=None, headers=None, timeout=30):
        h = dict(headers or {})
        data = None
        if body is not None:
            if isinstance(body, (dict, list)):
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                h.setdefault("Content-Type", "application/json")
            elif isinstance(body, bytes):
                data = body
            else:
                data = str(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        t0 = time.time()
        status, hd, raw, err = 0, {}, b"", ""
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                status, hd, raw = r.status, dict(r.getheaders()), r.read()
        except urllib.error.HTTPError as e:
            status, hd, raw = e.code, dict(e.headers), e.read()
        except (urllib.error.URLError, http.client.HTTPException, ConnectionError, OSError) as e:
            # 服务端没回响应就断开（未捕获异常）会走到这里：status 保持 0
            err = "%s: %s" % (type(e).__name__, e)
        ms = (time.time() - t0) * 1000
        self.log.append({"method": method, "path": path, "status": status,
                         "ms": round(ms, 1), "error": err})
        return Resp(status, hd, raw, ms, err)

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.request("POST", path, body if body is not None else {}, **kw)

    def get_json(self, path, **kw):
        r = self.get(path, **kw)
        return r, (r.json() if r.status == 200 and r.body else None)

    def post_json(self, path, body=None, **kw):
        r = self.post(path, body, **kw)
        return r, (r.json() if r.status == 200 and r.body else None)

    # ---- 常用接口的短写法 ----
    def files(self, scope="all"):
        return self.get("/api/files?scope=%s" % scope).json()

    def switch_lib(self, path):
        return self.post("/api/lib", {"path": path})

    def rescan(self):
        return self.post("/api/lib", {"action": "rescan"})

    def tag(self, path, tags=None, rating=None, note=None):
        d = {"path": path, "tags": tags or [], "rating": rating or 0, "note": note or ""}
        return self.post("/api/tag", d)