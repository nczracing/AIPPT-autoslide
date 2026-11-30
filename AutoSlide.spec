# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all

datas = [('ui', 'ui'), ('core', 'core'), ('settings_module', 'settings_module'), ('utils', 'utils'), ('configs/settings.example.json', 'configs'), ('resources', 'resources')]
binaries = []
hiddenimports = ['PyQt6.QtCore', 'PyQt6.QtWidgets', 'PyQt6.QtGui', 'pptx', 'PIL', 'lxml', 'PyPDF2']
tmp_ret = collect_all('pptx')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]

# PyPDF2 是纯 Python 包，仅写 hiddenimports 不会真正收集其模块树；
# 用 collect_all 确保 _internal/PyPDF2 整包打入，供 doc_parser 的 PDF 解析使用。
tmp_pdf = collect_all('PyPDF2')
datas += tmp_pdf[0]; binaries += tmp_pdf[1]; hiddenimports += tmp_pdf[2]


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='AutoSlide',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='AutoSlide',
)
