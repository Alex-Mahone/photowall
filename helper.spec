# -*- mode: python ; coding: utf-8 -*-
"""transcode_helper 打包配置：视频缩略图转码 + mpv 启动控制的独立进程。
必须在 build.spec 之前打，产物被主 spec 的 datas 引用。"""
import os

ROOT = SPECPATH

a = Analysis(
    [os.path.join(ROOT, 'app', 'transcode_helper.py')],
    pathex=[os.path.join(ROOT, 'app')],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'numpy', 'pandas'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='transcode_helper',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='transcode_helper',
)
