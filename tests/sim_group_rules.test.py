# -*- coding: utf-8 -*-
"""相似组规则回归：横向 dHash 撞哈希的同号图，必须再通过纵向哈希/均值哈希/宽高比校验。"""
import os
import sys
import tempfile
import unittest

from PIL import Image, ImageDraw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
_old_data = os.environ.get("PHOTOWALL_DATA_DIR")
_tmp = tempfile.TemporaryDirectory(prefix="pw_sim_rules_")
os.environ["PHOTOWALL_DATA_DIR"] = _tmp.name
import tag_server as ts  # noqa: E402
if _old_data is None:
    os.environ.pop("PHOTOWALL_DATA_DIR", None)
else:
    os.environ["PHOTOWALL_DATA_DIR"] = _old_data


def _gradient(w, h, vertical=False):
    """横向渐变图：横向梯度对整体的上下明暗变化不敏感，专门用来制造横向 dHash 撞车。"""
    im = Image.new("RGB", (w, h), "black")
    px = im.load()
    for y in range(h):
        k = (1.0 - 0.85 * y / max(1, h - 1)) if vertical else 1.0
        for x in range(w):
            v = int(255 * x / max(1, w - 1) * k)
            px[x, y] = (v, v, v)
    return im


class SimGroupRulesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._old_thumbs = ts.THUMBS
        cls._old_files = ts.FILES
        cls._old_ph = ts._ph
        cls._old_origd = ts._origd
        cls._old_hidden = ts.SIM.get("hidden")
        cls.td = tempfile.TemporaryDirectory(prefix="pw_sim_rules_thumbs_")
        cls.thumbs = os.path.join(cls.td.name, "thumbs")
        os.makedirs(cls.thumbs, exist_ok=True)
        ts.THUMBS = cls.thumbs
        ts._origd = {}
        ts.SIM["hidden"] = set()

    @classmethod
    def tearDownClass(cls):
        ts.THUMBS = cls._old_thumbs
        ts.FILES = cls._old_files
        ts._ph = cls._old_ph
        ts._origd = cls._old_origd
        ts.SIM["hidden"] = cls._old_hidden or set()
        cls.td.cleanup()

    def _path(self, name):
        return os.path.join("C:\\fake_library", name)

    def _thumb(self, path, im):
        im.save(os.path.join(self.thumbs, ts.fid(path) + ".jpg"), quality=95)

    def test_false_horizontal_collision_is_rejected(self):
        paths = [
            self._path("a.jpg"),
            self._path("b.jpg"),
            self._path("vertical_collision.jpg"),
            self._path("wide_collision.jpg"),
        ]
        base = _gradient(560, 374)
        self._thumb(paths[0], base)
        self._thumb(paths[1], base)
        self._thumb(paths[2], _gradient(560, 374, vertical=True))
        self._thumb(paths[3], _gradient(800, 300))
        ts.FILES = paths
        ts._ph = {p: ts._dh64(os.path.join(self.thumbs, ts.fid(p) + ".jpg")) for p in paths}
        # 四张横向 dHash 完全相同；只有前两张在纵向结构/宽高比上也相似
        self.assertEqual(len({ts._ph[p] for p in paths}), 1)
        groups = ts.sim_groups()
        self.assertEqual(len(groups), 1)
        self.assertEqual(set(groups[0]), set(paths[:2]))

    def test_real_burst_still_groups(self):
        paths = [self._path("burst_1.jpg"), self._path("burst_2.jpg"), self._path("burst_3.jpg")]
        base = Image.new("RGB", (560, 374), (60, 80, 100))
        d = ImageDraw.Draw(base)
        d.rectangle((60, 40, 470, 300), fill=(220, 200, 120))
        d.ellipse((220, 100, 330, 210), fill=(40, 40, 40))
        for i, p in enumerate(paths):
            im = base.copy()
            ImageDraw.Draw(im).line((100 + i * 2, 50, 300 + i * 2, 320), fill=(10, 10, 10), width=2)
            self._thumb(p, im)
        ts.FILES = paths
        ts._ph = {p: ts._dh64(os.path.join(self.thumbs, ts.fid(p) + ".jpg")) for p in paths}
        groups = ts.sim_groups()
        self.assertEqual(len(groups), 1)
        self.assertEqual(set(groups[0]), set(paths))


if __name__ == "__main__":
    unittest.main(verbosity=2)