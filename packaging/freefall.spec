# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

root = Path(SPECPATH).parent
datas = [(str(root / "config" / "app_aliases.json"), "config")]
binaries = []
hiddenimports = collect_submodules("freefall") + [
    "sherpa_onnx", "sounddevice", "_sounddevice_data", "onnxruntime", "pypinyin",
    "rapidocr_onnxruntime", "cv2", "mss", "PIL", "win32api", "win32gui",
    "win32con", "pywintypes", "winrt", "winrt.runtime", "winrt.windows.media.ocr",
    "winrt.windows.graphics.imaging", "winrt.windows.graphics.capture",
    "winrt.windows.storage.streams", "winrt.windows.globalization",
]


def optional(collector, package):
    try:
        return collector(package)
    except Exception as exc:
        print(f"Optional hook {package}: {exc}")
        return []


for package in ("sherpa_onnx", "onnxruntime", "rapidocr_onnxruntime", "pypinyin",
                "sounddevice", "_sounddevice_data"):
    datas += optional(collect_data_files, package)
    binaries += optional(collect_dynamic_libs, package)

a = Analysis([str(root / "packaging" / "entrypoint.py")], pathex=[str(root / "src")],
             binaries=binaries, datas=datas, hiddenimports=hiddenimports)


def permitted(entry):
    paths = ["/" + str(p).replace("\\", "/").lower() for p in entry[:2]]
    return not any(marker in path for path in paths for marker in (
        "model.int8.onnx", "sense-voice", "sensevoice", "/.freefall", "/runs/", "/tests/", "delivery_report"
    ))


a.datas = list(filter(permitted, a.datas))
a.binaries = list(filter(permitted, a.binaries))
pyz = PYZ(a.pure)
icon = root / "assets" / "freefall.ico"
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="FreefallWindows",
          console=False, **({"icon": str(icon)} if icon.is_file() else {}))
coll = COLLECT(exe, a.binaries, a.datas, name="FreefallWindows")
