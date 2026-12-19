"""Build private Windows x64 Python runtime from a clean CPython distribution."""
from pathlib import Path
import platform
import shutil
import sys
import zipfile


def bundle(target):
    if sys.platform!="win32" or sys.version_info[:2]!=(3,14) or platform.machine()!="AMD64":
        raise RuntimeError("Use CPython 3.14 Windows x64")
    base=Path(sys.base_prefix).resolve()
    target.mkdir()
    def copy(relative):
        src=base/relative
        if src.resolve()!=src or not src.is_file():
            raise ValueError("Invalid runtime source")
        output=target/relative
        output.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(src,output)
    for name in ("python.exe","pythonw.exe","python3.dll","python314.dll","vcruntime140.dll","vcruntime140_1.dll","LICENSE.txt"):
        copy(name)
    for name in ("libcrypto-3.dll libffi-8.dll libssl-3.dll sqlite3.dll tcl86t.dll tk86t.dll zlib1.dll "
                 "_asyncio.pyd _bz2.pyd _ctypes.pyd _decimal.pyd _elementtree.pyd _hashlib.pyd _lzma.pyd "
                 "_multiprocessing.pyd _overlapped.pyd _queue.pyd _socket.pyd _sqlite3.pyd _ssl.pyd _tkinter.pyd "
                 "_uuid.pyd _wmi.pyd _zoneinfo.pyd _zstd.pyd pyexpat.pyd select.pyd unicodedata.pyd winsound.pyd").split():
        copy(Path("DLLs")/name)
    for folder in ("tcl8","tcl8.6","tk8.6"):
        for path in (base/"tcl"/folder).rglob("*"):
            if path.is_file() and "demos" not in path.parts:
                copy(path.relative_to(base))
    skip={"site-packages","__pycache__","test","tests","ensurepip","idlelib","turtledemo","venv","__phello__","sitecustomize.py","usercustomize.py"}
    with zipfile.ZipFile(target/"python314.zip","w",compression=zipfile.ZIP_STORED) as std:
        for path in sorted((base/"Lib").rglob("*.py")):
            rel=path.relative_to(base/"Lib")
            if skip.intersection(rel.parts):
                continue
            if path.resolve()!=path:
                raise ValueError("Linked standard library source")
            std.write(path,rel.as_posix())
    (target/"python314._pth").write_text("python314.zip\nDLLs\n.\n../scripts\n../web-board\n../plugins/control-console\n../plugins/nai-sidebar-preview\n",encoding="ascii")
