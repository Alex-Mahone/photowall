# -*- coding: utf-8 -*-
"""删除：非法目标拒绝、批量上限、真删（默认跳过，需 --allow-recycle）。"""
import os
import unittest

from testlib import context


class Delete(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = context.api()
        cls.lib = context.ctx().new_lib()

    def test_unknown_path_rejected(self):
        r = self.c.post("/api/delete", {"path": os.path.join(self.lib.root, "没有这个.jpg")})
        self.assertEqual(r.status, 200)
        d = r.json()
        self.assertFalse(d["ok"])
        self.assertIn("不存在", d.get("error", ""))

    def test_path_outside_library_rejected(self):
        """库外文件哪怕真实存在也不能删——防止前端传错路径把系统文件送进回收站。"""
        outsider = self.lib.p("txt")
        self.assertTrue(os.path.isfile(outsider))
        r = self.c.post("/api/delete", {"path": outsider})
        self.assertFalse(r.json()["ok"])
        self.assertTrue(os.path.isfile(outsider), "库外文件被删掉了")

    def test_batch_capped_at_ten(self):
        fake = [os.path.join(self.lib.root, "假文件%02d.jpg" % i) for i in range(12)]
        r = self.c.post("/api/delete_batch", {"paths": fake})
        d = r.json()
        self.assertTrue(d["ok"])
        self.assertEqual(d["count"], 0)
        self.assertEqual(len(d["failed"]), 10, "每批最多处理 10 个，超出的应留到下一批")

    def test_batch_rejects_paths_outside_library(self):
        before = len(self.c.files("all"))
        r = self.c.post("/api/delete_batch",
                        {"paths": [self.lib.p("txt"), os.path.join(self.lib.root, "x.jpg")]})
        d = r.json()
        self.assertEqual(d["count"], 0)
        self.assertEqual(len(d["failed"]), 2)
        self.assertEqual(len(self.c.files("all")), before)

    @unittest.skipUnless(context.ctx().allow_recycle,
                         "真实删除会进回收站，默认关闭；加 --allow-recycle 才跑")
    def test_real_delete_moves_to_recycle_bin(self):
        p = self.lib.p("gif")
        self.c.tag(p, tags=["待删"], rating=1)
        fid_ = {i["path"]: i["id"] for i in self.c.files("all")}[p]
        r = self.c.post("/api/delete", {"path": p})
        d = r.json()
        self.assertTrue(d["ok"], d)
        self.assertFalse(os.path.exists(p), "文件没被移走")
        self.assertNotIn(p, {i["path"] for i in self.c.files("all")}, "删除后列表里还有它")
        self.assertNotIn(p, self.c.get("/api/export").json(), "删除后标签行没清")
        self.assertEqual(self.c.get("/thumb/" + fid_).status, 404)