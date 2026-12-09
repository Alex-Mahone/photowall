# -*- coding: utf-8 -*-
"""输入健壮性：畸形请求应回 4xx / ok:false，而不是把连接打断。

接口只给本机页面用，但页面本身也会发错（比如改前端时漏字段）；
一个坏请求不应该让这次连接直接断掉、也不该在服务端刷一屏 traceback。
"""
import unittest

from testlib import context


class Robustness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = context.api()
        cls.lib = context.ctx().new_lib()

    def _assert_graceful(self, resp, where):
        self.assertIn(resp.status, (200, 400, 422),
                      "%s：服务端没有返回错误码（status=%s %s），请求是被直接断开的"
                      % (where, resp.status, resp.error))
        if resp.status == 200:
            self.assertFalse(resp.json().get("ok", True), "%s：坏输入被当成成功" % where)

    def test_malformed_json(self):
        r = self.c.post("/api/tag", b'{"path": "x", ', headers={"Content-Type": "application/json"})
        self._assert_graceful(r, "畸形 JSON")

    def test_empty_json_body(self):
        r = self.c.post("/api/album", b"", headers={"Content-Type": "application/json"})
        self._assert_graceful(r, "空 body")

    def test_json_array_instead_of_object(self):
        r = self.c.post("/api/settings", b"[1,2,3]", headers={"Content-Type": "application/json"})
        self._assert_graceful(r, "body 是数组")

    def test_bad_rating_type(self):
        r = self.c.tag(self.lib.p("landscape"), tags=["x"], rating="很高")
        self._assert_graceful(r, "rating 传字符串")

    def test_null_body_field(self):
        r = self.c.post("/api/tag", {"path": None, "tags": None, "rating": None, "note": None})
        self._assert_graceful(r, "字段为 null")

    def test_server_survives_all_of_above(self):
        self.c.post("/api/tag", b",,,", headers={"Content-Type": "application/json"})
        r = self.c.get("/api/health")
        self.assertEqual(r.status, 200, "几个坏请求之后服务就不响应了")
        self.assertTrue(r.json()["ok"])