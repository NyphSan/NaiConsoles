"""Windows per-user backups. Restore into a fresh staging directory only."""
import argparse
from contextlib import closing
import ctypes as ct
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path
import sqlite3
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
CONFIG = {"task-projects.json","board-bindings.json", "dispatch-bindings.json", "workflow-service.json",
          "controller-hook-policy.json", "control-console.mcp.json"}
DB = "workflow.sqlite3"


class Blob(ct.Structure):
    _fields_ = [("size", ct.c_uint32), ("data", ct.c_void_p)]


def protect(data, decrypt=False):
    # DPAPI binds confidential state to the current Windows user profile.
    if os.name != "nt":
        raise OSError("Windows DPAPI required")
    buf = ct.create_string_buffer(data)
    src = Blob(len(data), ct.addressof(buf))
    dst = Blob()
    api = ct.windll.crypt32
    fn = api.CryptUnprotectData if decrypt else api.CryptProtectData
    if not fn(ct.byref(src), None, None, None, None, 1, ct.byref(dst)):
        raise ct.WinError()
    try:
        return ct.string_at(dst.data, dst.size)
    finally:
        ct.windll.kernel32.LocalFree(ct.c_void_p(dst.data))


def digest(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def allowed(name):
    parts = name.split("/")
    if any(not part or part in (".","..") or ":" in part or "\\" in part or
           part.rstrip(". ") != part or getattr(os.path,"isreserved",lambda value: Path(value).is_reserved())(part) for part in parts):
        return False
    return (name in (DB,"board/roles.json","board/progress/current.json") or
            (len(parts)==2 and parts[0]=="config" and parts[1] in CONFIG) or
            (len(parts)==4 and parts[:3]==["board","progress","reports"] and name.endswith(".json")) or
            (parts[0] in ("evidence","releases") and len(parts)>1 and
             not any(x.lower() in (".claims","receipts",".env") for x in parts)))


def require_single_link(file):
    if file.stat().st_nlink != 1:
        raise ValueError("备份源包含硬链接，无法确认文件归属。请核对工作库、配置、报告和证据，使用独立文件后重试。")


def inventory(var):
    out = {}
    for base in ("board", "config", "evidence"):
        folder = var/base
        for file in [folder, *folder.rglob("*")]:
            if file.is_symlink() or file.resolve()!=file:
                raise ValueError("Linked backup source")
            name = file.relative_to(var).as_posix()
            if file.is_file() and allowed(name):
                require_single_link(file)
                out[name] = digest(file)
    if "board/roles.json" not in out:
        raise ValueError("Missing roles")
    return out


def inspect_db(file):
    db = sqlite3.connect(file.as_uri()+"?mode=ro&immutable=1",uri=True)
    try:
        if db.execute("pragma integrity_check").fetchall()!=[("ok",)]:
            raise ValueError("Database integrity check failed")
        return {table:db.execute("select count(*) from "+table).fetchone()[0]
                for table in ("tasks","workflow_events")}
    finally:
        db.close()


def encode(source, target):
    with source.open("rb") as src, target.open("xb") as dst:
        while block := src.read(1024*1024):
            sealed = protect(block)
            dst.write(len(sealed).to_bytes(4,"little"))
            dst.write(sealed)


def decode(source,target):
    with source.open("rb") as src, target.open("xb") as dst:
        while header := src.read(4):
            size = int.from_bytes(header,"little")
            if len(header)!=4 or not 0<size<=2*1024*1024:
                raise ValueError("Invalid backup chunk")
            chunk = src.read(size)
            if len(chunk)!=size:
                raise ValueError("Truncated backup")
            dst.write(protect(chunk,True))


def isolate_snapshot(db):
    """Invalidate live leases in a private copy, including older backup formats."""
    columns = {r[1] for r in db.execute("pragma table_info(tasks)")}
    if "claim_token" not in columns:
        return 0
    db.execute("pragma journal_mode=delete")
    db.execute("pragma secure_delete=on")
    active = db.execute("select task_id,package_generation,status from tasks where status in ('claimed','running')").fetchall()
    now = datetime.now(timezone.utc).timestamp()
    with db:
        for task,generation,status in active:
            db.execute("update tasks set status='recovery_required',updated_at=? where task_id=?", (now,task))
            db.execute("""insert into workflow_events(event_id,task_id,package_generation,kind,actor,created_at,payload)
                          values(?,?,?,'snapshot_lease_invalidated','backup_local',?,?)""",
                       (uuid.uuid4().hex,task,generation,now,json.dumps({"prior_status":status})))
        db.execute("update tasks set claim_token=null,lease_until=null where claim_token is not null or lease_until is not null")
    db.execute("vacuum")
    return len(active)


def check_package_history(db,row,stage,rel,current):
    """Resolve immutable event paths by package identity, even after multiple moves."""
    generation=row["package_generation"]
    if type(generation) is not int or generation<1:
        raise ValueError("任务代次异常")
    checked=0
    expected=1
    events=db.execute("""SELECT package_generation,payload FROM workflow_events
        WHERE task_id=? AND kind='result' ORDER BY event_seq""",(row["task_id"],))
    with closing(events):
        for number,raw in events:
            if number!=expected or number>generation:
                raise ValueError("交付历史缺失或代次重复")
            expected+=1
            event=json.loads(raw)
            result=event["result"]
            if event["scope_version"]!=f"v{number}" or result["scope_version"]!=event["scope_version"]:
                raise ValueError("交付历史范围不一致")
            for item in result["artifacts"]:
                path=Path(item["path"])
                if not path.is_absolute() or ".." in path.parts:
                    raise ValueError("历史交付路径异常")
                # Only inspect path components. The original drive may no longer exist.
                package=next((parent for parent in reversed(path.parents)
                              if parent.parts[-3:]==rel.parts),None)
                if package is None:
                    raise ValueError("历史交付与任务包不匹配")
                relative=path.relative_to(package)
                bound=Path("deliverables")
                if number>1:
                    bound=bound/f"revision-{number}"
                if not relative.is_relative_to(bound) or not allowed((rel/relative).as_posix()):
                    raise ValueError("交付超出本轮目录")
                if number==generation:
                    item["path"]=str(Path(row["artifact_root"])/relative)
                    continue
                file=stage/rel/relative
                if not file.is_file() or file.stat().st_size!=item["size"] or digest(file)!=item["sha256"]:
                    raise ValueError(f"任务 {row['task_id']} 的 v{number} 历史原件缺失或已变化")
                checked+=1
            if number==generation and result!=current:
                raise ValueError("当前交付与历史记录不一致")
    if expected!=generation+int(row["result"] is not None):
        raise ValueError("交付历史与当前代次不一致")
    return checked


def check_acceptance(db,row,criteria,*,release=False):
    from review_task import accepted_evidence
    receipts=db.execute("""SELECT actor,payload FROM workflow_events
        WHERE task_id=? AND package_generation=? AND kind='accepted' LIMIT 2""",
        (row["task_id"],row["package_generation"])).fetchall()
    if not receipts and row["status"]!="accepted":
        return
    try:
        if len(receipts)!=1 or row["status"]!="accepted":
            raise ValueError
        actor,raw=receipts[0]
        receipt=json.loads(raw)
        decision=row["acceptance_decision"]
        if (actor!=row["acceptor"] or actor!=row["accepted_by"] or
                not isinstance(decision,str) or not decision.strip() or receipt["decision"]!=decision):
            raise ValueError
        if release:
            # Release events keep their original absolute paths across migrations.
            root=Path(row["artifact_root"])
            recorded=receipt["result"]
            for item in recorded["artifacts"]:
                path=Path(item["path"])
                if not path.is_absolute() or ".." in path.parts:
                    raise ValueError
                prefix=next((parent for parent in path.parents if parent.parts[-2:]==root.parts[-2:]),None)
                if prefix is None:
                    raise ValueError
                item["path"]=str(root/path.relative_to(prefix))
            if recorded!=json.loads(row["result"]):
                raise ValueError
        else:
            accepted_evidence(row,receipt,criteria)
    except (KeyError,TypeError,ValueError,IndexError) as exc:
        raise ValueError("验收记录与本轮交付不一致，请核对任务 "+row["task_id"]) from exc


def check_evidence(stage,destination):
    """Resolve source paths lexically. Never read an artifact from the source machine."""
    db = sqlite3.connect(stage/DB)
    db.row_factory = sqlite3.Row
    try:
        columns = {r[1] for r in db.execute("pragma table_info(tasks)")}
        if "artifact_root" not in columns:
            return 0,0
        if destination is not None:
            isolate_snapshot(db)
        checked = 0
        historical = 0
        with db, closing(db.execute("select * from tasks")) as tasks:
            for row in tasks:
                root = Path(row["artifact_root"])
                payload = json.loads(row["payload"])
                ref = Path(row["package_ref"])
                if not root.is_absolute() or Path(payload["artifact_root"])!=root or Path(payload["package_ref"])!=ref:
                    raise ValueError("任务路径不一致")
                release = root.parent.name=="releases"
                if release:
                    if not re.fullmatch(r"[A-Za-z0-9._-]+",root.name) or root.name!=row["task_id"]:
                        raise ValueError("发版目录与任务不匹配")
                    rel = Path("releases",root.name)
                    doc = Path("evidence","release-docs",ref.name)
                    if (ref.suffix.lower()!=".md" or ref not in (root.parent.parent.parent/"docs"/ref.name,
                            root.parent.parent/doc) or not allowed(doc.as_posix())):
                        raise ValueError("发版任务文档路径异常，请保留备份并核对来源。")
                    if not (stage/doc).is_file():
                        raise ValueError("缺少发版任务文档，无法完整恢复。请保留原备份，选择包含文档的备份。若原工作库和文档仍在，可用新版另建当前快照。")
                    if destination is not None:
                        (stage/rel).mkdir(parents=True,exist_ok=True)
                else:
                    if root.parent.name!="packages" or root.parent.parent.name!="evidence":
                        raise ValueError("外部任务证据未纳入本机备份，无法保证完整恢复")
                    rel = Path("evidence","packages",root.name)
                    doc = rel/"package.json"
                    if not allowed(doc.as_posix()) or ref!=root/"package.json":
                        raise ValueError("任务包路径异常")
                    from review_task import verify_contract
                    try:
                        _,fields,_,_=verify_contract(db,row,stage/doc,row["acceptor"])
                    except (ValueError,KeyError,TypeError,OSError,AttributeError) as exc:
                        raise ValueError(f"任务 {row['task_id']} 的任务包与工作库不一致，请核对原始包和补交记录") from exc
                    if destination is not None:
                        number=row["package_generation"]
                        folder=stage/rel/"deliverables"
                        folder.mkdir(exist_ok=True)
                        if isinstance(number,int) and number>1:
                            (folder/f"revision-{number}").mkdir(exist_ok=True)
                result = json.loads(row["result"]) if row["result"] else {}
                if not release:
                    historical+=check_package_history(db,row,stage,rel,result)
                check_acceptance(db,row,None if release else fields["criteria"],release=release)
                for item in result.get("artifacts",[]):
                    path = Path(item["path"])
                    if not release:
                        path.relative_to(root/"deliverables")
                    child = rel/path.relative_to(root)
                    if not allowed(child.as_posix()):
                        raise ValueError("交付文件路径异常")
                    file = stage/child
                    if not file.is_file() or file.stat().st_size!=item["size"] or digest(file)!=item["sha256"]:
                        raise ValueError("交付证据缺失或与提交记录不一致")
                    checked += 1
                    if destination is not None:
                        item["path"] = str(destination/child)
                if destination is not None:
                    payload.update(artifact_root=str(destination/rel),package_ref=str(destination/doc))
                    def dump(value):
                        return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False)
                    db.execute("update tasks set artifact_root=?,package_ref=?,payload=?,result=? where task_id=?",
                               (payload["artifact_root"],payload["package_ref"],dump(payload),
                                dump(result) if row["result"] else None,row["task_id"]))
        return checked+historical,historical
    finally:
        db.close()


