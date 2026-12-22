import hashlib
import html
from urllib.parse import unquote
import io
import json
from pathlib import Path
import re
import zipfile
import struct
import tempfile

import windows_setup as setup

BASELINE = "eb3994d09f0f8540a9ace6d43caf84b50f5a46fd8f3553066c093c7b7a1379b4"
EXTRAS = {"使用说明.txt", "Install.cmd", "Uninstall.cmd", "Rollback.cmd", "Connect.cmd",
          "Disconnect.cmd", "ConnectSidebar.cmd", "Migrate.cmd", "scripts/desktop_link.py"}
VERSIONS = {
    "web-board/console_host.py": r'HOST_VERSION\s*=\s*"([^"]+)"',
    "plugins/nai-sidebar-preview/server.py": r'"nai-sidebar-preview",\s*"version":\s*"([^"]+)"',
    "plugins/control-console/server.py": r'"nai-desktop-queries",\s*"version":\s*"([^"]+)"',
    "plugins/nai-sidebar-preview/ui/index.html": r"appInfo:\{name:'nai-sidebar-preview',version:'([^']+)'",
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def check_versions(read, version):
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Invalid release version")
    for name, pattern in VERSIONS.items():
        if re.findall(pattern, read(name).decode()) != [version]:
            raise ValueError("Version mismatch in " + name)


def check_names(names, expected):
    if len(names) != len(set(n.casefold() for n in names)) or set(names) != expected:
        raise ValueError("Unexpected, missing or duplicate archive entries")


PRIVATE = {
    "credential-literal": r"""\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|claim_token)["']?\s*[:=]\s*["'][^"'\r\n]{8,}["']""",
    "network-share": r"\\\\+[\w.-]+\\+[\w.$-]+",
    "absolute-drive": r"(?<![\w])[a-z]:[\\/]",
    "user-home": r"(?:/home/|/users/|[\\/]users[\\/]+)[\w.-]+[\\/]",
    "windows-account": r"\bS-1-5-21-(?:\d+-){3}\d+\b",
    "session-id": r"\b[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}\b",
    "private-key": r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----",
    "credential": r"\b(?:sk-|gh[pousr]_|github_pat_)[a-z0-9_-]{16,}|Bearer[ \t]+[a-z0-9._~-]{20,}",
    "mailbox": r"[\w.+-]+@[\w.-]+\.[a-z]{2,}\b",
}
RULES = {key:re.compile(pattern,re.I) for key,pattern in PRIVATE.items()}

URL = re.compile(r"""(?:https?|wss?|ftps?|file)://[^\s"'<>]*""", re.I)
LOCAL_URL = re.compile(r"http://127\.0\.0\.1:(?:\d{1,5}|\{(?:port|args\.port|url\.port|server\.server_port|int\(port\))\})(?:/|/ui/|/api/progress)?")
PUBLIC_URLS = {
    "web-board/serve.py": {"http://"},  # Prefix for parsing the Host header.
    "plugins/nai-sidebar-preview/mcp.json": {"https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"},
    "plugins/nai-sidebar-preview/plugin.json": {"https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"},
    "plugins/nai-sidebar-preview/ui/icon.svg": {"http://www.w3.org/2000/svg"},
    "web-board/vendor/LICENSE-jkanban": {"http://www.apache.org/licenses/", "http://www.apache.org/licenses/LICENSE-2.0"},
    "web-board/vendor/PROVENANCE.json": {"https://github.com/riktar/jkanban"} | {
        f"https://registry.npmjs.org/{pkg}/-/{pkg}-{version}.tgz"
        for pkg, version in (("dragula","3.7.3"), ("contra","1.9.4"), ("atoa","1.0.0"),
                             ("ticky","1.0.1"), ("crossvent","1.5.5"), ("custom-event","1.0.1"))
    },
}


MANUAL_PINS = {'expat 2.7.3': '122f2c27000472a201d337b9b31f7eb2b52d091b02857061a8880371612d9534',
               'mpdecimal 4.0.0': '2713324211652ce4a60e6e21e54f9dc3004299e591b0933a352f1a89c5fb53c2',
               'zlib-ng 2.2.4': '6c9f0d975b41afaa34d22f55bb8986ce69e5cb7ad327cb2b28820cd425edf5ee',
               'zlib 1.3.1': '845efc77857d485d91fb3e0b884aaa929368c717ae8186b66fe1ed2495753243'}


def manual_notices(text):
    sections=text.split("## 第三方声明 · ")
    found={}
    for section in sections[1:]:
        label,_,body=section.partition("\n")
        if label not in MANUAL_PINS:
            continue
        raw=body.split("\n## ",1)[0].strip("\n")+"\n"
        if label in found or digest(raw.encode())!=MANUAL_PINS[label]:
            raise ValueError("Changed manual notice: "+label)
        found[label]=raw
    if found.keys()!=MANUAL_PINS.keys():
        raise ValueError("Missing manual notice")
    return found


ESCAPED_CHAR = re.compile(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8}))")


