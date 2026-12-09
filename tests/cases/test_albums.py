# -*- coding: utf-8 -*-
"""相册（集合）：建/改名/加图/移图/换封面/删除。"""
import unittest

from testlib import context


class Albums(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = context.api()
        cls.lib = context.ctx().new_lib()

    def _album(self, aid):
        d = self.c.get("/api/albums").json()
        for a in d["albums"]:
            if a["id"] == aid:
                return a
        return None

    def _create(self, name, paths=None):
        r = self.c.post("/api/album", {"action": "create", "name": name,
                                       "paths": paths or []})
        self.assertEqual(r.status, 200)
        d = r.json()
        self.assertTrue(d["ok"], d)
        return d["id"]

    def test_create_with_paths(self):
        aid = self._create("春游", [self.lib.p("landscape"), self.lib.p("portrait")])
        a = self._album(aid)
        self.assertIsNotNone(a, "创建后相册清单里找不到")
        self.assertEqual(a["name"], "春游")
        self.assertEqual(a["count"], 2)
        self.assertTrue(a["cover"], "有图时封面不应为空")
        self.assertTrue(a["cover_ok"])

    def test_create_requires_name(self):
        r = self.c.post("/api/album", {"action": "create", "name": "   "})
        self.assertEqual(r.status, 200)
        self.assertFalse(r.json()["ok"])

    def test_add_and_remove_paths(self):
        aid = self._create("素材组", [self.lib.p("webp")])
        self.c.post("/api/album", {"action": "add", "id": aid, "paths": [self.lib.p("gif")]})
        self.assertEqual(self._album(aid)["count"], 2)
        self.c.post("/api/album", {"action": "remove", "id": aid, "paths": [self.lib.p("webp")]})
        self.assertEqual(self._album(aid)["count"], 1)

    def test_remove_cover_falls_back(self):
        aid = self._create("封面组", [self.lib.p("bmp"), self.lib.p("png")])
        cover = self._album(aid)["cover"]
        self.assertTrue(cover)
        # 把当前封面那张移出，剩下那张应自动接任
        self.c.post("/api/album", {"action": "remove", "id": aid,
                                   "paths": [self.lib.p("bmp")]})
        a = self._album(aid)
        self.assertEqual(a["count"], 1)
        self.assertTrue(a["cover"], "封面被移出后应换一张，不能留空壳")
        self.assertNotEqual(a["cover"], cover)

    def test_cover_action_rejects_outside_lib(self):
        aid = self._create("换封面", [self.lib.p("landscape")])
        r = self.c.post("/api/album", {"action": "cover", "id": aid,
                                       "path": self.lib.p("txt")})
        self.assertEqual(r.status, 200)
        self.assertFalse(r.json()["ok"], "非图库文件不该能当封面")

    def test_cover_action_accepts_lib_file(self):
        aid = self._create("换封面2", [self.lib.p("landscape"), self.lib.p("portrait")])
        r = self.c.post("/api/album", {"action": "cover", "id": aid,
                                       "path": self.lib.p("portrait")})
        self.assertTrue(r.json()["ok"])
        self.assertTrue(self._album(aid)["cover"])

    def test_rename(self):
        aid = self._create("旧名")
        r = self.c.post("/api/album", {"action": "rename", "id": aid, "name": "新名"})
        self.assertTrue(r.json()["ok"])
        self.assertEqual(self._album(aid)["name"], "新名")

    def test_delete_album(self):
        aid = self._create("待删除", [self.lib.p("gif")])
        r = self.c.post("/api/album", {"action": "delete", "id": aid})
        self.assertTrue(r.json()["ok"])
        self.assertIsNone(self._album(aid))

    def test_unknown_action(self):
        r = self.c.post("/api/album", {"action": "explode", "id": 1})
        self.assertEqual(r.status, 200)
        self.assertFalse(r.json()["ok"])

    def test_missing_id(self):
        r = self.c.post("/api/album", {"action": "rename", "name": "x"})
        self.assertFalse(r.json()["ok"])

    def test_long_name_truncated(self):
        aid = self._create("超" * 200)
        self.assertLessEqual(len(self._album(aid)["name"]), 80)