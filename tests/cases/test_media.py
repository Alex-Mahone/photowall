# -*- coding: utf-8 -*-
"""缩略图、大图预览、GIF 动图缩略、EXIF、尺寸缓存。"""
import io
import time
import unittest

from PIL import Image

from testlib import context


class Media(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = context.api()
        cls.lib = context.ctx().new_lib()
        cls.items = {i["path"]: i for i in cls.c.files("all")}

    def _id(self, key):
        return self.items[self.lib.p(key)]["id"]

    def test_thumb_is_small_jpeg(self):
        r = self.c.get("/thumb/" + self._id("landscape"))
        self.assertEqual(r.status, 200)
        self.assertEqual(r.header("content-type"), "image/jpeg")
        im = Image.open(io.BytesIO(r.body))
        self.assertLessEqual(max(im.size), 560, "缩略图超过 560 上限")

    def test_thumb_keeps_aspect_ratio(self):
        im = Image.open(io.BytesIO(self.c.get("/thumb/" + self._id("landscape")).body))
        ratio = im.size[0] / im.size[1]
        self.assertAlmostEqual(ratio, 1200 / 800, delta=0.02)
        pim = Image.open(io.BytesIO(self.c.get("/thumb/" + self._id("portrait")).body))
        self.assertAlmostEqual(pim.size[0] / pim.size[1], 600 / 1400, delta=0.02)

    def test_thumb_cached_with_long_max_age(self):
        first = self.c.get("/thumb/" + self._id("png"))
        second = self.c.get("/thumb/" + self._id("png"))
        self.assertEqual(first.body, second.body, "两次缩略图内容应一致")
        self.assertIn("max-age", first.header("cache-control"))

    def test_thumb_converts_png_to_jpeg(self):
        r = self.c.get("/thumb/" + self._id("png"))
        self.assertEqual(r.header("content-type"), "image/jpeg")
        self.assertTrue(r.body.startswith(b"\xff\xd8"), "PNG 缩略图应输出 JPEG")

    def test_broken_jpeg_still_gets_thumb(self):
        """截断的图片不能变成 500，至少给张占位图。"""
        r = self.c.get("/thumb/" + self._id("broken"))
        self.assertEqual(r.status, 200)
        Image.open(io.BytesIO(r.body)).verify()

    def test_thumb_unknown_id_404(self):
        self.assertEqual(self.c.get("/thumb/0123456789abcdef").status, 404)

    def test_preview_capped_and_decodable(self):
        r = self.c.get("/preview/" + self._id("landscape"))
        self.assertEqual(r.status, 200)
        im = Image.open(io.BytesIO(r.body))
        self.assertLessEqual(max(im.size), 2200)
        self.assertIn("max-age", r.header("cache-control"))

    def test_preview_unknown_id_404(self):
        self.assertEqual(self.c.get("/preview/ffffffffffffffff").status, 404)

    def test_gifthumb_returns_gif(self):
        r = self.c.get("/gifthumb/" + self._id("gif"))
        self.assertEqual(r.status, 200)
        self.assertEqual(r.header("content-type"), "image/gif")
        self.assertTrue(r.body.startswith(b"GIF8"))

    def test_exif_endpoint(self):
        r = self.c.get("/api/exif/" + self._id("landscape"))
        self.assertEqual(r.status, 200)
        self.assertIsInstance(r.json(), dict)

    def test_dims_filled_for_all_images(self):
        ctx = context.ctx()
        lib = ctx.new_lib()
        media = lib.media()
        deadline = time.time() + 25
        have = 0
        while time.time() < deadline:
            d = self.c.get("/api/dimstat").json()
            have = d["have"]
            if have >= len(media) and not d["busy"]:
                break
            time.sleep(0.4)
        self.assertGreaterEqual(have, len(media), "有图始终没量到比例，瀑布流会先按 4:3 占位")
        self.c.rescan()
        items = {i["path"]: i for i in self.c.files("all")}
        it = items[lib.p("landscape")]
        self.assertGreater(it["w"], 0)
        self.assertGreater(it["h"], 0)
        self.assertAlmostEqual(it["w"] / it["h"], 1.5, delta=0.05)