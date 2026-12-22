"""Offline comparison against pinned, read-only PSF Windows MSI cabinets."""
import argparse
import ctypes
import hashlib
import io
import json
import re
import os
from pathlib import Path
import subprocess
import tempfile
import zipfile

PINS = {
    "exe": "a4a64eff61ca82fb9c959586057b3333e04d608850df0f7b4c0074414b7a4978",
    "lib": "40763fee5f76df2cec981cd271f9d8f5f2b6018f1289383ee5c345f563a512eb",
    "tcltk": "e35622a6fa1bd4f1e210133615ca45b1bca3a27db688a42bcd26050d8c9f9466",
    "core": "50e9b336e8a1a9adda015eaf6e846e08a83535c7801ed12c48c86accb1047eab",
}


EXPECTED = {
    "runtime/DLLs/_asyncio.pyd",
    "runtime/DLLs/_bz2.pyd",
    "runtime/DLLs/_ctypes.pyd",
    "runtime/DLLs/_decimal.pyd",
    "runtime/DLLs/_elementtree.pyd",
    "runtime/DLLs/_hashlib.pyd",
    "runtime/DLLs/_lzma.pyd",
    "runtime/DLLs/_multiprocessing.pyd",
    "runtime/DLLs/_overlapped.pyd",
    "runtime/DLLs/_queue.pyd",
    "runtime/DLLs/_socket.pyd",
    "runtime/DLLs/_sqlite3.pyd",
    "runtime/DLLs/_ssl.pyd",
    "runtime/DLLs/_tkinter.pyd",
    "runtime/DLLs/_uuid.pyd",
    "runtime/DLLs/_wmi.pyd",
    "runtime/DLLs/_zoneinfo.pyd",
    "runtime/DLLs/_zstd.pyd",
    "runtime/DLLs/libcrypto-3.dll",
    "runtime/DLLs/libffi-8.dll",
    "runtime/DLLs/libssl-3.dll",
    "runtime/DLLs/pyexpat.pyd",
    "runtime/DLLs/select.pyd",
    "runtime/DLLs/sqlite3.dll",
    "runtime/DLLs/tcl86t.dll",
    "runtime/DLLs/tk86t.dll",
    "runtime/DLLs/unicodedata.pyd",
    "runtime/DLLs/winsound.pyd",
    "runtime/DLLs/zlib1.dll",
    "runtime/python.exe",
    "runtime/python3.dll",
    "runtime/python314.dll",
    "runtime/pythonw.exe",
    "runtime/vcruntime140.dll",
    "runtime/vcruntime140_1.dll",
}

# MSI cabinet keys differ from the installed file names for these five entries.
KEYS = {"python3.dll":"python_stable.dll", "python314.dll":"python.dll",
        "libcrypto-3.dll":"libcrypto_3.dll", "libffi-8.dll":"libffi_8.dll",
        "libssl-3.dll":"libssl_3.dll"}


def extract(source, target):
    if hashlib.sha256(source.read_bytes()).hexdigest() != PINS[source.stem]:
        raise ValueError("Unexpected installer digest: "+source.name)
    api = ctypes.WinDLL("msi")
    handles = []
    def check(code):
        if code:
            raise RuntimeError("MSI error "+str(code))
    def handle(fn,*args):
        out = ctypes.c_uint()
        check(fn(*args,ctypes.byref(out)))
        handles.append(out)
        return out
    cabinet = target/"cab1.cab"
    try:
        db = handle(api.MsiOpenDatabaseW,str(source.resolve()),None)
        view = handle(api.MsiDatabaseOpenViewW,db,"SELECT `Data` FROM `_Streams` WHERE `Name`='cab1.cab'")
        check(api.MsiViewExecute(view,0))
        record = handle(api.MsiViewFetch,view)
        buf = ctypes.create_string_buffer(65536)
        with cabinet.open("xb") as f:
            while True:
                size = ctypes.c_uint(len(buf))
                check(api.MsiRecordReadStream(record,1,buf,ctypes.byref(size)))
                if not size.value:
                    break
                f.write(buf.raw[:size.value])
    finally:
        for h in reversed(handles):
            api.MsiCloseHandle(h)
    expand = Path(os.environ["SystemRoot"])/"System32/expand.exe"
    subprocess.run([expand,cabinet,"-F:*",target],check=True,stdout=subprocess.DEVNULL)
    cabinet.unlink()