def create(var):
    var = var.resolve()
    if (var/DB).resolve()!=var/DB:
        raise ValueError("Unexpected database path")
    require_single_link(var/DB)
    for suffix in ("-wal","-shm","-journal"):
        sidecar=var/(DB+suffix)
        if sidecar.is_symlink():
            raise ValueError("Unexpected database path")
        if sidecar.exists():
            require_single_link(sidecar)
    store = var/"backups"
    store.mkdir(exist_ok=True)
    if store.resolve()!=store:
        raise ValueError("Unexpected backup path")
    now = datetime.now(timezone.utc)
    target = store/(now.strftime("%Y%m%dT%H%M%SZ")+"-"+uuid.uuid4().hex[:8])
    # A killed process cannot clean up. Keep plaintext and incomplete bundles
    # outside the exportable backup store, on the same volume for publication.
    with tempfile.TemporaryDirectory(dir=var,prefix=".nai-backup-") as tmp:
        stage = Path(tmp)
        bundle = stage/"bundle"
        bundle.mkdir()
        src = sqlite3.connect((var/DB).as_uri()+"?mode=ro",uri=True)
        try:
            version = src.execute("pragma data_version").fetchone()
            files = inventory(var)
            # Never write an unrevoked lease to a backup staging file.
            with closing(sqlite3.connect(":memory:")) as db:
                db.execute("pragma temp_store=memory")
                src.backup(db)
                isolated = isolate_snapshot(db)
                with closing(sqlite3.connect(stage/DB)) as clean:
                    db.backup(clean)
            docs = {}
            if any(r[1]=="package_ref" for r in src.execute("pragma table_info(tasks)")):
                for folder,ref,result in src.execute("select artifact_root,package_ref,result from tasks"):
                    if Path(folder).parent==var/"releases" and result:
                        for item in json.loads(result).get("artifacts",[]):
                            artifact = Path(item["path"])
                            artifact.relative_to(Path(folder))
                            key = artifact.relative_to(var).as_posix()
                            if not allowed(key) or artifact.resolve()!=artifact or artifact.stat().st_nlink!=1:
                                raise ValueError("发版交付路径异常")
                            docs[key] = artifact
                    path = Path(ref)
                    if Path(folder).parent==var/"releases" and path.parent==var.parent/"docs":
                        name = "evidence/release-docs/"+path.name
                        if (not allowed(name) or path.suffix.lower()!=".md" or path.resolve()!=path
                                or path.stat().st_nlink!=1 or name in files):
                            raise ValueError("发版文档路径异常或重名")
                        docs[name] = path
            original = files.copy()
            files.update({k:digest(v) for k,v in docs.items()})
            counts = inspect_db(stage/DB)
            for i,name in enumerate([DB,*sorted(files)]):
                file = stage/DB if name==DB else docs.get(name,var/name)
                encode(file,bundle/str(i))
            if original!=inventory(var) or any(digest(v)!=files[k] for k,v in docs.items()) or src.execute("pragma data_version").fetchone()!=version:
                raise ValueError("Source changed during backup; retry")
        finally:
            src.close()
        manifest = dict(version=1, isolated=isolated, created=now.isoformat(),counts=counts,
                        files={DB:digest(stage/DB), **dict(sorted(files.items()))})
        (bundle/"manifest").write_bytes(protect(json.dumps(manifest).encode()))
        verify(bundle)
        bundle.rename(target)
    return target