def decoded_text(name, text):
    # Scan a bounded number of layers. Never execute packaged code.
    def character(match):
        value=int(match[match.lastindex],16)
        return chr(value) if value<=0x10ffff else match[0]

    for _ in range(2):
        before=text
        if name.endswith((".html",".svg",".js",".py",".css")):
            text=ESCAPED_CHAR.sub(character,text)
        if "%" in text:
            text=unquote(text)
        if name.endswith((".html",".svg")) and "&" in text:
            text=html.unescape(text)
        if text==before:
            break
        yield text


def check_public_text(name, data):
    try:
        text=data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("Non-UTF8 application file: "+name) from None
    if "\x00" in text:
        raise ValueError("Binary application file: "+name)
    if name=="docs/desktop.md" and "## 第三方声明 · zlib 1.3.1" in text:
        text=text.replace("\r\n","\n")
        # Only the hash-verified upstream zlib block contains public maintainer addresses.
        notice=manual_notices(text)["zlib 1.3.1"]
        if text.count(notice)!=1:
            raise ValueError("Duplicate zlib notice")
        text=text.replace(notice,RULES["mailbox"].sub("",notice))
    if name.endswith(".json") and "\\" in text:
        # Check decoded keys and values too, including duplicate JSON keys.
        tokens=re.compile(r'"(?:[^"\\]|\\.)*"')
        try:
            decoded=tokens.sub(lambda match: '"'+json.loads(match[0])+'"',text)
        except ValueError:
            raise ValueError("Invalid JSON string in "+name) from None
        text+="\n"+decoded
    if name=="plugins/nai-sidebar-preview/ui/index.html":
        # Inline SVG namespace declaration only, never a network target.
        text=text.replace("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' ", "data:image/svg+xml,%3Csvg ")
    text="\n".join([text,*decoded_text(name,text)])
    for url in URL.findall(text.replace(r"\/", "/")):
        if not LOCAL_URL.fullmatch(url) and url not in PUBLIC_URLS.get(name, ()):
            raise ValueError("Privacy check failed: "+name+" (unreviewed-url)")
    for key,rule in RULES.items():
        if rule.search(text):
            raise ValueError("Privacy check failed: "+name+" ("+key+")")


def check_metadata(z):
    if z.comment or any(i.comment or i.extra for i in z.infolist()):
        raise ValueError("Unexpected ZIP metadata")


def check_layout(z):
    """Our seekable, single-volume ZIPs have no descriptors or ZIP64 records."""
    check_metadata(z)
    stream=z.fp
    position=stream.tell()
    try:
        offset=0
        for item in sorted(z.infolist(),key=lambda entry:entry.header_offset):
            if item.header_offset!=offset or item.flag_bits not in (0,2048):
                raise ValueError("Unexpected ZIP layout")
            name=item.filename.encode("utf8" if item.flag_bits else "ascii")
            stream.seek(offset)
            header=stream.read(30)
            if (len(header)!=30 or header[:4]!=b"PK\x03\x04" or
                struct.unpack_from("<HH",header,6)!=(item.flag_bits,item.compress_type) or
                struct.unpack_from("<IIIHH",header,14)!=(item.CRC,item.compress_size,item.file_size,len(name),0)
                or stream.read(len(name))!=name or (item.is_dir() and (item.file_size or item.compress_size))):
                raise ValueError("Unexpected ZIP local header or directory content")
            offset+=30+len(name)+item.compress_size
        count=len(z.infolist())
        size=sum(46+len(i.filename.encode("utf8")) for i in z.infolist())
        stream.seek(offset+size)
        if offset!=z.start_dir or stream.read(23)!=struct.pack("<4s4H2IH",b"PK\x05\x06",0,0,count,count,size,offset,0):
            raise ValueError("Unexpected ZIP end record")
    finally:
        stream.seek(position)


