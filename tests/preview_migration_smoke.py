"""Trusted Windows archives only. No live Codex connection or production database."""
import os, subprocess, sys, tempfile, zipfile, hashlib
from pathlib import Path

legacy, previous, current = map(Path, sys.argv[1:])
with tempfile.TemporaryDirectory() as temp:
    base = Path(temp).resolve()
    old, new, project, target = (base/n for n in ("old","new","旧 工作台","恢复 副本"))
    for archive, path in ((previous,old),(current,new)):
        with zipfile.ZipFile(archive) as z:
            z.extractall(path)
    env = dict(os.environ, CODEX_HOME=str(base))
    def run(root,*args):
        subprocess.run([root/"runtime/python.exe","-I","-B","-X","utf8",*args],
                       cwd=root,env=env,check=True,timeout=90)
    run(old,"scripts/windows_setup.py","install","--root",project)
    config=base/"config.toml"
    config.write_text(f"""[mcp_servers.control_console]
args=['--project-root','{project}','--state','{project/"var/workflow.sqlite3"}']
env={{NAICONSOLES_BOARD_URL='http://127.0.0.1:11718/api/progress'}}
""",encoding="utf8")
    run(project,"-c","""import new_task as n
from pathlib import Path
n.submit(Path.cwd()/"var",dict(task_id="OLD",project="迁移测试",worker="test",goal="验证",
 criteria="OK",deps="",next="检查",constraints="",inputs=""),n.owner())
import review_task as rt
var=Path.cwd()/"var"
flow=n.Workflow(var/"workflow.sqlite3")
for gen in (1,2):
    if gen==2:
        rt.decide(var,rt.preview(var,"OLD"),"reject","缺少记录",False,"第1行","补充记录")
        rt.rework(var,rt.rework_preview(var,"OLD"))
        rt.control(var,rt.control_preview(var,"OLD"),"resume","测试")
    token=flow.claim("test",task_id="OLD")["claim_token"]
    flow.start("OLD","test",token)
    rel=rt.revision_dir(gen)+"/report.txt"
    scope=f"v{gen}"
    flow.write_artifact("OLD","test",token,scope,gen,rel,"报告 "+scope)
    flow.result("OLD","test",token,{"scope_version":scope,"summary":"OK","artifacts":[{"path":rel}]})
""")
    def snapshot():
        import sqlite3, shutil
        # Read copies so the comparison cannot itself checkpoint the source.
        db=project/"var/workflow.sqlite3"
        with tempfile.TemporaryDirectory(dir=base) as tmp:
            for f in (db,db.with_name(db.name+"-wal")):
                if f.exists():
                    shutil.copyfile(f,Path(tmp)/f.name)
            conn=sqlite3.connect(Path(tmp)/db.name)
            try:
                assert conn.execute("pragma integrity_check").fetchone()==("ok",)
                rows=tuple(conn.iterdump())
            finally:
                conn.close()
        return {db:rows} | {p:hashlib.sha256(p.read_bytes()).digest() for p in [config,*project.rglob("*")]
                if p.is_file() and "backups" not in p.parts and p not in (db,db.with_name(db.name+"-wal"),db.with_name(db.name+"-shm"))}
    before=snapshot()
    run(new,"-c","""import sys,runpy,json
from pathlib import Path
import backup_local as b, windows_setup as s
legacy,project,target=map(Path,sys.argv[1:])
assert json.loads((legacy/"plugin.json").read_bytes())["version"]=="0.2.0"
root,port=runpy.run_path(str(legacy/"desktop.py"))["settings"]()
assert (root,port)==(project,11718)
bundle=b.create(root/"var")
info=b.verify(bundle)
assert info["tasks"]==1
s.migrate(Path.cwd(),bundle,target,info["manifest_hash"])
""",legacy.resolve(),project,target)
    after=snapshot()
    assert before==after,[str(p.relative_to(base)) for p in before.keys()|after.keys() if before.get(p)!=after.get(p)]
    project.rename(base/"offline")
    run(target,"-c","""import console_host,backup_local as b
from pathlib import Path
assert [r["task_id"] for r in console_host.snapshot(project="迁移测试")["tasks"]]==["OLD"]
import review_task as rt
var=Path.cwd()/"var"
review=rt.preview(var,"OLD",project="迁移测试")
assert [e["text"] for e in review["entries"]]==["报告 v2"]
rt.decide(var,review,"accept","补交通过",True,project="迁移测试")
assert rt.control_preview(var,"OLD")["status"]=="accepted"
info=b.verify(b.create(var))
assert info["tasks"]==1 and info["artifacts"]==2,info
print("PASS: accepted migrated revision, both artifacts verified")
print("PASS: independent query and backup",console_host.HOST_VERSION)""")