def check_report_projection(state, reports):
    """Compare the current board with immutable originals, one report at a time."""
    indexed = state["reports"]
    latest = state.get("role_latest", {})
    tasks = state.get("tasks", {})
    if not isinstance(latest, dict) or not isinstance(tasks, dict):
        raise ValueError("Invalid report references")
    by_report = {}
    for key, row in tasks.items():
        if not isinstance(row, dict) or not isinstance(row.get("report_id"), str):
            raise ValueError("Invalid board task reference")
        by_report.setdefault(row["report_id"], set()).add(key)
    if any(not isinstance(ref, str) or ref not in indexed for ref in [*latest.values(), *by_report]):
        raise ValueError("Unknown report reference")

    active = set()
    matched = set()
    recorded = set()
    for report in reports:
        payload = json.loads(report.read_bytes())
        ref = payload.get("report_id") if isinstance(payload, dict) else None
        if not isinstance(ref, str) or hashlib.sha256(ref.encode()).hexdigest() != report.stem:
            raise ValueError("Report identity mismatch")
        if ref not in indexed:
            raise ValueError("Report missing from index")
        meta = indexed[ref]
        if not isinstance(meta, dict):
            raise ValueError("Invalid report metadata")
        rows = payload.get("tasks")
        keys = ("thread_id", "role", "reported_at", "received_at")
        if not isinstance(rows, list) or any(not isinstance(payload.get(k), str) or not payload[k] for k in keys):
            raise ValueError("Invalid report content")
        common = {k: payload[k] for k in keys}
        common["source_class"] = payload.get("source_class", "role_self_report")
        note = payload.get("coverage_note", "")
        expected = dict(common, task_count=len(rows), coverage_note=note)
        if any(meta.get(k) != value for k, value in expected.items()):
            raise ValueError("岗位报告索引与原件不一致，请核对报告来源和任务数")
        identity = common["thread_id"] + ":" + common["role"]
        current = latest.get(identity) == ref
        if current:
            if common["source_class"] != "role_self_report":
                raise ValueError("复核记录不能替代岗位自报")
            matched.add(identity)
        pending = by_report.get(ref, set())
        for item in rows:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                raise ValueError("Invalid report task")
            key = common["thread_id"] + ":" + item["id"]
            recorded.add(key)
            if current:
                active.add((identity, key))
            if key not in pending:
                continue
            original = dict(item, **common, report_id=ref)
            if common["source_class"] == "board_review":
                original["coverage_note"] = note
            projected = dict(tasks[key])
            projected.pop("stale_in_latest_report", None)
            original.pop("stale_in_latest_report", None)
            if json.dumps(original, sort_keys=True) != json.dumps(projected, sort_keys=True):
                raise ValueError("岗位任务与报告原件不一致，请核对进度和验收记录")
            pending.remove(key)
        if pending:
            raise ValueError("岗位报告原件缺少对应任务")
    if matched != set(latest):
        raise ValueError("岗位最新报告与绑定身份不一致")
    if recorded != set(tasks):
        raise ValueError("岗位任务索引不完整，请核对历史报告")
    for key, row in tasks.items():
        identity = row["thread_id"] + ":" + row["role"]
        stale = (identity, key) not in active
        if identity not in matched or row.get("stale_in_latest_report") is not stale:
            raise ValueError("岗位任务与最近报告的归属或状态不一致")
        if not stale and row["source_class"] == "role_self_report" and row["report_id"] != latest[identity]:
            raise ValueError("岗位任务未指向最新自报")