def privacy_check(z):
    check_metadata(z)
    names=set(setup.FILES) | EXTRAS | {setup.MANIFEST}
    for name in sorted(names):
        check_public_text(name,z.read(name))
    markers=set()
    for path in (Path.home(),setup.SOURCE):
        for value in (str(path),path.as_posix(),str(path).replace("\\","\\\\")):
            for encoding in ("utf-8","utf-16le"):
                markers.add(value.encode(encoding).lower())
    def check_runtime(container):
        count=0
        for info in container.infolist():
            if info.is_dir() or (container is z and not info.filename.startswith("runtime/")):
                continue
            if info.filename=="runtime/python314.zip":
                with zipfile.ZipFile(io.BytesIO(container.read(info))) as lib:
                    check_metadata(lib)
                    count+=check_runtime(lib)
                continue
            data=container.read(info).lower()
            if any(marker in data for marker in markers):
                raise ValueError("Local build path in runtime")
            count+=1
        return count
    return dict(application_files=len(names),runtime_files=check_runtime(z),
                application_rules=sorted([*RULES,"unreviewed-url"]),
                decoded_layers=2,decoded_forms=["percent","html-entity","hex-unicode-escape"],runtime_rules=["build-home","source-root"],
                archive_metadata="no comments or extra fields")


VENDOR_RECORD = "2f7b4c8593e413a6076c90674dd18527be7a0ab31e79e921bbe671bbb8d3e40a"
WINDOWS_SECTIONS = {
    "python": (1,277,"b0e25a78cffb43f4d92de8b61ccfa1f1f98ecbc22330b54b5251e7b6ba010231"),
    "microsoft-distributable": (281,318,"c10e7bdc0c0b3cec84e8527a4ca5871063d02f423619b71336a0b9140bc47b89"),
    "bzip2": (324,360,"ae5fa5eed31311c258cba290d163da4207380e7eec8f08da6d8fa58e3dc73591"),
    "libffi": (364,384,"2c9c2acb9743e6b007b91350475308aee44691d96aa20eacef8e199988c8c388"),
    "zstandard": (386,415,"7055266497633c9025b777c78eb7235af13922117480ed5c674677adc381c9d8"),
    "openssl": (417,593,"7d5450cb2d142651b8afa315b5f238efc805dad827d91ba367d8516bc9d49e7a"),
}


def check_vendor_record(raw):
    if digest(raw)!=VENDOR_RECORD:
        raise ValueError("Vendor provenance changed. Review before replacing baseline.")
    return json.loads(raw)["sha256"]


OPENSSL_DLLS = {
    "runtime/DLLs/libcrypto-3.dll": "e03dd02fdcfb791981c9962827cfcf495f2a47a514c1526efb57f847a9df514a",
    "runtime/DLLs/libssl-3.dll": "1e4bc0638682bfcbb36f4465d6a2e9944d917a60f05ecc8ddf9e96847e05e13f",
}


def check_windows_sections(read):
    source="runtime/LICENSE.txt"
    lines=read(source).splitlines()
    result={}
    for name,(start,end,pin) in WINDOWS_SECTIONS.items():
        section=b"\n".join(lines[start-1:end])+b"\n"
        if digest(section)!=pin:
            raise ValueError("Unexpected Windows notice: "+name)
        result[name]=dict(file=source,lines=[start,end],sha256_lf=pin)
        if name=="openssl":
            for path,expected in OPENSSL_DLLS.items():
                if digest(read(path))!=expected:
                    raise ValueError("OpenSSL library changed: "+path)
            result[name].update(version="3.0.18",libraries=OPENSSL_DLLS.copy(),
                upstream="https://raw.githubusercontent.com/openssl/openssl/openssl-3.0.18/LICENSE.txt")
    return result


