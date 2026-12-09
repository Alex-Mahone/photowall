# -*- coding: utf-8 -*-
"""视频：Range 播放、首帧缩略图、转码预览未生成时不应报错。"""
import os
import unittest

from testlib import context


class Video(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = context.api()
        cls.lib = context.ctx().new_lib()
        cls.path = cls.lib.p("video") if cls.lib.has_video else None
        cls.size = os.path.getsize(cls.path) if cls.path else 0
        cls.items = {i["path"]: i for i in cls.c.files("all")}

    def setUp(self):
        if not self.lib.has_video:
            self.skipTest("没有 ffmpeg 或测试视频生成失败")

    def _id(self):
        return self.items[self.path]["id"]

    def test_listed_as_video(self):
        it = self.items[self.path]
        self.assertTrue(it["video"])
        self.assertEqual(it["ext"], "MP4")

    def test_full_get_announces_range_support(self):
        r = self.c.get("/video/" + self._id())
        self.assertEqual(r.status, 200)
        self.assertEqual(r.header("accept-ranges"), "bytes")
        self.assertIn("video/", r.header("content-type"))
        self.assertEqual(len(r.body), self.size)

    def test_range_request(self):
        r = self.c.get("/video/" + self._id(), headers={"Range": "bytes=0-99"})
        self.assertEqual(r.status, 206, "视频必须支持 Range，否则拖进度条会从头缓冲")
        self.assertEqual(len(r.body), 100)
        self.assertEqual(r.header("content-range"), "bytes 0-99/%d" % self.size)

    def test_suffix_range(self):
        r = self.c.get("/video/" + self._id(), headers={"Range": "bytes=-256"})
        self.assertEqual(r.status, 206)
        self.assertEqual(len(r.body), 256)
        self.assertTrue(r.header("content-range").endswith("/%d" % self.size))

    def test_range_beyond_end_is_416(self):
        r = self.c.get("/video/" + self._id(),
                       headers={"Range": "bytes=%d-" % (self.size + 1000)})
        self.assertEqual(r.status, 416)
        self.assertEqual(r.header("content-range"), "bytes */%d" % self.size)

    def test_first_frame_thumb(self):
        r = self.c.get("/thumb/" + self._id())
        self.assertEqual(r.status, 200)
        self.assertEqual(r.header("content-type"), "image/jpeg")
        self.assertGreater(len(r.body), 500)

    def test_videopreview_404_before_transcode(self):
        r = self.c.get("/videopreview/" + self._id())
        self.assertEqual(r.status, 404, "还没转码就应 404，让前端退回原文件播放")

    def test_videostat_endpoint_alive(self):
        r = self.c.get("/api/videostat/" + self._id())
        self.assertEqual(r.status, 200)
        self.assertIsInstance(r.json(), dict)