# Paths selected for the 3.14.2 runtime. The search path is application-owned.
RESOURCE_NAMES = "a34e7383da29ab904f750b8c032bc66b53379509280a65b586311f00e2ef4bd6"
SEARCH_PATH = b"python314.zip\r\nDLLs\r\n.\r\n../scripts\r\n../web-board\r\n../plugins/control-console\r\n../plugins/nai-sidebar-preview\r\n"


def compare_resource(root, component, name, data):
    # The MSI encodes GMT+1 and GMT-1 as GMT_P1 and GMT_1 respectively.
    key = re.sub("[^a-zA-Z0-9_.]", "_", name.replace("GMT+", "GMT_P"))
    source = root/component/key
    if not source.is_file() or source.read_bytes()!=data:
        raise ValueError("Runtime resource mismatch: "+name)


def verify_resources(z, root):
    entries = [n for n in z.namelist() if n.startswith("runtime/") and not n.endswith("/")]
    if z.read("runtime/python314._pth")!=SEARCH_PATH:
        raise ValueError("Unexpected application search path")
    compare_resource(root,"exe","LICENSE.txt",z.read("runtime/LICENSE.txt"))
    with zipfile.ZipFile(io.BytesIO(z.read("runtime/python314.zip"))) as lib:
        names = entries+["Lib/"+n for n in lib.namelist()]
        if hashlib.sha256("\n".join(sorted(names)).encode()).hexdigest()!=RESOURCE_NAMES:
            raise ValueError("Changed runtime resource inventory")
        for n in lib.namelist():
            component = "tcltk" if n=="turtle.py" or n.startswith("tkinter/") else "lib"
            compare_resource(root,component,"Lib/"+n,lib.read(n))
        resources = [n for n in entries if n.startswith("runtime/tcl/")]
        for n in resources:
            compare_resource(root,"tcltk",n.removeprefix("runtime/"),z.read(n))
        print("verified standard library",len(lib.namelist()),"Tcl/Tk",len(resources),"license and search path")


# Get-AuthenticodeSignature prefers a system catalog over a PE's embedded signature.
# Request the file trust policy directly and read the leaf from that same trust state.
VERIFY_EMBEDDED = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Security.Cryptography.X509Certificates;

