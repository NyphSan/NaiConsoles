import argparse, zipfile
import base64, hashlib, io, json, subprocess, tarfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
VENDOR=ROOT/"web-board/vendor"
BASE="https://raw.githubusercontent.com/riktar/jkanban/963cf2031d0f2cf07e5edbe368978f59bb2e30fd/"

def fetch(url):
    return subprocess.check_output(["curl.exe","-fsS","--max-time","60",url])

def package(pair):
    name,record=pair
    version=record["version"]
    url=f"https://registry.npmjs.org/{name}/-/{name}-{version}.tgz"
    assert url==record["resolved"]
    data=fetch(url)
    alg,value=record["integrity"].split("-",1)
    assert hashlib.new(alg,data).digest()==base64.b64decode(value)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        meta=json.load(archive.extractfile("package/package.json"))
        assert (meta["name"],meta["version"])==(name,version)
        files=[n for n in archive.getnames() if any(token in Path(n).name.lower()
               for token in ("notice","licen","copyright","copying"))]
        assert len(files)==1 and meta["license"]=="MIT"
        return name, dict(version=version, url=url, sha256=hashlib.sha256(data).hexdigest(),
                          notice=files[0]), archive.extractfile(files[0]).read().replace(b"\r\n",b"\n")


def check_archive(path):
    from release_check import check_vendor_record, check_names, check_layout, digest
    prefix="web-board/vendor/"
    with zipfile.ZipFile(path) as archive:
        check_layout(archive)
        raw=archive.read(prefix+"PROVENANCE.json")
        pins=check_vendor_record(raw)
        check_names([n[len(prefix):] for n in archive.namelist()
                     if n.casefold().startswith(prefix) and not n.endswith("/")],
                    set(pins)|{"PROVENANCE.json"})
        for name,sha in {**pins,"PROVENANCE.json":digest(raw)}.items():
            data=archive.read(prefix+name)
            if digest(data)!=sha or data!=(VENDOR/name).read_bytes():
                raise ValueError("Archive vendor mismatch: "+name)
    print("Archive",digest(path.read_bytes()),"verified",len(pins)+1,"vendor files")


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("archive",nargs="?",type=Path)
    args=parser.parse_args()
    if args.archive:
        check_archive(args.archive)
    commit=BASE.rstrip("/").split("/")[-1]
    tree=json.loads(fetch("https://api.github.com/repos/riktar/jkanban/git/trees/"+commit+"?recursive=1"))
    if tree["sha"]!=commit or tree["truncated"] is not False:
        raise ValueError("Incomplete jKanban source inventory")
    notices=[item["path"] for item in tree["tree"] if any(token in Path(item["path"]).name.lower()
             for token in ("notice","licen","copyright","copying"))]
    if notices!=["LICENSE"]:
        raise ValueError("Review changed upstream notices: "+repr(notices))
    print("jKanban",commit,len(tree["tree"]),"entries, notices",notices)
    def upstream(name):
        entry=next(item for item in tree["tree"] if item["path"]==name and item["type"]=="blob")
        try:
            raw=fetch(BASE+name)
        except subprocess.CalledProcessError:
            blob=json.loads(fetch("https://api.github.com/repos/riktar/jkanban/git/blobs/"+entry["sha"]))
            raw=base64.b64decode(blob["content"])
        if hashlib.sha1(f"blob {len(raw)}\0".encode()+raw).hexdigest()!=entry["sha"]:
            raise ValueError("Git blob mismatch: "+name)
        return raw
    lock=upstream("package-lock.json")
    assert hashlib.sha256(lock).hexdigest()=="e5fbaca99872ba3052fb48f04f389cd54a2490180e496f22145e6e2feb7ee154"
    deps=json.loads(lock)["dependencies"]
    selected={}
    def walk(name):
        selected[name]=deps[name]
        for child in deps[name].get("requires",{}):
            walk(child)
    walk("dragula")
    with ThreadPoolExecutor(6) as pool:
        results=list(pool.map(package,selected.items()))
        sources=["dist/jkanban.min.js","dist/jkanban.min.css","LICENSE"]
        for name,raw in zip(sources,pool.map(upstream,sources)):
            local=(VENDOR/("LICENSE-jkanban" if name=="LICENSE" else Path(name).name)).read_bytes()
            assert (raw.splitlines()==local.splitlines() if name=="LICENSE" else raw==local), name
    assert results[0][0]=="dragula"
    combined=results[0][2]
    for name,info,notice in results[1:]:
        combined+=f"\n\n--- {name} {info['version']} ---\n\n".encode()+notice
    provenance=json.loads((VENDOR/"PROVENANCE.json").read_bytes())
    records={name:info for name,info,_ in results}
    assert records==provenance["dragula_packages"]
    assert combined==(VENDOR/"LICENSE-dragula").read_bytes().replace(b"\r\n",b"\n")
    print("Verified jKanban and",len(records),"npm archives")


if __name__=="__main__":
    if not __debug__:
        raise RuntimeError("Verification requires assertions")
    main()
