"""Terminate synthetic backup and recovery writers at publication boundaries."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

import backup_local as backup
import new_task as nt


def child(base, phase):
    var=base/"var"
    assert (base/"synthetic.flag").is_file()
    if phase=="backup-raw":
        def stop_before_isolation(db):
            assert db.execute("SELECT claim_token FROM tasks").fetchone()[0]
            os._exit(93)
        backup.isolate_snapshot=stop_before_isolation
    rename=Path.rename
    def publish(path, target):
        if phase.startswith("backup") and target.parent==var/"backups" or target==base/"recovered":
            if phase.endswith("before"):
                os._exit(91)
            rename(path,target)
            os._exit(92)
        return rename(path,target)
    Path.rename=publish
    if phase.startswith("backup"):
        backup.create(var)
    else:
        original=var/"backups"/(base/"original").read_text()
        backup.recover(var,original,base/"recovered",backup.verify(original)["manifest_hash"])
    raise AssertionError("Publication not intercepted")


def run(base):
    var=base/"var"
    (base/"synthetic.flag").touch()
    (var/"board").mkdir(parents=True)
    (var/"board/roles.json").write_text("[]")
    (var/"config").mkdir()
    nt.Workflow(var/backup.DB)
    old=backup.create(var)
    (base/"original").write_text(old.name)
    nt.submit(var,dict(task_id="QA-RECOVERY",project="Demo",worker="test",goal="test",
              criteria="one",deps="",next="check",constraints="",inputs=""),nt.owner())
    claim=nt.Workflow(var/backup.DB).claim("test",task_id="QA-RECOVERY",lease_seconds=300)
    token=claim["claim_token"]
    result=subprocess.run([sys.executable,"-B","-X","utf8",str(Path(__file__).resolve()),
                           str(base),"backup-raw"],timeout=25)
    assert result.returncode==93
    def check_staging():
        for directory in var.glob(".nai-backup-*"):
            for path in directory.rglob("*"):
                if path.is_file():
                    assert token.encode() not in path.read_bytes(),"Live lease in backup staging"
    check_staging()
    print("PASS: interruption before isolation leaves no live token in staging")
    store=var/"backups"
    target=base/"recovered"
    for count,phase in enumerate(("backup-before","backup-after","restore-before","restore-after"),1):
        result=subprocess.run([sys.executable,"-B","-X","utf8",str(Path(__file__).resolve()),
                               str(base),phase],timeout=25)
        assert result.returncode==(91 if phase.endswith("before") else 92)
        check_staging()
        bundles=list(store.iterdir())
        assert len(bundles)==count, ("Incomplete directory in backup store",phase,len(bundles))
        for bundle in bundles:
            info=backup.verify(bundle)
            assert info["tasks"]==info["isolated"]==int(bundle!=old)
        assert target.exists()==(phase=="restore-after")
        # The active source can have committed WAL frames.
        conn=sqlite3.connect((var/backup.DB).as_uri()+"?mode=ro",uri=True)
        try:
            assert conn.execute("PRAGMA integrity_check").fetchall()==[("ok",)]
            assert conn.execute("SELECT task_id,status,claim_token FROM tasks").fetchall()==[("QA-RECOVERY","claimed",token)]
        finally:
            conn.close()
        print("PASS: clean backup store and intact source",phase)
    secret=var/".claims/qa-token"
    secret.parent.mkdir(exist_ok=True)
    secret.write_bytes(token.encode())
    alias=var/"evidence/qa-attachment.bin"
    os.link(secret,alias)
    before=set(store.iterdir())
    try:
        backup.create(var)
    except ValueError as exc:
        assert "硬链接" in str(exc)
    else:
        raise AssertionError("Shared credential file included in backup")
    assert before==set(store.iterdir()) and secret.read_bytes()==token.encode()
    alias.unlink()
    isolated=base/"isolated"
    info=backup.verify(backup.create(var),isolated)
    assert info["isolated"]==1 and not (isolated/".claims").exists()
    assert all(token.encode() not in f.read_bytes() for f in isolated.rglob("*") if f.is_file())
    with sqlite3.connect((isolated/backup.DB).as_uri()+"?mode=ro&immutable=1",uri=True) as db:
        assert db.execute("select status,claim_token,lease_until from tasks").fetchall()==[("recovery_required",None,None)]
    db.close()
    print("PASS: hard-linked credential refused and restored snapshot has no live lease")
    assert backup.inspect_db(target/backup.DB)["tasks"]==0
    assert json.loads((var/"config/task-projects.json").read_bytes())["bindings"][0]["project"]=="Demo"


if __name__=="__main__":
    if len(sys.argv)==1:
        with tempfile.TemporaryDirectory() as folder:
            run(Path(folder).resolve())
    else:
        child(Path(sys.argv[1]),sys.argv[2])
