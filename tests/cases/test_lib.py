# -*- coding: utf-8 -*-
"""图库切换与重扫：多图库、离线库、增删文件后索引是否跟上。"""
import json
import os
import unittest

from testlib import context, fixture


class Library(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = context.api()

    def test_switch_lib_reports_path_and_count(self):
        lib = context.ctx().new_lib()
        d = self.c.get("/api/lib").json()
        self.assertTrue(d["ok"])
        self.assertEqual(os.path.normcase(os.path.abspath(d["path"])),
                         os.path.normcase(os.path.abspath(lib.root)))
        self.assertTrue(d["online"])
        self.assertEqual(d["files"], len(lib.media()))

    def test_switch_counts_scanned_files(self):
        lib = context.ctx().new_lib()
        r = self.c.rescan()
        self.assertEqual(r.status, 200)
        self.assertEqual(r.json()["scanned"], len(lib.media()),
                         "重扫数量与磁盘上的媒体文件数不一致")

    def test_offline_lib_is_not_an_error(self):
        """移动硬盘没插就应是"空库但正常"，不能报错或崩掉。"""
        missing = os.path.join(context.ctx().workdir, "不存在的库")
        r = self.c.switch_lib(missing)
        self.assertEqual(r.status, 200)
        d = r.json()
        self.assertTrue(d["ok"], "库离线时接口报错了：%s" % r.text[:200])
        self.assertFalse(d["online"])
        self.assertEqual(d["files"], 0)
        self.assertEqual(self.c.files("all"), [])

    def test_rescan_picks_up_new_file(self):
        lib = context.ctx().new_lib()
        before = len(self.c.files("all"))
        new_path = os.path.join(lib.root, "01_拍摄照片", "2024春游", "后加的.jpg")
        fixture._img(new_path, (500, 400))
        self.assertEqual(len(self.c.files("all")), before, "不重扫时列表不应变化（有缓存）")
        self.c.rescan()
        after = self.c.files("all")
        self.assertEqual(len(after), before + 1)
        self.assertIn(os.path.normcase(new_path),
                      {os.path.normcase(i["path"]) for i in after})

    def test_rescan_drops_deleted_file(self):
        lib = context.ctx().new_lib()
        victim = lib.p("bmp")
        before = len(self.c.files("all"))
        os.remove(victim)
        self.c.rescan()
        after = self.c.files("all")
        self.assertEqual(len(after), before - 1)
        self.assertNotIn(os.path.normcase(victim), {os.path.normcase(i["path"]) for i in after})

    def test_lib_list_keeps_switched_libraries(self):
        lib = context.ctx().new_lib()
        d = self.c.get("/api/lib").json()
        paths = [os.path.normcase(os.path.abspath(i["path"])) for i in d["items"]]
        self.assertIn(os.path.normcase(os.path.abspath(lib.root)), paths)
        cur = d["items"][d["current"]]
        self.assertTrue(cur["current"])
        self.assertEqual(os.path.normcase(os.path.abspath(cur["path"])),
                         os.path.normcase(os.path.abspath(lib.root)))

    def test_libs_json_persisted_in_data_dir(self):
        lib = context.ctx().new_lib()
        p = os.path.join(context.ctx().data_dir, "libs.json")
        self.assertTrue(os.path.isfile(p), "libs.json 没写到数据目录")
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        paths = [os.path.normcase(os.path.abspath(i["path"])) for i in d["items"]]
        self.assertIn(os.path.normcase(os.path.abspath(lib.root)), paths)