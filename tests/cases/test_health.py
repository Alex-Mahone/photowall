# -*- coding: utf-8 -*-
"""服务基本可用性：健康检查、页面下发、数据目录隔离。"""
import os
import unittest

from testlib import context


class Health(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = context.api()

    def test_health_returns_ok(self):
        r = self.c.get("/api/health")
        self.assertEqual(r.status, 200)
        self.assertEqual(r.header("content-type").split(";")[0].strip(), "application/json")
        d = r.json()
        self.assertTrue(d.get("ok"))
        for k in ("db", "html", "files", "thumb_ver", "ffmpeg", "lib", "thumb"):
            self.assertIn(k, d, "健康检查缺少字段 %s" % k)

    def test_health_counts_match_library(self):
        lib = context.ctx().new_lib()
        d = self.c.get("/api/health").json()
        self.assertEqual(d["files"], len(lib.media()))
        self.assertEqual(d["videos"], len(lib.by_ext("mp4")))
        self.assertEqual(d["lib"]["files"], len(lib.media()))

    def test_data_dir_is_isolated(self):
        """测试必须跑在临时数据目录里，绝不能读写真实 tags.db。"""
        d = self.c.get("/api/health").json()
        data = os.path.normcase(os.path.abspath(context.ctx().data_dir))
        self.assertTrue(os.path.normcase(d["db"]).startswith(data),
                        "tags.db 落在 %s，不在临时目录 %s" % (d["db"], data))
        self.assertTrue(os.path.isfile(d["db"]), "tags.db 没有创建")

    def test_index_page_not_cached(self):
        r = self.c.get("/")
        self.assertEqual(r.status, 200)
        self.assertIn("text/html", r.header("content-type"))
        self.assertGreater(len(r.body), 20000, "首页 HTML 体积异常，可能读错了文件")
        cc = r.header("cache-control")
        self.assertIn("no-store", cc, "首页必须禁缓存，否则改完界面重启还是旧页面")

    def test_json_is_utf8(self):
        r = self.c.get("/api/health")
        self.assertIn("utf-8", r.header("content-type").lower())
        r.text  # 能按 utf-8 解码即通过