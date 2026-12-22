"""Exercise two trusted local Windows builds in a disposable installation."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import windows_setup as setup


def exercise(old, candidate, *, check_review=False, check_native=False, check_interrupt=False, check_browser=False):
    env = {k:v for k,v in os.environ.items() if not k.upper().startswith(("PYTHON","TCL_","TK_"))}
    env["PATH"] = str(Path(os.environ["SystemRoot"]) / "System32")
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder).resolve()
        home = base / "测试 安装"
        var = home / "var"
        def run(root, *args):
            subprocess.run([setup.python_for(root), "-B", "-X", "utf8", *args],
                           cwd=root, env=env, timeout=60, check=True)
        def action(root, verb):
            run(root, "scripts/windows_setup.py", verb, "--root", str(home))
        def snapshot():
            return {p.relative_to(var):setup.sha(p) for p in var.rglob("*")
                    if p.is_file() and p != var / "desktop-release.json"}
        first, second = base / "old", base / "candidate"
        for package, target in [(old,first),(candidate,second)]:
            with zipfile.ZipFile(package) as archive:
                archive.extractall(target)
        original, updated = setup.verify(first), setup.verify(second)
        assert original != updated
        print("Versions",original["version"],updated["version"])
        def interrupt_runtime():
            command=[setup.python_for(second),"-B","-X","utf8"]
            code="""import os,sys,windows_setup as s
from pathlib import Path
home=Path(sys.argv[1])
move=s.move_program_file
def stop(src,dst,**kwargs):
    move(src,dst,**kwargs)
    if dst==home/'runtime':
        os._exit(71)
s.move_program_file=stop
s.deploy(Path.cwd(),home,'install')
"""
            def status(*args):
                return subprocess.run(command+list(args),cwd=second,env=env,timeout=120).returncode
            assert status("-c",code,str(home))==71
            assert (home/"runtime/python.exe").is_file()
            assert status("scripts/windows_setup.py","install","--root",str(home))==2
            assert not (home/".nai-history/pending.json").exists()
        if check_interrupt:
            interrupt_runtime()
            assert not (home/"runtime").exists() and not (home/setup.MANIFEST).exists()
        action(first, "install")
        run(home, "-c", """from pathlib import Path
import new_task as nt
nt.submit(Path.cwd()/"var",dict(task_id="UPGRADE",project="升级验证",worker="test",goal="保留任务",
          criteria="OK",deps="",next="检查",constraints="",inputs=""),nt.owner())""")
        # Use non-default settings so an accidental migration reset is observable.
        config=var/"config"
        (config/"controller-hook-policy.json").write_text(json.dumps(
            dict(session_ids=["upgrade-fixture"],responsibility_bindings={})),encoding="utf8")
        (config/"board-bindings.json").write_text(json.dumps(
            dict(schema_version=1,bindings=[dict(role="fixture",thread_id="upgrade-fixture",
                 tasks=[dict(task_id="UPGRADE",worker="test",acceptor="fixture")])])),encoding="utf8")
        before = snapshot()
        if check_interrupt:
            stamp=(var/"desktop-release.json").read_bytes()
            interrupt_runtime()
            assert setup.verify(home)==original and before==snapshot()
            assert stamp==(var/"desktop-release.json").read_bytes()
            print("PASS: interrupted fresh install and upgrade after bundled runtime move")
        assert any(p.name=="package.json" for p in before)
        for verb, expected in [("install",updated),("rollback",original),("install",updated)]:
            action(second, verb)
            assert setup.verify(home) == expected
            for name in set(original["files"])-set(updated["files"]):
                assert (home/name).exists()==(expected==original),name
            marker=json.loads((var/"desktop-release.json").read_bytes())
            assert marker["version"]==expected["version"]
            run(home,"-c","import desktop,console_host; assert desktop.PLUGIN_VERSION==console_host.HOST_VERSION=="+repr(expected["version"]))
            assert before == snapshot(), set(before.items()) ^ set(snapshot().items())
            if check_browser and expected == updated:
                run(home,str(Path(__file__).resolve().with_name("roles_browser_smoke.py")),"--installed")
                assert setup.verify(home)==updated and before==snapshot()
            if check_native and expected == updated:
                run(home,str(Path(__file__).resolve().with_name("installed_review_flow.py")))
                run(home,str(Path(__file__).resolve().with_name("native_layout_smoke.py")),"--installed")
                assert before == snapshot()
            if check_interrupt and expected == updated:
                run(home,str(Path(__file__).resolve().with_name("installed_backup_interrupt.py")))
                assert before == snapshot()
            if check_review and expected == updated:
                run(home,str(Path(__file__).resolve().with_name("installed_account_smoke.py")),"selftest")
                run(home,str(Path(__file__).resolve().with_name("installed_commit_smoke.py")))
                assert before == snapshot()
                run(home, "-c", """from pathlib import Path
