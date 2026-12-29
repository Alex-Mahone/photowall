# -*- mode: python ; coding: utf-8 -*-
"""PhotoWall 主程序打包配置（onedir）。在仓库根目录执行：pyinstaller build.spec"""
import os
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

ROOT = SPECPATH
APP = os.path.join(ROOT, 'app')
HELPER = os.path.join(ROOT, 'build', 'helper_dist', 'transcode_helper')

datas = [
    (os.path.join(APP, 'tag_gallery.html'), '.'),
    (os.path.join(APP, 'share_page.html'), '.'),
    (os.path.join(APP, 'photowall.ico'), '.'),
    (os.path.join(APP, 'mpv'), 'mpv'),
    (HELPER, 'transcode_helper'),
]
datas += collect_data_files('pillow_heif')
# RAW 真解码（LibRaw）：rawpy 把 raw_r.dll / vcomp140.dll 放在包目录里，必须一起带上
datas += collect_data_files('rawpy')
RAWBIN = collect_dynamic_libs('rawpy')
# 本地 AI 搜索：RapidOCR 自带 PP-OCRv6 ONNX 模型与配置必须随包；onnxruntime/cv2/tokenizers 由钩子收原生库
datas += collect_data_files('rapidocr', excludes=['**/*.pyi', '**/*.pyc', '**/pytorch/**'])

a = Analysis(
    [os.path.join(APP, 'desktop_app.py')],
    pathex=[APP],
    binaries=RAWBIN,
    datas=datas,
    hiddenimports=['pillow_heif', 'pillow_heif.HeifImagePlugin', 'rawpy', 'rawpy._rawpy', 'numpy', 'ai_search', 'rapidocr', 'onnxruntime', 'tokenizers', 'cv2'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'matplotlib', 'scipy', 'pandas'],   # numpy 留给 rawpy
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='PhotoWall',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[os.path.join(APP, 'photowall.ico')],
    version=os.path.join(ROOT, 'version_info.txt'),
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='PhotoWall',
)
