"""Build a private Windows x64 runtime.

Set NAICONSOLES_RUNTIME_MSI to the directory of pinned PSF installers to
reproduce the release runtime offline. No installers are run.
"""
from contextlib import ExitStack
import ctypes
import hashlib
import os
from pathlib import Path, PurePosixPath
import platform
import shutil
import sys
import tempfile
import zipfile

import check_runtime_sources as sources


TCL_FOLDERS = ("tcl8", "tcl8.6", "tk8.6")
SKIP = {"site-packages", "__pycache__", "test", "tests", "ensurepip", "idlelib",
        "turtledemo", "venv", "__phello__", "sitecustomize.py", "usercustomize.py"}


def _msi_files(msi):
    """Map cabinet keys to long installation paths from a verified MSI."""
    api = ctypes.WinDLL("msi")

    def check(code):
        if code:
            raise RuntimeError(f"MSI error {code} reading {msi.name}")

    def handle(stack, fn, *args):
        out = ctypes.c_uint()
        check(fn(*args, ctypes.byref(out)))
        stack.callback(api.MsiCloseHandle, out)
        return out

    def rows(db, query):
        with ExitStack() as stack:
            view = handle(stack, api.MsiDatabaseOpenViewW, db, query)
            check(api.MsiViewExecute(view, 0))
            record = ctypes.c_uint()
            while (code := api.MsiViewFetch(view, ctypes.byref(record))) != 259:  # ERROR_NO_MORE_ITEMS
                check(code)
                try:
                    row = []
                    for field in (1, 2, 3):
                        buf = ctypes.create_unicode_buffer(512)
                        size = ctypes.c_uint(len(buf))
                        check(api.MsiRecordGetStringW(record, field, buf, ctypes.byref(size)))
                        row.append(buf.value)
                finally:
                    api.MsiCloseHandle(record)
                yield row

    def long_name(value):
        # DefaultDir has target[:source] syntax, each name is short[|long].
        return value.partition(":")[0].split("|")[-1]

    with ExitStack() as stack:
        db = handle(stack, api.MsiOpenDatabaseW, str(msi.resolve()), None)
        dirs = {key: (parent, long_name(name)) for key, parent, name in
                rows(db, "SELECT `Directory`, `Directory_Parent`, `DefaultDir` FROM `Directory`")}
        query = ("SELECT `File`.`File`, `File`.`FileName`, `Component`.`Directory_` "
                 "FROM `File`, `Component` WHERE `File`.`Component_` = `Component`.`Component`")
        for key, filename, folder in rows(db, query):
            relative = PurePosixPath(long_name(filename))
            while folder != "InstallDirectory":
                folder, name = dirs[folder]
                relative = name / relative
            yield key, relative


def _bundle_msi(target, directory):
    if not directory or not Path(directory).is_dir():
        raise ValueError("NAICONSOLES_RUNTIME_MSI must point to a directory of pinned MSI files")
    with tempfile.TemporaryDirectory() as tmp:
        runtime, stdlib = {}, {}
        for component in sources.PINS:
            # Pin and query the same private copy, even if the source directory changes.
            msi = Path(tmp) / (component + ".msi")
            shutil.copyfile(Path(directory) / msi.name, msi)
            cabinet = Path(tmp) / component
            cabinet.mkdir()
            sources.extract(msi, cabinet)
            for key, rel in _msi_files(msi):
                name = rel.as_posix()
                if rel.parts[0] == "Lib" and rel.suffix == ".py" and not SKIP.intersection(rel.parts):
                    stdlib[rel.relative_to("Lib").as_posix()] = cabinet / key
                elif ("runtime/" + name in sources.EXPECTED or name == "LICENSE.txt" or
                      (rel.parts[0] == "tcl" and rel.parts[1] in TCL_FOLDERS and "demos" not in rel.parts)):
                    runtime[name] = cabinet / key

        names = ["runtime/python314.zip", "runtime/python314._pth"]
        names.extend("runtime/" + name for name in runtime)
        names.extend("Lib/" + name for name in stdlib)
        if hashlib.sha256("\n".join(sorted(names)).encode()).hexdigest() != sources.RESOURCE_NAMES:
            raise ValueError("Changed runtime resource inventory")
        target.mkdir()
        for name, source in runtime.items():
            output = target / name
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, output)
        with zipfile.ZipFile(target / "python314.zip", "w") as std:
            for name, source in sorted(stdlib.items()):
                # Never inherit host timestamps, timezone or NTFS attributes.
                info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
                std.writestr(info, source.read_bytes())
        (target / "python314._pth").write_bytes(sources.SEARCH_PATH)


def bundle(target):
    if "NAICONSOLES_RUNTIME_MSI" in os.environ:
        if sys.platform != "win32":
            raise RuntimeError("MSI extraction requires Windows")
        return _bundle_msi(target, os.environ["NAICONSOLES_RUNTIME_MSI"])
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
    for folder in TCL_FOLDERS:
        for path in (base/"tcl"/folder).rglob("*"):
            if path.is_file() and "demos" not in path.parts:
                copy(path.relative_to(base))
    with zipfile.ZipFile(target/"python314.zip","w",compression=zipfile.ZIP_STORED) as std:
        for path in sorted((base/"Lib").rglob("*.py")):
            rel=path.relative_to(base/"Lib")
            if SKIP.intersection(rel.parts):
                continue
            if path.resolve()!=path:
                raise ValueError("Linked standard library source")
            std.write(path,rel.as_posix())
    (target/"python314._pth").write_text("python314.zip\nDLLs\n.\n../scripts\n../web-board\n../plugins/control-console\n../plugins/nai-sidebar-preview\n",encoding="ascii")
