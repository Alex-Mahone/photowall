# -*- coding: utf-8 -*-
"""用例共享的运行上下文：由 run_tests.py 注入，用例里用 context.ctx() 取。"""
import os

from testlib import fixture


class Context:
    def __init__(self, client, workdir, allow_recycle=False, with_video=True):
        self.client = client
        self.workdir = workdir          # 本次运行的临时目录（数据目录/图库都在这下面）
        self.data_dir = os.path.join(workdir, "data")
        self.allow_recycle = allow_recycle
        self.with_video = with_video
        self._n = 0

    def new_lib(self, with_video=None):
        """建一个全新图库并切过去；返回 Lib（含 root 与各逻辑文件名）。"""
        self._n += 1
        root = os.path.join(self.workdir, "lib%02d" % self._n)
        lib = fixture.build(root, self.with_video if with_video is None else with_video)
        r = self.client.switch_lib(root)
        data = r.json() if r.status == 200 and r.body else {}
        if not data.get("ok"):
            raise RuntimeError("切换测试图库失败：%s %s" % (r, r.text[:300]))
        self.current = lib
        return lib

    def use(self, lib):
        """切回指定图库（用例中途换过库时复原，避免影响同类后续用例）。"""
        r = self.client.switch_lib(lib.root)
        if not (r.status == 200 and r.json().get("ok")):
            raise RuntimeError("切回图库失败：%s" % lib.root)
        self.current = lib
        return lib

    def item_of(self, path, scope="all"):
        for it in self.client.files(scope):
            if it["path"] == path:
                return it
        return None


_CTX = None


def setup(**kw):
    global _CTX
    _CTX = Context(**kw)
    return _CTX


def ctx():
    if _CTX is None:
        raise RuntimeError("测试上下文未初始化")
    return _CTX


def api():
    return ctx().client