def verify(bundle,destination=None,*,expected_manifest=None,final_var=None):
    bundle = bundle.resolve()
    index_file=bundle/"manifest"
    if index_file.is_symlink() or not index_file.is_file():
        raise ValueError("找不到有效的备份清单，请选择包含 manifest 文件的完整备份目录。")
    raw = index_file.read_bytes()
    fingerprint = hashlib.sha256(raw).hexdigest()
    if expected_manifest is not None and expected_manifest != fingerprint:
        raise ValueError("所选备份已改变，请重新预览")
    manifest = json.loads(protect(raw,True))
    if manifest["version"]!=1 or DB not in manifest["files"]:
        raise ValueError("Invalid manifest")
    # Check all parts before decrypting any business data.
    for index,name in enumerate(manifest["files"]):
        part=bundle/str(index)
        if part.is_symlink() or not part.is_file():
            kind=("工作库" if name==DB else "配置" if name.startswith("config/") else
                  "岗位报告或配置" if name.startswith("board/") else "交付证据或任务包")
            raise ValueError(f"备份不完整，{kind}分卷 {index} 缺失或无效。请重新复制完整备份目录。")
    # A backup may reside on shared or read-only media. Preview locally.
    parent = None if destination is None else destination.parent.resolve()
    if destination is not None and (destination.exists() or destination.is_symlink()):
        raise FileExistsError("Recovery target must be new")
    with tempfile.TemporaryDirectory(dir=parent,prefix=".nai-restore-") as tmp:
        stage = Path(tmp)/"var"
        for i,(name,expected) in enumerate(manifest["files"].items()):
            if not allowed(name):
                raise ValueError("Invalid backup path")
            file = stage/name
            file.parent.mkdir(parents=True,exist_ok=True)
            decode(bundle/str(i),file)
            if digest(file)!=expected:
                raise ValueError("Backup checksum mismatch")
            if name.startswith(("board/","config/")):
                json.loads(file.read_bytes())
        counts = inspect_db(stage/DB)
        if counts!=manifest["counts"]:
            raise ValueError("Database counts differ")
        reports = list((stage/"board/progress/reports").glob("*.json"))
        current = stage/"board/progress/current.json"
        state = json.loads(current.read_bytes()) if current.exists() else {"reports":{}}
        if not isinstance(state,dict) or not isinstance(state.get("reports"),dict):
            raise ValueError("Invalid report index")
        indexed = state["reports"]
        for key in indexed:
            expected = hashlib.sha256(key.encode()).hexdigest()+".json"
            if not (stage/"board/progress/reports"/expected).is_file():
                raise ValueError("Missing indexed report")
        check_report_projection(state, reports)
        artifacts,historical = check_evidence(stage,(final_var or destination).resolve() if destination is not None else None)
        if destination is not None:
            counts = inspect_db(stage/DB)
            stage.rename(destination)
        return dict(config_files=sum(n.startswith("config/") for n in manifest["files"]),artifacts=artifacts,historical_artifacts=historical,isolated=manifest.get("isolated",0),manifest_hash=fingerprint,created=manifest["created"],**counts,reports=len(reports),files=len(manifest["files"]))


