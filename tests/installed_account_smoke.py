"""Run with each user's trusted installed interpreter. Use only a disposable test folder."""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile

import backup_local as backup
import new_task as nt
import review_task as review

TASK="ACCOUNT-TEST"


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def snapshot(var):
    db=sqlite3.connect((var/"workflow.sqlite3").as_uri()+"?mode=ro",uri=True)
    try:
        require(db.execute("PRAGMA integrity_check").fetchall()==[("ok",)],"Database integrity")
        digest=hashlib.sha256(json.dumps(list(db.iterdump())).encode()).hexdigest()
    finally:
        db.close()
    files={p.relative_to(var).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
           for p in var.rglob("*") if p.is_file() and not
           (p.parent==var and p.name in ("workflow.sqlite3","workflow.sqlite3-shm","workflow.sqlite3-wal"))}
    files["workflow.sqlite3"]=digest
    return files


def prepare(base):
    base.mkdir()
    var=base/"var"
    (var/"config").mkdir(parents=True)
    (var/"board").mkdir()
    (var/"board/roles.json").write_text("[]")
    flow=nt.Workflow(var/"workflow.sqlite3")
    actor=nt.owner()
    for worker in (actor.removeprefix("win:"),actor.swapcase()):
        try:
            nt.submit(var,dict(task_id=TASK,project="隔离测试",worker=worker,goal="核对编号",
                              criteria="编号",deps="",next="核对",constraints="",inputs=""),actor)
        except ValueError as exc:
            require(str(exc)=="验收人与负责人必须不同","Unexpected alias refusal")
        else:
            raise AssertionError("Owner accepted as worker")
    require(not (var/"evidence").exists(),"Rejected task wrote evidence")
    print("PASS: process owner SID aliases refused before package creation")
    nt.submit(var,dict(task_id=TASK,project="隔离测试",worker="test",goal="核对编号",
                      criteria="编号",deps="",next="核对",constraints="",inputs=""),nt.owner())
    claim=flow.claim("test",lease_seconds=60,task_id=TASK)
    token=claim["claim_token"]
    flow.start(TASK,"test",token)
    path="deliverables/test.txt"
    flow.write_artifact(TASK,"test",token,"v1",claim["package_generation"],path,TASK)
    flow.result(TASK,"test",token,dict(scope_version="v1",summary="test",artifacts=[dict(path=path)]))
    bundle=backup.create(var)
    backup.verify(bundle)
    review.preview(var,TASK)
    (base/"fixture.json").write_text(json.dumps(snapshot(var)),encoding="utf8")
    print("Prepared synthetic delivery and encrypted backup")


def check(base, foreign):
    var=base/"var"
    expected=json.loads((base/"fixture.json").read_bytes())
    require(snapshot(var)==expected,"Test files changed")
    db=sqlite3.connect((var/"workflow.sqlite3").as_uri()+"?mode=ro",uri=True)
    try:
        [(actor,status)]=db.execute("SELECT acceptor,status FROM tasks WHERE task_id=?",(TASK,))
    finally:
        db.close()
    require(status=="result","Delivery no longer pending")
    if (actor!=nt.owner())!=foreign:
        raise ValueError("Wrong test account")
    [bundle]=(var/"backups").iterdir()
    if not foreign:
        require(review.preview(var,TASK)["actor"]==actor,"Owner preview failed")
        backup.verify(bundle)
    else:
        for action,reason in [
            (lambda:review.preview(var,TASK),"当前用户没有此待验收任务"),
            (lambda:review.control_preview(var,TASK),"仅本机指定验收人"),
            (lambda:nt.assign(var,TASK,"v1",1,"其他",previous="隔离测试"),"仅任务指定的本机验收人")]:
            try:
                action()
            except (ValueError, PermissionError) as exc:
                require(str(exc).startswith(reason),"Unexpected refusal")
            else:
                raise AssertionError("Unauthorized operation allowed")
        raw=(bundle/"manifest").read_bytes()
        try:
            backup.protect(raw,True)
        except OSError as exc:
            require(getattr(exc,"winerror",None) in (13,-2146893813,2148073483),"Unexpected DPAPI error")
        else:
            raise AssertionError("Foreign account decrypted backup")
    require(snapshot(var)==expected,"Test files changed after check")
    print("PASS: different account denied" if foreign else "PASS: original owner verified")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase",choices=["prepare","owner","other","selftest"])
    parser.add_argument("folder",type=Path,nargs="?")
    args=parser.parse_args()
    if args.phase=="selftest":
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp).resolve()/"fixture"
            prepare(base)
            check(base,False)
            try:
                check(base,True)
            except ValueError as exc:
                require(str(exc)=="Wrong test account","Unexpected account failure")
            else:
                raise AssertionError("Same account allowed as second user")
            print("PASS: same-user negative control only")
    elif not args.folder:
        parser.error("Specify a disposable test directory")
    elif args.phase=="prepare":
        prepare(args.folder.resolve())
    else:
        check(args.folder.resolve(),args.phase=="other")
