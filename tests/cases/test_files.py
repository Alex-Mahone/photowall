# -*- coding: utf-8 -*-
"""文件列表接口 /api/files：字段契约、分类、作用域筛选、排序、中文名。"""
import hashlib
import os
import unittest

from testlib import context


def fid(path):
    return hashlib.sha1(path.encode("utf-8")).hexdigest()[:16]


class FilesApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = context.api()
        cls.lib = context.ctx().new_lib()
        cls.items = cls.c.files("all")
        cls.by_path = {os.path.normcase(i["path"]): i for i in cls.items}

    def test_media_count_matches_disk(self):
        self.assertEqual(len(self.items), len(self.lib.media()))
        names = {os.path.normcase(i["path"]) for i in self.items}
        for p in self.lib.media():
            self.assertIn(os.path.normcase(p), names, "磁盘上有但列表里没有：%s" % p)

    def test_non_media_excluded(self):
        names = {os.path.normcase(i["path"]) for i in self.items}
        self.assertNotIn(os.path.normcase(self.lib.p("txt")), names)
        self.assertNotIn(os.path.normcase(self.lib.p("psd")), names)

    def test_item_schema(self):
        it = self.by_path[os.path.normcase(self.lib.p("landscape"))]
        for k in ("id", "name", "path", "rel", "cat", "ext", "mb", "mt", "ct",
                  "tags", "rating", "note", "w", "h", "video", "dur", "vc", "hdr"):
            self.assertIn(k, it, "列表项缺少字段 %s" % k)
        self.assertIsInstance(it["tags"], list)
        self.assertIsInstance(it["rating"], int)
        self.assertIsInstance(it["mb"], (int, float))
        self.assertIsInstance(it["video"], bool)

    def test_id_is_stable_hash_prefix(self):
        for p in (self.lib.p("landscape"), self.lib.p("chinese"), self.lib.p("gif")):
            it = self.by_path[os.path.normcase(p)]
            self.assertEqual(it["id"], fid(p), "id 算法变了，前端缓存与缩略图会整库失效")
            self.assertEqual(len(it["id"]), 16)

    def test_rel_uses_forward_slash(self):
        for it in self.items:
            self.assertNotIn("\\", it["rel"], "rel 必须是 / 分隔：%s" % it["rel"])
            self.assertFalse(it["rel"].startswith("/") or ".." in it["rel"], it["rel"])
        self.assertEqual(self.by_path[os.path.normcase(self.lib.p("landscape"))]["rel"],
                         "01_拍摄照片/2024春游/IMG_0001.jpg")

    def test_cat_mapping(self):
        self.assertEqual(self.by_path[os.path.normcase(self.lib.p("landscape"))]["cat"],
                         "01_拍摄照片/2024春游")
        self.assertEqual(self.by_path[os.path.normcase(self.lib.p("webp"))]["cat"],
                         "网络素材/微信")
        self.assertEqual(self.by_path[os.path.normcase(self.lib.p("gif"))]["cat"],
                         "网络素材/微信")

    def test_ext_is_upper_without_dot(self):
        self.assertEqual(self.by_path[os.path.normcase(self.lib.p("landscape"))]["ext"], "JPG")
        self.assertEqual(self.by_path[os.path.normcase(self.lib.p("webp"))]["ext"], "WEBP")
        self.assertEqual(self.by_path[os.path.normcase(self.lib.p("bmp"))]["ext"], "BMP")

    def test_unicode_name_survives(self):
        it = self.by_path[os.path.normcase(self.lib.p("chinese"))]
        self.assertEqual(it["name"], "中文 名字 #1.jpg")

    def test_size_matches_filesystem(self):
        for key in ("landscape", "webp", "bmp"):
            p = self.lib.p(key)
            it = self.by_path[os.path.normcase(p)]
            self.assertAlmostEqual(it["mb"], round(os.path.getsize(p) / 1048576, 2), places=2)

    def test_video_flag(self):
        if not self.lib.has_video:
            self.skipTest("没有生成测试视频")
        it = self.by_path[os.path.normcase(self.lib.p("video"))]
        self.assertTrue(it["video"])
        for key in ("landscape", "gif", "webp"):
            self.assertFalse(self.by_path[os.path.normcase(self.lib.p(key))]["video"])

    def test_scope_photos_filters_tops(self):
        items = self.c.files("photos")
        tops = {it["cat"].split("/")[0] for it in items}
        self.assertTrue(tops <= {"01_拍摄照片", "02_拍摄视频", "04_其他视频"}, tops)
        self.assertEqual(len(items), 5 if self.lib.has_video else 4)

    def test_scope_assets_only_network(self):
        items = self.c.files("assets")
        self.assertTrue(items, "网络素材视图不该是空的")
        for it in items:
            self.assertTrue(it["cat"].startswith("网络素材/"), it["cat"])

    def test_default_scope_is_assets(self):
        r = self.c.get("/api/files")
        self.assertEqual(len(r.json()), len(self.c.files("assets")))

    def test_unknown_scope_falls_back_to_all(self):
        self.assertEqual(len(self.c.files("nonsense")), len(self.items))

    def test_items_sorted_by_path(self):
        rels = [i["rel"] for i in self.items]
        self.assertEqual(rels, sorted(rels), "列表顺序应与磁盘扫描顺序一致（路径升序）")

    def test_repeat_request_is_consistent(self):
        again = self.c.files("all")
        self.assertEqual([i["id"] for i in again], [i["id"] for i in self.items])