# -*- coding: utf-8 -*-
"""安全边界：跨站请求拦截、路径穿越、切换图库后旧 id 失效。"""
import os
import unittest

from testlib import context


class Security(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = context.api()
        cls.port = int(cls.c.base.rsplit(":", 1)[1])

    def test_post_without_json_content_type_rejected(self):
        r = self.c.post("/api/tag", b'{"path":"x"}',
                        headers={"Content-Type": "text/plain"})
        self.assertEqual(r.status, 403, "非 JSON 的简单请求必须拒掉（防跨站打本机接口）")

    def test_post_with_default_form_content_type_rejected(self):
        r = self.c.post("/api/settings", b'theme=dark',
                        headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(r.status, 403)

    def test_foreign_origin_rejected(self):
        r = self.c.post("/api/settings", {"theme": "dark"},
                        headers={"Origin": "http://evil.example.com"})
        self.assertEqual(r.status, 403)

    def test_same_origin_allowed(self):
        for origin in ("http://127.0.0.1:%d" % self.port,
                       "http://localhost:%d" % self.port):
            r = self.c.post("/api/settings", {"theme": "system"},
                            headers={"Origin": origin})
            self.assertEqual(r.status, 200, "同源请求被误杀：%s" % origin)

    def test_traversal_in_media_paths(self):
        for url in ("/thumb/..%2F..%2Fapp%2Ftag_server.py",
                    "/preview/..%2F..%2Fapp%2Ftags.db",
                    "/video/..%2F..%2F..%2FWindows%2Fwin.ini",
                    "/gifthumb/..%2F..%2Fapp%2Ftag_gallery.html"):
            r = self.c.get(url)
            self.assertIn(r.status, (400, 404), "路径穿越没被挡住：%s -> %d" % (url, r.status))

    def test_old_ids_invalid_after_switching_lib(self):
        a = context.ctx().new_lib()
        old_id = {i["path"]: i["id"] for i in self.c.files("all")}[a.p("landscape")]
        context.ctx().new_lib()
        self.assertEqual(self.c.get("/thumb/" + old_id).status, 404,
                         "换库后旧 id 仍能取到缩略图，说明 IDMAP 没重建")

    def test_exif_unknown_id_404(self):
        self.assertEqual(self.c.get("/api/exif/deadbeefdeadbeef").status, 404)

    def test_unknown_api_path_404(self):
        self.assertEqual(self.c.get("/api/nope").status, 404)

    def test_health_does_not_leak_other_paths(self):
        d = self.c.get("/api/health").json()
        data = os.path.normcase(os.path.abspath(context.ctx().data_dir))
        self.assertTrue(os.path.normcase(d["db"]).startswith(data))