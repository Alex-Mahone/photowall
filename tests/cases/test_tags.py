# -*- coding: utf-8 -*-
"""标签 / 评分 / 备注：写入、读回、覆盖、批量导入。"""
import os
import unittest

from testlib import context


class Tags(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = context.api()
        cls.lib = context.ctx().new_lib()

    def _item(self, key):
        return context.ctx().item_of(self.lib.p(key))

    def test_write_then_read_back(self):
        p = self.lib.p("landscape")
        r = self.c.tag(p, tags=["风景", "2024"], rating=4, note="第一篇")
        self.assertEqual(r.status, 200)
        self.assertTrue(r.json()["ok"])
        it = self._item("landscape")
        self.assertEqual(it["tags"], ["风景", "2024"])
        self.assertEqual(it["rating"], 4)
        self.assertEqual(it["note"], "第一篇")

    def test_export_contains_same_data(self):
        p = self.lib.p("bmp")
        self.c.tag(p, tags=["导出"], rating=3, note="导出检查")
        d = self.c.get("/api/export").json()
        row = d.get(p)
        self.assertIsNotNone(row, "导出里没有刚打的标签")
        self.assertEqual(row["tags"], ["导出"])
        self.assertEqual(row["rating"], 3)

    def test_overwrite_replaces_tags(self):
        p = self.lib.p("portrait")
        self.c.tag(p, tags=["旧"], rating=1)
        self.c.tag(p, tags=["新"], rating=5)
        it = self._item("portrait")
        self.assertEqual(it["tags"], ["新"], "标签应是整体覆盖，不是追加")
        self.assertEqual(it["rating"], 5)

    def test_clear_tags(self):
        p = self.lib.p("png")
        self.c.tag(p, tags=["临时"], rating=2, note="x")
        self.c.tag(p, tags=[], rating=0, note="")
        it = self._item("png")
        self.assertEqual(it["tags"], [])
        self.assertEqual(it["rating"], 0)
        self.assertEqual(it["note"], "")

    def test_unknown_path_rejected(self):
        r = self.c.tag(os.path.join(self.lib.root, "不存在.jpg"), tags=["x"])
        self.assertEqual(r.status, 200)
        d = r.json()
        self.assertFalse(d["ok"])
        self.assertIn("unknown", d.get("error", "").lower())

    def test_bulk_import_only_known_paths(self):
        known = self.lib.p("webp")
        unknown = os.path.join(self.lib.root, "不在库里.jpg")
        r = self.c.post("/api/import", {
            known: {"tags": ["导入"], "rating": 3, "note": "批量"},
            unknown: {"tags": ["不该进来"], "rating": 5},
        })
        self.assertEqual(r.status, 200)
        self.assertEqual(r.json()["imported"], 1, "只有库内文件应被导入")
        it = self._item("webp")
        self.assertEqual(it["tags"], ["导入"])
        d = self.c.get("/api/export").json()
        self.assertNotIn(unknown, d)

    def test_tags_isolated_between_libraries(self):
        """同一路径只在该库里出现，换库后标签不应串到别的文件上。"""
        base = self.lib
        a = context.ctx().new_lib()
        p = a.p("gif")
        self.c.tag(p, tags=["A库"])
        b = context.ctx().new_lib()
        try:
            self.assertNotEqual(os.path.normcase(a.p("gif")), os.path.normcase(b.p("gif")))
            for it in self.c.files("all"):
                self.assertEqual(it["tags"], [], "新库里的文件不应带上一库的标签")
        finally:
            context.ctx().use(base)