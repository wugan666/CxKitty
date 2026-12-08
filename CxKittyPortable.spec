# -*- mode: python ; coding: utf-8 -*-

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, copy_metadata


datas = [("webui", "webui")]
binaries = []
hiddenimports = [
    "main",
    "config",
    "course_runner",
    "runtime_progress",
    "Crypto.Cipher.AES",
    "Crypto.Cipher._raw_aes",
    "Crypto.Cipher._raw_cbc",
    "Crypto.Util.Padding",
    "cv2",
    "ddddocr",
    "lxml.etree",
    "lxml._elementpath",
    "onnxruntime.capi._pybind_state",
    "onnxruntime.capi.onnxruntime_pybind11_state",
]

datas += collect_data_files("ddddocr", include_py_files=False)
binaries += collect_dynamic_libs("onnxruntime")

for distribution in ("openai", "ddddocr", "dataclasses-json"):
    try:
        datas += copy_metadata(distribution)
    except Exception:
        pass

analysis = Analysis(
    ["portable_entry.py"],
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
pyz = PYZ(analysis.pure)

exe = EXE(
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="CxKitty",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

collection = COLLECT(
    exe,
    analysis.binaries,
    analysis.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="CxKitty",
)