[assembly: DefaultDllImportSearchPaths(DllImportSearchPath.System32)]
public static class EmbeddedSignature {
    [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)]
    struct FileInfo {
        public int size;
        public string path;
        public IntPtr handle, subject;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct TrustData {
        public int size;
        public IntPtr callback, client;
        public int uiChoice, revocation, choice;
        public IntPtr file;
        public int stateAction;
        public IntPtr state, url;
        public int flags, context;
        public IntPtr settings;
    }

    // Only the leading fields of CRYPT_PROVIDER_CERT are needed.
    [StructLayout(LayoutKind.Sequential)]
    struct ProviderCert {
        public int size;
        public IntPtr cert;
    }

    [DllImport("wintrust.dll")]
    static extern int WinVerifyTrust(IntPtr window, ref Guid policy, ref TrustData data);
    [DllImport("wintrust.dll")]
    static extern IntPtr WTHelperProvDataFromStateData(IntPtr state);
    [DllImport("wintrust.dll")]
    static extern IntPtr WTHelperGetProvSignerFromChain(IntPtr provider, int index, bool counter, int counterIndex);
    [DllImport("wintrust.dll")]
    static extern IntPtr WTHelperGetProvCertFromChain(IntPtr signer, int index);

    public static X509Certificate2 Verify(string path) {
        Guid policy = new Guid("00AAC56B-CD44-11D0-8CC2-00C04FC295EE"); // GENERIC_VERIFY_V2
        FileInfo file = new FileInfo { size = Marshal.SizeOf(typeof(FileInfo)), path = path };
        TrustData data = new TrustData {
            size = Marshal.SizeOf(typeof(TrustData)),
            uiChoice = 2,     // WTD_UI_NONE
            choice = 1,       // WTD_CHOICE_FILE (embedded only)
            stateAction = 1,  // WTD_STATEACTION_VERIFY
            flags = 0x1000    // WTD_CACHE_ONLY_URL_RETRIEVAL, otherwise default trust policy
        };
        data.file = Marshal.AllocHGlobal(file.size);
        try {
            Marshal.StructureToPtr(file, data.file, false);
            try {
                int result = WinVerifyTrust(IntPtr.Zero, ref policy, ref data);
                if (result != 0)
                    throw new InvalidOperationException("WinVerifyTrust: 0x" + result.ToString("X8"));
                if (data.state == IntPtr.Zero) throw new InvalidOperationException("Missing trust state");
                IntPtr provider = WTHelperProvDataFromStateData(data.state);
                if (provider == IntPtr.Zero) throw new InvalidOperationException("Missing trust provider");
                IntPtr signer = WTHelperGetProvSignerFromChain(provider, 0, false, 0);
                if (signer == IntPtr.Zero) throw new InvalidOperationException("Missing signer");
                IntPtr leaf = WTHelperGetProvCertFromChain(signer, 0);
                if (leaf == IntPtr.Zero) throw new InvalidOperationException("Missing signer certificate");
                ProviderCert cert = (ProviderCert)Marshal.PtrToStructure(leaf, typeof(ProviderCert));
                return new X509Certificate2(cert.cert);
            } finally {
                data.stateAction = 2; // WTD_STATEACTION_CLOSE
                WinVerifyTrust(IntPtr.Zero, ref policy, ref data);
                Marshal.DestroyStructure(data.file, typeof(FileInfo));
            }
        } finally {
            Marshal.FreeHGlobal(data.file);
        }
    }
}
'@
$file = Get-Item -LiteralPath $env:NAI_CHECK_DLL
try {
    $cert = [EmbeddedSignature]::Verify($file.FullName)
    [ordered]@{status='Valid'; type='Authenticode'; signer=$cert.Subject;
        thumbprint=$cert.Thumbprint; version=$file.VersionInfo.FileVersion} | ConvertTo-Json -Compress
} catch {
    [ordered]@{status=$_.Exception.GetBaseException().Message; type='Authenticode'} | ConvertTo-Json -Compress
}
"""


def verify_vc_signatures(z, root):
    # Only inspect fixed filenames after byte comparison with the PSF MSI.
    shell=Path(os.environ["SystemRoot"])/"System32/WindowsPowerShell/v1.0/powershell.exe"
    for name in ("vcruntime140.dll","vcruntime140_1.dll"):
        path=root/name
        data=z.read("runtime/"+name)
        path.write_bytes(data)
        raw=subprocess.check_output([str(shell),"-NoProfile","-NonInteractive","-Command",VERIFY_EMBEDDED],
                                    env=dict(os.environ,NAI_CHECK_DLL=str(path),PSModulePath=str(shell.parent/"Modules")),timeout=60)
        info=json.loads(raw.decode("utf-8-sig"))
        if (info["status"]!="Valid" or info["type"]!="Authenticode"
                or "O=Microsoft Corporation" not in (info["signer"] or "").split(", ")
                or info["version"]!="14.42.34438.0"):
            raise ValueError(f"Unexpected Microsoft runtime signature or version: {name} {info}")
        print(name,hashlib.sha256(data).hexdigest(),json.dumps(info,sort_keys=True))


def verify(archive, sources, vc_signatures=False):
    with zipfile.ZipFile(archive) as z, tempfile.TemporaryDirectory() as tmp:
        names = [n for n in z.namelist() if n.lower().endswith((".exe",".pyd",".dll"))]
        if set(names)!=EXPECTED or len(names)!=len(EXPECTED):
            raise ValueError("Unexpected, duplicate or missing runtime binaries")
        binaries = {n:z.read(n) for n in names}
        for name in PINS:
            dest = Path(tmp)/name
            dest.mkdir()
            extract(sources/(name+".msi"),dest)
            matched = 0
            for n in list(binaries):
                filename = Path(n).name
                original = dest/KEYS.get(filename,filename)
                if original.is_file() and original.read_bytes()==binaries[n]:
                    del binaries[n]
                    matched += 1
            print(name,matched)
        if binaries:
            raise ValueError("Unmatched binaries: "+str(list(binaries)))
        verify_resources(z,Path(tmp))
        if vc_signatures:
            verify_vc_signatures(z,Path(tmp))


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("archive",type=Path)
    parser.add_argument("sources",type=Path)
    parser.add_argument("--vc-signatures",action="store_true",help="Also query Windows Authenticode trust for VC runtime DLLs")
    verify(**vars(parser.parse_args()))
