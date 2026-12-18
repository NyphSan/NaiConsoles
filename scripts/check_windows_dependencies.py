"""Check trusted release binaries after source verification. pefile is build-side only."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import zipfile

from check_runtime_sources import EXPECTED

SYSTEM = set("""advapi32 bcrypt comctl32 comdlg32 crypt32 gdi32 imm32 iphlpapi kernel32
msvcrt netapi32 ole32 oleaut32 propsys rpcrt4 shell32 user32 userenv version winmm ws2_32""".split())
CONTRACTS = {"api-ms-win-core-path-l1-1-0.dll"} | {
    "api-ms-win-crt-"+part+"-l1-1-0.dll" for part in
    "conio convert environment filesystem heap locale math process runtime stdio string time utility".split()
}


def inspect(z):
    import pefile
    names = [n for n in z.namelist() if n.lower().endswith((".pyd",".dll",".exe"))]
    if set(names) != EXPECTED or len(names) != len(EXPECTED):
        raise ValueError("Unexpected Windows binary inventory")
    bundled = {Path(n).name.lower() for n in names}
    known = bundled | CONTRACTS | {n+".dll" for n in SYSTEM}
    graph = {}
    provided = {}
    required = {}
    stable = set()
    used = set()
    core = set()
    for name in sorted(names):
        with pefile.PE(data=z.read(name), fast_load=True) as pe:
            if pe.FILE_HEADER.Machine != 0x8664:
                raise ValueError("Not x64: "+name)
            pe.parse_data_directories(directories=[0,1,13])
            deps = {}
            for group in ("IMPORT","DELAY_IMPORT"):
                imports = sorted(item.dll.decode("ascii").lower() for item in
                                 getattr(pe,"DIRECTORY_ENTRY_"+group,[]))
                if set(imports)-known:
                    raise ValueError("Unreviewed dependency: "+name+" "+str(set(imports)-known))
                for entry in getattr(pe,"DIRECTORY_ENTRY_"+group,[]):
                    lib=entry.dll.decode("ascii").lower()
                    if lib in bundled:
                        required.setdefault(lib,set()).update(i.name or i.ordinal for i in entry.imports)
                    if entry.dll.lower()==b"python3.dll":
                        used.update(i.name for i in entry.imports)
                deps[group] = imports
            exports=getattr(pe,"DIRECTORY_ENTRY_EXPORT",None)
            if exports:
                provided[Path(name).name.lower()]={i for sym in exports.symbols for i in (sym.name,sym.ordinal) if i is not None}
            forwarded=[s.forwarder for s in exports.symbols if s.forwarder] if exports else []
            targets={item.split(b".")[0].decode("ascii").lower()+".dll" for item in forwarded}
            if targets-known:
                raise ValueError("Unreviewed export target: "+name)
            deps["FORWARD"]=sorted(targets)
            if name=="runtime/python3.dll":
                if targets!={"python314.dll"} or len(forwarded)!=921:
                    raise ValueError("Unexpected stable ABI export table")
                stable={item.split(b".",1)[1] for item in forwarded}
            elif not deps["IMPORT"]:
                raise ValueError("No import directory: "+name)
            if name=="runtime/python314.dll":
                core={s.name for s in exports.symbols}
            graph[name] = deps
    for lib,symbols in required.items():
        if symbols-provided.get(lib,set()):
            raise ValueError("Missing bundled import in "+lib)
    missing=stable-core
    if len(stable)!=921 or missing-{b"_Py_NegativeRefcount", b"_Py_RefTotal"} or used-(stable & core):
        raise ValueError("Unresolved or unexpected stable ABI dependency")
    graph["runtime/python3.dll"]["unresolved_unused"]=sorted(x.decode() for x in missing)
    graph["runtime/python3.dll"]["imported_symbols"]=sorted(x.decode() for x in used)
    return graph


PROBE = r"""
from pathlib import Path
import ctypes as ct, importlib, json, sys
from ctypes import wintypes as wt
runtime=Path(sys.executable).resolve().parent
api=ct.WinDLL("kernel32",use_last_error=True)
module=api.GetModuleHandleW
module.argtypes=[wt.LPCWSTR]
module.restype=wt.HMODULE
filename=api.GetModuleFileNameW
filename.argtypes=[wt.HMODULE,wt.LPWSTR,wt.DWORD]
filename.restype=wt.DWORD
for p in sorted((runtime/"DLLs").glob("*.pyd")):
    importlib.import_module(p.stem)
# Check paths before explicitly loading any optional DLLs.
def check(p):
    h=module(p.name)
    if not h:
        return False
    buf=ct.create_unicode_buffer(32768)
    n=filename(h,buf,len(buf))
    if not 0<n<len(buf) or Path(buf.value).resolve()!=p.resolve():
        raise RuntimeError("Non-bundled module: "+p.name)
    return True
loaded=[]
explicit=[]
handles=[]
for p in sorted(runtime.rglob("*")):
    if p.suffix.lower() not in (".dll",".pyd"):
        continue
    if check(p):
        loaded.append(p.name)
    else:
        if p.suffix==".pyd":
            raise RuntimeError("Extension not loaded: "+p.name)
        handles.append(ct.WinDLL(str(p)))
        if not check(p):
            raise RuntimeError("Missing library: "+p.name)
        explicit.append(p.name)
Path(sys.argv[1]).write_text(json.dumps(dict(loaded=loaded,explicit=explicit)),encoding="utf8")
"""


def run(archive):
    with tempfile.TemporaryDirectory() as temp, zipfile.ZipFile(archive) as z:
        base=Path(temp).resolve()
        graph=inspect(z)
        for name in z.namelist():
            if name.startswith("runtime/"):
                z.extract(name,base)
        env={k:v for k,v in os.environ.items() if k.upper() in
             ("SYSTEMROOT","WINDIR","TEMP","TMP","COMSPEC")}
        env["PATH"]=str(Path(os.environ["SystemRoot"])/"System32")
        results={}
        for exe in ("python.exe","pythonw.exe"):
            target=base/(exe+".json")
            subprocess.run([base/"runtime"/exe,"-I","-B","-X","utf8","-c",PROBE,target],
                           cwd=base,env=env,timeout=60,check=True)
            result=json.loads(target.read_bytes())
            if len(result["loaded"])+len(result["explicit"])!=len(EXPECTED)-2:
                raise ValueError("Not all libraries checked")
            results[exe]=result
        return dict(sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),imports=graph,checks=results)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive",type=Path)
    parser.add_argument("report",type=Path)
    args=parser.parse_args()
    result=run(args.archive)
    args.report.write_text(json.dumps(result,indent=2),encoding="utf8")
    for exe,row in result["checks"].items():
        print(exe,len(row["loaded"]),"loaded, explicit checks",row["explicit"])
