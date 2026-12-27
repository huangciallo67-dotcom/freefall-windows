# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

root = Path(SPECPATH).parent
datas = [(str(root / "config" / "app_aliases.json"), "config")]
silero_vad = root / "packaging" / "vendor" / "silero_vad.onnx"
if silero_vad.is_file():
    datas.append((str(silero_vad), "models"))
binaries = []
hiddenimports = collect_submodules("freefall") + [
    "comtypes", "comtypes.automation",
    "sherpa_onnx", "sounddevice", "_sounddevice_data", "onnxruntime", "pypinyin",
    "rapidocr_onnxruntime", "cv2", "mss", "PIL", "win32api", "win32gui",
    "win32con", "pywintypes", "winrt", "winrt.runtime", "winrt.windows.media.ocr",
    "winrt.windows.graphics.imaging", "winrt.windows.graphics.capture",
    "winrt.system",
    "winrt.windows.foundation",
    "winrt.windows.foundation.collections",
    "winrt.windows.graphics",
    "winrt.windows.graphics.capture.interop",
    "winrt.windows.graphics.directx",
    "winrt.windows.graphics.directx.direct3d11",
    "winrt.windows.graphics.directx.direct3d11.interop",
    "winrt.windows.storage.streams",
    "winrt.windows.globalization",
    "winrt.windows.security.cryptography",
    "mcp",
    "mcp.server",
    "mcp.server.fastmcp",
    "mcp.server.fastmcp.server",
    "mcp.types",
    "starlette",
    "starlette.responses",
    "sse_starlette",
    "uvicorn",
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
    "pydantic",
    "pydantic_core",
    "pydantic_settings",
    "annotated_types",
    "typing_extensions",
    "httpx",
    "httpx_sse",
    "httpcore",
    "h11",
    "idna",
    "certifi",
    "sniffio",
    "anyio",
    "anyio._backends._asyncio",
    "jsonschema",
    "jsonschema_specifications",
    "referencing",
    "python_multipart",
    "tomllib",
]


def optional(collector, package):
    try:
        return collector(package)
    except Exception as exc:
        print(f"Optional hook {package}: {exc}")
        return []


for winrt_ns in (
    "winrt.runtime",
    "winrt.system",
    "winrt.windows.foundation",
    "winrt.windows.graphics.capture",
    "winrt.windows.graphics.directx",
    "winrt.windows.graphics.imaging",
    "winrt.windows.media.ocr",
    "winrt.windows.storage.streams",
    "winrt.windows.globalization",
    "winrt.windows.security.cryptography",
):
    hiddenimports += optional(collect_submodules, winrt_ns)
hiddenimports += optional(collect_submodules, "mcp")
for package in ("winrt", "sherpa_onnx", "onnxruntime", "rapidocr_onnxruntime", "pypinyin",
                "sounddevice", "_sounddevice_data", "certifi"):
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
