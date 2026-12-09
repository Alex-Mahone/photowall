# -*- coding: utf-8 -*-
"""生成测试用图库：真实图片、GIF、坏图、中文名、视频、非媒体文件都放一份。

每个用例自己拿一个全新图库目录（路径唯一），这样标签/相册等写操作互不干扰，
也不用为了"重置数据库"去动服务的 SQLite 文件。
"""
import os
import subprocess

from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
TESTS_DIR = os.path.dirname(HERE)
SRC_DIR = os.path.dirname(TESTS_DIR)
APP_DIR = os.path.join(SRC_DIR, "app")
FFMPEG = os.path.join(APP_DIR, "ffmpeg.exe")


def _img(path, size, color=(190, 120, 90), text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    im = Image.new("RGB", size, color)
    d = ImageDraw.Draw(im)
    d.rectangle([2, 2, size[0] - 3, size[1] - 3], outline=(255, 255, 255), width=2)
    if text:
        d.text((10, 10), text, fill=(255, 255, 255))
    im.save(path)
    return path


def _gif(path, size=(200, 200), frames=3):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    imgs = []
    for i in range(frames):
        im = Image.new("RGB", size, (30 + i * 60, 90, 200 - i * 40))
        ImageDraw.Draw(im).text((10, 10), "GIF %d" % i, fill=(255, 255, 255))
        imgs.append(im)
    imgs[0].save(path, save_all=True, append_images=imgs[1:], duration=100, loop=0)
    return path


def _broken_jpg(path):
    """模拟传输中断的截断 JPEG：只写前 60% 字节。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    full = os.path.join(os.path.dirname(path), "_full.jpg")
    Image.new("RGB", (1000, 700), (120, 160, 200)).save(full, quality=90)
    with open(full, "rb") as f:
        data = f.read()
    os.remove(full)
    with open(path, "wb") as f:
        f.write(data[:int(len(data) * 0.6)])
    return path


def _video(path, seconds=1):
    exe = FFMPEG if os.path.exists(FFMPEG) else "ffmpeg"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    cmd = [exe, "-y", "-loglevel", "error", "-f", "lavfi",
           "-i", "testsrc=size=320x240:rate=15:duration=%d" % seconds,
           "-pix_fmt", "yuv420p", "-movflags", "+faststart", path]
    try:
        subprocess.run(cmd, check=True, timeout=120,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        return os.path.exists(path) and os.path.getsize(path) > 0
    except Exception:
        return False


class Lib:
    """一个临时图库：目录树 + 已知文件清单。"""

    def __init__(self, root):
        self.root = root
        self.files = {}
        self.has_video = False

    def p(self, key):
        return self.files[key]

    def media(self):
        return [p for p in self.files.values() if os.path.isfile(p)
                and os.path.splitext(p)[1].lower() in MEDIA_EXT]

    def by_ext(self, ext):
        ext = "." + ext.lower().lstrip(".")
        return [p for p in self.files.values() if os.path.splitext(p)[1].lower() == ext]


# 与 tag_server 保持一致（这里独立写一份：测试要能发现"扩展名集合被改坏了"）
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".heic", ".webp", ".bmp", ".tif", ".tiff"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".mts", ".m2ts", ".ts",
             ".wmv", ".flv", ".hevc", ".3gp", ".mpg", ".mpeg"}
MEDIA_EXT = IMAGE_EXT | VIDEO_EXT


def build(root, with_video=True):
    lib = Lib(root)
    f = lib.files
    f["landscape"] = _img(os.path.join(root, "01_拍摄照片", "2024春游", "IMG_0001.jpg"), (1200, 800))
    f["portrait"] = _img(os.path.join(root, "01_拍摄照片", "2024春游", "IMG_0002.jpg"), (600, 1400))
    f["chinese"] = _img(os.path.join(root, "01_拍摄照片", "2024春游", "中文 名字 #1.jpg"), (900, 600))
    f["png"] = _img(os.path.join(root, "01_拍摄照片", "未分类", "portrait.png"), (800, 1200))
    f["webp"] = _img(os.path.join(root, "03_网络素材", "微信", "a.webp"), (400, 300))
    f["gif"] = _gif(os.path.join(root, "03_网络素材", "微信", "b.gif"))
    f["bmp"] = _img(os.path.join(root, "03_网络素材", "站酷", "c.bmp"), (300, 200))
    f["broken"] = _broken_jpg(os.path.join(root, "03_网络素材", "微信", "broken.jpg"))
    if with_video:
        lib.has_video = _video(os.path.join(root, "02_拍摄视频", "2024", "clip.mp4"))
        if lib.has_video:
            f["video"] = os.path.join(root, "02_拍摄视频", "2024", "clip.mp4")
    # 非媒体文件：不应出现在列表里
    f["txt"] = os.path.join(root, "notes.txt")
    with open(f["txt"], "w", encoding="utf-8") as fh:
        fh.write("不是图片")
    f["psd"] = os.path.join(root, "03_网络素材", "微信", "设计稿.psd")
    with open(f["psd"], "wb") as fh:
        fh.write(b"8BPS" + b"\x00" * 64)
    return lib