# Upstream core-8-6-15 license.terms with LF line endings.
TCL_TK = {
    "tcl": (595,634,"c0a69a2bfd757361ec7e6143973b103c90409316b49e9c88db26ad6388e79f16"),
    "tk": (636,675,"2cde822b93ca16ae535c954b7dfe658b4ad10df2a193628d1b358f1765e8b198"),
}


def check_embedded_notices(read):
    source="runtime/LICENSE.txt"
    lines=read(source).splitlines()
    result={}
    for name,(start,end,pin) in TCL_TK.items():
        section=b"\n".join(lines[start-1:end])+b"\n"
        if digest(section)!=pin:
            raise ValueError("Unexpected embedded notice: "+name)
        if name=="tk":
            bundled=read("runtime/tcl/tk8.6/license.terms")
            if bundled.splitlines()!=section.splitlines():
                raise ValueError("Tk standalone notice mismatch")
        result[name]=dict(file=source,lines=[start,end],sha256_lf=pin,version="8.6.15",
            upstream=f"https://raw.githubusercontent.com/tcltk/{name}/core-8-6-15/license.terms")
    return result


def inspect_archive(archive, src):
    manifest = setup.verify(src)
    files = {**manifest["files"], **manifest["runtime"]}
    for name in EXTRAS | {setup.MANIFEST}:
        files[name] = setup.sha(src / name)
    folders = {p.as_posix() + "/" for n in files for p in Path(n).parents if p != Path(".")}
    with zipfile.ZipFile(archive) as z:
        check_names(z.namelist(), set(files) | folders)
        for name, expected in files.items():
            if digest(z.read(name)) != expected:
                raise ValueError("Content mismatch in " + name)
        check_names(list(manifest["files"]),set(setup.FILES))
        check_layout(z)
        manual_notices(z.read("docs/desktop.md").decode("utf-8-sig").replace("\r\n","\n"))
        privacy=privacy_check(z)
        privacy["manual_notice_sha256_lf"]=MANUAL_PINS.copy()
        check_versions(z.read, manifest["version"])
        vendor = "web-board/vendor/"
        pins = check_vendor_record(z.read(vendor + "PROVENANCE.json"))
        if pins != {n[len(vendor):]: h for n,h in files.items() if n.startswith(vendor) and not n.endswith(".json")}:
            raise ValueError("Vendor baseline mismatch")
        runtime = manifest["runtime"].copy()
        std = "runtime/python314.zip"
        runtime.pop(std)
        with zipfile.ZipFile(io.BytesIO(z.read(std))) as lib:
            check_layout(lib)
            check_names(lib.namelist(), set(lib.namelist()))
            runtime.update({"stdlib/" + n: digest(lib.read(n)) for n in lib.namelist()})
        if digest(json.dumps(runtime, sort_keys=True).encode()) != BASELINE:
            raise ValueError("Runtime changed since migration build. Review before updating baseline.")
        embedded=check_embedded_notices(z.read)
        windows_sections=check_windows_sections(z.read)
        notices = sorted(n for n in files if "license" in n.lower())
    return dict(version=manifest["version"], sha256=setup.sha(archive), files=len(files),
                runtime_inventory_sha256=BASELINE, privacy=privacy, embedded_notices=embedded, windows_sections=windows_sections, notices=notices, vendor=pins,
                pending=["manual privacy review", "third-party redistribution review",
                         "clean Windows and visible Codex acceptance"])

if __name__=="__main__":
    import argparse
    parser=argparse.ArgumentParser(description="Check a Windows archive against a fresh local build without running its contents.")
    parser.add_argument("archive",type=Path)
    args=parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        src=Path(tmp)/"reference"
        setup.package(setup.SOURCE,src,bundled=True)
        print(json.dumps(inspect_archive(args.archive,src),ensure_ascii=False,indent=2))
