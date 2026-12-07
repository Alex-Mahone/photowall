# -*- mode: python ; coding: utf-8 -*-
"""PhotoWall 主程序打包配置（onedir）。在仓库根目录执行：pyinstaller build.spec"""
import os
from PyInstaller.utils.hooks import collect_data_files

ROOT = SPECPATH
APP = os.path.join(ROOT, 'app')
HELPER = os.path.join(ROOT, 'build', 'helper_dist', 'transcode_helper')

datas = [
    (os.path.join(APP, 'tag_gallery.html'), '.'),
    (os.path.join(APP, 'photowall.ico'), '.'),
    (os.path.join(APP, 'mpv'), 'mpv'),
    (HELPER, 'transcode_helper'),
]
datas += collect_data_files('pillow_heif')

a = Analysis(
    [os.path.join(APP, 'desktop_app.py')],
    pathex=[APP],
    binaries=[],
    datas=datas,
    hiddenimports=['pillow_heif', 'pillow_heif.HeifImagePlugin'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'matplotlib', 'numpy', 'scipy', 'pandas'],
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