import shutil,tempfile,tkinter as tk
import console_host,review_task
with tempfile.TemporaryDirectory() as d:
    root=Path(d).resolve()
    var=shutil.copytree(Path.cwd()/"var",root/"var")
    console_host.HOME=root
    page=console_host.snapshot(project="升级验证",limit=1)
    assert page["matched"]==1 and page["tasks"][0]["task_id"]=="UPGRADE"
    assert len(page["list_revision"])==64
    assert console_host.snapshot(offset=1,project="升级验证")["list_revision"]==page["list_revision"]
    app=tk.Tk()
    app.withdraw()
    fields,checked,yes,no=review_task.build_window(app,var)
    buttons={w.winfo_name():w for f in fields[0].master.winfo_children() for w in f.winfo_children()}
    assert "locate" in buttons
    buttons["refresh"].invoke()
    assert yes.instate(["disabled"]) and no.instate(["disabled"])
    app.destroy()
    print("PASS: bundled filtered query, revision and review controls")""")
                assert before == snapshot()
            run(home, "-c", """from pathlib import Path
import sqlite3,new_task,tempfile,shutil
tmp=tempfile.TemporaryDirectory()
folder=Path(tmp.name)
for f in (Path.cwd()/"var").glob("workflow.sqlite3*"):
    shutil.copyfile(f,folder/f.name)
db=sqlite3.connect((folder/"workflow.sqlite3").as_uri()+"?mode=ro",uri=True)
assert db.execute("pragma integrity_check").fetchone()==("ok",)
assert db.execute("select acceptor from tasks where task_id='UPGRADE'").fetchone()==(new_task.owner(),)
db.close()
tmp.cleanup()""")
        # Test rollback after real writes, independently of the unchanged-data checks.
        run(home, "-c", """from pathlib import Path
import new_task as nt
nt.submit(Path.cwd()/"var",dict(task_id="AFTER",project="回退验证",worker="test",goal="新版创建",
          criteria="OK",deps="",next="检查",constraints="",inputs=""),nt.owner())""")
        after = snapshot()
        mutable = {Path(name) for name in ("workflow.sqlite3", "workflow.sqlite3-wal",
                                           "workflow.sqlite3-shm", "config/task-projects.json")}
        changed = [k for k,v in before.items() if k not in mutable and after.get(k)!=v]
        assert not changed, changed
        for verb, expected in [("rollback",original),("install",updated)]:
            action(second,verb)
            assert setup.verify(home)==expected and snapshot()==after
            run(home,"-c","""import console_host, tempfile, shutil
from pathlib import Path
with tempfile.TemporaryDirectory() as folder:
    console_host.HOME=Path(folder)
    shutil.copytree(Path.cwd()/"var",console_host.HOME/"var")
    for project,task in [("升级验证","UPGRADE"),("回退验证","AFTER")]:
        page=console_host.snapshot(project=project)
        assert [row["task_id"] for row in page["tasks"]]==[task],task
    print("PASS: both generations readable",console_host.HOST_VERSION)""")
        before=after
        action(second,"uninstall")
        assert before == snapshot()
        print("PASS: upgrade, rollback, re-upgrade, uninstall",len(before),"preserved files after new writes")


if __name__ == "__main__":
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument("old",type=Path)
    parser.add_argument("candidate",type=Path)
    parser.add_argument("--check-review",action="store_true")
    parser.add_argument("--check-native",action="store_true")
    parser.add_argument("--check-interrupt",action="store_true")
    parser.add_argument("--check-browser",action="store_true")
    exercise(**vars(parser.parse_args()))