def recovery_target(var,bundle,destination):
    target=destination.absolute()
    resolved=target.resolve()
    if (resolved!=target or resolved.is_relative_to(var.resolve()) or
            resolved.is_relative_to(bundle.resolve()) or target.exists() or target.is_symlink()
            or not target.parent.is_dir()):
        raise ValueError("请选择工作库和备份目录以外的新目录，且不经过链接")
    return target


def recover(var,bundle,destination,preview_hash,*,extract_only=False):
    """Publish a fresh recovery directory only after verifying the confirmed snapshot."""
    if not isinstance(preview_hash,str) or not re.fullmatch("[0-9a-f]{64}",preview_hash):
        raise ValueError("请先校验备份并提供完整的预览标识")
    destination = recovery_target(var,bundle,destination)
    verify(bundle,expected_manifest=preview_hash)
    safety = None if extract_only else create(var)
    recovery_target(var,bundle,destination)
    result = verify(bundle,destination,expected_manifest=preview_hash)
    return dict(result,safety_backup=str(safety) if safety else None)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    commands=parser.add_subparsers(dest="action",required=True)
    commands.add_parser("create")
    commands.add_parser("verify").add_argument("bundle",type=Path)
    restore=commands.add_parser("stage")
    restore.add_argument("bundle",type=Path)
    restore.add_argument("destination",type=Path)
    restore.add_argument("--manifest-hash",required=True,help="预览返回的 manifest_hash")
    restore.add_argument("--extract-only",action="store_true",help="仅解包，不备份当前库")
    args=parser.parse_args()
    if args.action=="create":
        print(create(ROOT/"var"))
    else:
        if args.action=="verify":
            print(json.dumps(verify(args.bundle)))
        else:
            print(json.dumps(recover(ROOT/"var",args.bundle,args.destination,args.manifest_hash,
                                     extract_only=args.extract_only)))
