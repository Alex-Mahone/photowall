# -*- coding: utf-8 -*-
"""设置接口 /api/settings：默认值、范围夹取、白名单、落盘、老客户端兼容。"""
import json
import os
import unittest

from testlib import context


class Settings(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = context.api()

    def _get(self):
        return self.c.get("/api/settings").json()

    def _post(self, d):
        r = self.c.post("/api/settings", d)
        self.assertEqual(r.status, 200, r.text[:200])
        return r.json()

    def test_defaults_present(self):
        d = self._get()
        for k in ("thumbSize", "confirmDelete", "hiddenTag", "showHidden", "theme", "pinTree"):
            self.assertIn(k, d, "设置缺少字段 %s" % k)
        self.assertTrue(100 <= d["thumbSize"] <= 360)

    def test_persist_and_read_back(self):
        r = self._post({"theme": "dark", "thumbSize": 240, "confirmDelete": False,
                        "hiddenTag": "私密", "pinTree": True,
                        "view": {"layout": "list", "sortKey": "name", "sortDesc": False}})
        s = r["settings"]
        self.assertEqual(s["theme"], "dark")
        self.assertEqual(s["thumbSize"], 240)
        self.assertFalse(s["confirmDelete"])
        self.assertEqual(self._get()["theme"], "dark")

    def test_settings_written_to_data_dir(self):
        self._post({"theme": "light"})
        p = os.path.join(context.ctx().data_dir, "settings.json")
        self.assertTrue(os.path.isfile(p), "settings.json 没落在数据目录")
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        self.assertEqual(d["theme"], "light")

    def test_thumb_size_clamped(self):
        self.assertEqual(self._post({"thumbSize": 9999})["settings"]["thumbSize"], 360)
        self.assertEqual(self._post({"thumbSize": 1})["settings"]["thumbSize"], 100)
        self.assertEqual(self._post({"thumbSize": "abc"})["settings"]["thumbSize"], 180)

    def test_invalid_theme_falls_back(self):
        self.assertEqual(self._post({"theme": "赛博朋克"})["settings"]["theme"], "system")

    def test_view_layout_whitelist(self):
        s = self._post({"view": {"layout": "mosaic", "sortKey": "不存在的键"}})["settings"]
        self.assertEqual(s["view"]["layout"], "waterfall")
        self.assertEqual(s["view"]["sortKey"], "shot")

    def test_view_kept_when_not_submitted(self):
        self._post({"view": {"layout": "grid"}})
        self._post({"theme": "dark"})
        self.assertEqual(self._get()["view"]["layout"], "grid",
                         "老客户端只交 settings 时，不能把已有布局打回默认")

    def test_bool_fields_normalized(self):
        s = self._post({"confirmDelete": 0, "showHidden": "yes", "pinTree": 1})["settings"]
        self.assertIs(s["confirmDelete"], False)
        self.assertIs(s["showHidden"], True)
        self.assertIs(s["pinTree"], True)

    def test_hidden_tag_length_capped(self):
        s = self._post({"hiddenTag": "标" * 100})["settings"]
        self.assertLessEqual(len(s["hiddenTag"]), 40)