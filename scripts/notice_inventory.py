"""Generate internal notice evidence from a verified local build without executing it."""
import argparse
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

import release_check as rc


def inventory(archive):
    checks=json.loads(archive.with_suffix(".checks.json").read_bytes())
    fingerprint=hashlib.sha256(archive.read_bytes()).hexdigest()
    if checks["sha256"]!=fingerprint:
        raise ValueError("Archive and build report differ")
    with ZipFile(archive) as z:
        manifest=json.loads(z.read("nai-release.json"))
        if manifest["version"]!=checks["version"]:
            raise ValueError("Version mismatch")
        sections={**rc.check_windows_sections(z.read),**rc.check_embedded_notices(z.read)}
        manual=rc.manual_notices(z.read("docs/desktop.md").decode("utf-8-sig").replace("\r\n","\n"))
        for name,body in manual.items():
            sections[name]=dict(file="docs/desktop.md",heading=name,sha256_lf=rc.digest(body.encode()))
        vendor="web-board/vendor/"
        record=z.read(vendor+"PROVENANCE.json")
        for name,pin in rc.check_vendor_record(record).items():
            if rc.digest(z.read(vendor+name))!=pin:
                raise ValueError("Vendor content mismatch")
        source=json.loads(record)
        packages=source["dragula_packages"]
        if sum(line.startswith(b"Copyright ") for line in z.read(vendor+"LICENSE-dragula").splitlines())!=len(packages):
            raise ValueError("Check MIT attribution count")
        sections["jkanban"]=dict(file=vendor+"LICENSE-jkanban",commit=source["commit"],license=source["license"])
        for name,item in packages.items():
            sections[name]=dict(file=vendor+"LICENSE-dragula",version=item["version"])
        versions=checks["runtime_versions"]
        if versions["python"]!="3.14.2" or versions["sqlite"]!="3.50.4":
            raise ValueError("Recheck upstream build references")
        for item in sections.values():
            item["file_sha256"]=rc.digest(z.read(item["file"]))
        return dict(version=manifest["version"],sha256=fingerprint,versions=versions,
                    notice_records=sections,vc_runtime={n:rc.digest(z.read("runtime/"+n)) for n in
                    ("vcruntime140.dll","vcruntime140_1.dll")},
                    upstream_review={"sqlite3.dll":"https://www.sqlite.org/copyright.html",
                    "_lzma.pyd":"https://github.com/python/cpython-source-deps/blob/xz-5.2.5/COPYING",
                    "build":"https://github.com/python/cpython/blob/v3.14.2/PCbuild/get_externals.bat"},
                    pending=["distributor eligibility and recipient terms","component coverage and changes",
                             "project rights","external release authorization"])


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive",type=Path)
    parser.add_argument("output",type=Path)
    args=parser.parse_args()
    result=inventory(args.archive)
    args.output.write_text(json.dumps(result,indent=2),encoding="utf8")
    print(result["sha256"],len(result["notice_records"]),"records")
