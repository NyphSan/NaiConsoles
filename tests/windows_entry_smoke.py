"""Run trusted Windows release entry points on a disposable non-interactive desktop."""
import argparse
import hashlib
import json
import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import sqlite3
import shutil
import tomllib
import subprocess
import win32process as wp
import win32event as we
import tempfile
import time
import uuid
import zipfile

u=c.WinDLL("user32",use_last_error=True)
u.CreateDesktopW.restype=w.HANDLE
u.CreateDesktopW.argtypes=[w.LPCWSTR,c.c_void_p,c.c_void_p,w.DWORD,w.DWORD,c.c_void_p]
u.CloseDesktop.argtypes=[w.HANDLE]
callback=c.WINFUNCTYPE(w.BOOL,w.HWND,w.LPARAM)
u.EnumDesktopWindows.argtypes=[w.HANDLE,callback,w.LPARAM]
u.EnumChildWindows.argtypes=[w.HWND,callback,w.LPARAM]
u.GetWindowTextW.argtypes=[w.HWND,w.LPWSTR,c.c_int]
u.GetDlgItem.argtypes=[w.HWND,c.c_int]
u.GetDlgItem.restype=w.HWND
u.PostMessageW.argtypes=[w.HWND,w.UINT,w.WPARAM,w.LPARAM]
u.IsWindowVisible.argtypes=[w.HWND]


def caption(hwnd):
    buf=c.create_unicode_buffer(4096)
    u.GetWindowTextW(hwnd,buf,len(buf))
    return buf.value


def windows(handle,children=False):
    result=[]
    @callback
    def collect(hwnd,_):
        if u.IsWindowVisible(hwnd):
            result.append(hwnd)
        return True
    (u.EnumChildWindows if children else u.EnumDesktopWindows)(handle,collect,0)
    return result


def exercise(archive,base,desk,name,previous=None,link=False):
    source=base/"解压 包"
    local=base/"用户 目录"
    local.mkdir()
    (base/"Desktop").mkdir()
    (base/"Documents").mkdir()
    root=local/"NaiConsoles"
    with zipfile.ZipFile(archive) as package:
        package.extractall(source)
    first=source
    if previous:
        first=base/"旧版 解压包"
        with zipfile.ZipFile(previous) as package:
            package.extractall(first)
        if json.loads((first/"nai-release.json").read_bytes())["version"]==json.loads((source/"nai-release.json").read_bytes())["version"]:
            raise ValueError("Expected distinct releases")
    env=dict(SystemRoot=os.environ["SystemRoot"],WINDIR=os.environ["SystemRoot"],
             COMSPEC=os.environ["COMSPEC"],PATH=str(Path(os.environ["SystemRoot"])/"System32"),
             TEMP=str(base),TMP=str(base),LOCALAPPDATA=str(local),USERPROFILE=str(base),
             APPDATA=str(base),PATHEXT=".COM;.EXE;.BAT;.CMD")
    startup=wp.STARTUPINFO()
    startup.lpDesktop=name

    def launch(folder,entry,steps,expected_error=None):
        cmd=env["COMSPEC"]
        proc,thread,_,_=wp.CreateProcess(cmd,f'cmd.exe /d /v:off /s /c ""{folder/entry}" <nul >entry.log 2>&1"' ,
                                        None,None,False,subprocess.CREATE_NO_WINDOW,env,str(base),startup)
        thread.Close()
        try:
            try:
                for title,needle,button in steps:
                    end=time.monotonic()+12
                    while time.monotonic()<end and we.WaitForSingleObject(proc,0)==we.WAIT_TIMEOUT:
                        handles=windows(desk)
                        window=next((h for h in handles if caption(h)==title),None)
                        if window:
                            if isinstance(needle,Path):
                                time.sleep(.6)
                                edits=[]
                                for child in windows(window,True):
                                    kind=c.create_unicode_buffer(64)
                                    u.GetClassNameW(w.HWND(child),kind,len(kind))
                                    if kind.value=="Edit":
                                        edits.append(child)
                                if not edits:
                                    time.sleep(.05)
                                    continue
                                print("picker",title,[u.GetDlgCtrlID(w.HWND(h)) for h in edits],flush=True)
                                assert len(edits)==1 and needle.is_relative_to(base)
                                assert u.SendMessageW(w.HWND(edits[0]),12,0,c.c_wchar_p(str(needle)))
                                time.sleep(.3)
                                assert needle.is_dir()
                                control=u.GetDlgItem(window,1)
                                assert control and u.PostMessageW(control,0x00F5,0,0)
                            elif button:
                                message=" ".join(map(caption,windows(window,True)))
                                required=needle if isinstance(needle,tuple) else (str(root),needle)
                                if not all(part in message for part in required):
                                    time.sleep(.05)
                                    continue
                                if button==1:
                                    controls=[]
                                    for child in windows(window,True):
                                        kind=c.create_unicode_buffer(64)
                                        u.GetClassNameW(w.HWND(child),kind,len(kind))
                                        if kind.value=="Button":
                                            controls.append(child)
                                    if len(controls)!=1:
                                        time.sleep(.05)
                                        continue
                                    control=controls[0]
                                    print("PASS: found confirmation button",caption(control),flush=True)
                                else:
                                    control=u.GetDlgItem(window,button)
                                if not control or not u.PostMessageW(control,0x00F5,0,0):
                                    raise RuntimeError("Test dialog button unavailable")
                            elif not u.PostMessageW(window,0x0010,0,0):
                                raise RuntimeError("Test window close failed")
                            break
                        time.sleep(.05)
                    else:
                        raise RuntimeError((entry,title,[(caption(h),[caption(k) for k in windows(h,True) if caption(k)][:6]) for h in windows(desk)]))
                if we.WaitForSingleObject(proc,30000)!=we.WAIT_OBJECT_0:
                    raise RuntimeError("Launcher did not exit")
                output=(base/"entry.log").read_bytes()
                if expected_error:
                    assert wp.GetExitCodeProcess(proc)==1 and b"Traceback" not in output,output[-400:]
                    assert expected_error.encode("utf8") in output,output[-400:]
                elif wp.GetExitCodeProcess(proc) or b"Traceback" in output:
                    raise RuntimeError((entry,output[-400:]))
            finally:
                if we.WaitForSingleObject(proc,0)==we.WAIT_TIMEOUT:
                    for h in windows(desk):
                        u.PostMessageW(h,0x0010,0,0)
                    we.WaitForSingleObject(proc,5000)
        finally:
            proc.Close()

    choose=("选择安装位置","使用默认目录",6)
    launch(first,"Install.cmd",[choose,("奈主控台","安装或更新",7)])
    assert not root.exists()
    print("PASS: declined install left no tree",flush=True)
    launch(first,"Install.cmd",[choose,("奈主控台","安装或更新",6)])
    db=root/"var/workflow.sqlite3"
    assert db.is_file() and (root/"nai-release.json").is_file()
    print("PASS: Install.cmd confirmed isolated default path",flush=True)
    launch(root,"NaiConsoles.cmd",[("奈主控台 · 本机管理","",0)])
    print("PASS: NaiConsoles.cmd mapped and closed management window",flush=True)
    def verify_program(package,root=root):
        expected=json.loads((package/"nai-release.json").read_bytes())
        assert json.loads((root/"nai-release.json").read_bytes())==expected
        for relative,digest in {**expected["files"],**expected["runtime"]}.items():
            assert hashlib.sha256((root/relative).read_bytes()).hexdigest()==digest,relative
        return expected["version"]

    def records(db=db):
        conn=sqlite3.connect(db.as_uri()+"?mode=ro",uri=True)
        try:
            assert conn.execute("pragma integrity_check").fetchall()==[("ok",)]
            return list(conn.iterdump())
        finally:
            conn.close()

    first_version=verify_program(first)
    if previous:
        assert (source/"Migrate.cmd").is_file(),"Missing migration entry point"
        seed="""import new_task as nt
nt.submit(nt.ROOT/"var",dict(task_id="ENTRY-01",project="测试",worker="test",goal="test",
          criteria="one",deps="",next="check",constraints="",inputs=""),nt.owner())
import review_task as rt
var=nt.ROOT/"var"
task="ENTRY-01"
flow=nt.Workflow(var/"workflow.sqlite3")
for n in (1,2):
    if n==2:
        rt.decide(var,rt.preview(var,task),"reject","缺少记录",False,"第1行","补充记录")
        rt.rework(var,rt.rework_preview(var,task))
        rt.control(var,rt.control_preview(var,task),"resume","测试")
    token=flow.claim("test",task_id=task)["claim_token"]
    flow.start(task,"test",token)
    rel=rt.revision_dir(n)+"/report.txt"
    scope=f"v{n}"
    flow.write_artifact(task,"test",token,scope,n,rel,"报告 "+scope)
    flow.result(task,"test",token,{"scope_version":scope,"summary":"ok","artifacts":[{"path":rel}]})
assert rt.preview(var,task,project="测试")["entries"][0]["text"]=="报告 v2"
"""
        subprocess.run([root/"runtime/python.exe","-B","-X","utf8","-c",seed],cwd=root,
                       env=env,creationflags=subprocess.CREATE_NO_WINDOW,check=True,timeout=30)
    def snapshot():
        files={p.relative_to(root):hashlib.sha256(p.read_bytes()).digest()
               for p in (root/"var").rglob("*") if p.is_file() and
               p.name not in ("desktop-release.json","workflow.sqlite3","workflow.sqlite3-wal","workflow.sqlite3-shm")}
        return records(),files
    baseline=snapshot()
    # Exercise the old installation before any in-place upgrade can replace its runtime.
    if (source/"Migrate.cmd").is_file():
        before_dirs=set(base.iterdir())
        launch(source,"Migrate.cmd",[("选择含 manifest 的加密备份目录","",0)])
        assert snapshot()==baseline
        # The native directory picker can initialize AppData under USERPROFILE.
        assert set(base.iterdir())-{base/"AppData"}==before_dirs-{base/"AppData"}
        assert not list(base.rglob("NaiConsoles-??????????"))
        verify_program(first)
        print("PASS: cancelled migration kept program and data",flush=True)
        if previous:
            create="""import backup_local as b, json, sys
from pathlib import Path
root=Path.cwd()
assert Path(sys.executable).resolve()==root/"runtime/python.exe" and b.ROOT==root
assert json.loads((root/"nai-release.json").read_bytes())["version"]==sys.argv[1]
var=root/"var"
config=var/"config"
# Only the disposable old instance gets non-default settings. Prove they are
# in the encrypted backup, then restore the fixture for later maintenance.
service=json.loads((config/"workflow-service.json").read_bytes())
service.update(max_executor_calls=17,poll_seconds=73,bindings=[{"worker":"old-worker"}])
settings={
    "workflow-service.json":service,
    "board-bindings.json":{"schema_version":1,"bindings":[{"role":"old-role"}]},
    "dispatch-bindings.json":[{"worker":"old-worker"}],
    "controller-hook-policy.json":{"session_ids":["old-session"],"responsibility_bindings":{}},
}
original={name:(config/name).read_bytes() for name in settings}
receipt=var/"desktop-link.json"
assert not receipt.exists()
receipt.write_text(json.dumps({"home":str(root/"old-profile")}),encoding="utf8")
try:
    for name,value in settings.items():
        (config/name).write_text(json.dumps(value),encoding="utf8")
    bundle=b.create(var)
    files=json.loads(b.protect((bundle/"manifest").read_bytes(),True))["files"]
    for name in (*settings,"control-console.mcp.json","task-projects.json"):
        assert files["config/"+name]==b.digest(config/name),name
    assert "desktop-link.json" not in files
    info=b.verify(bundle)
finally:
    receipt.unlink()
    for name,content in original.items():
        (config/name).write_bytes(content)
print(bundle)
print(info["manifest_hash"])"""
            paths=subprocess.check_output([root/"runtime/python.exe","-B","-X","utf8","-c",create,first_version],
                   cwd=root,env=env,creationflags=subprocess.CREATE_NO_WINDOW,timeout=30).decode().splitlines()
            bundle=Path(paths[-2])
            assert bundle.parent==root/"var/backups"
            before_backup=baseline
            baseline=snapshot()
            assert baseline[0]==before_backup[0]
            assert {p:v for p,v in baseline[1].items() if not p.is_relative_to(bundle.relative_to(root))}==before_backup[1]
            print("PASS: encrypted backup created by installed",first_version,"before upgrade",flush=True)
            parent=base/"迁移 目录"
            parent.mkdir()
            target=parent/("NaiConsoles-"+paths[-1][:10])
            pick=[("选择含 manifest 的加密备份目录",bundle,1),
                  ("选择新安装的上级目录（仅当前用户可访问）",parent,1)]
            preview=(str(bundle),str(target),"任务 1","证据 2（含历史 1）","不会连接 Codex")
            launch(source,"Migrate.cmd",pick+[("确认迁移到新目录",preview,7)])
            assert not list(parent.iterdir()) and snapshot()==baseline
            launch(source,"Migrate.cmd",pick+[("确认迁移到新目录",preview,6),
                                               ("迁移成功",(str(target/"NaiConsoles.cmd"),),1)])
            new_version=verify_program(source,target)
            launch(target,"NaiConsoles.cmd",[("奈主控台 · 本机管理","",0)])
            def relocated(line):
                if line.startswith('INSERT INTO "tasks"'):
                    return line.replace(str(root),str(target)).replace(
                        json.dumps(str(root),ensure_ascii=False)[1:-1],
                        json.dumps(str(target),ensure_ascii=False)[1:-1])
                return line
            migrated=records(target/"var/workflow.sqlite3")
            expected=[relocated(line) for line in baseline[0]]
            # Snapshot isolation must remove leases even from delivered tasks.
            model=sqlite3.connect(":memory:")
            try:
                model.executescript(chr(10).join(expected))
                model.execute("update tasks set claim_token=null, lease_until=null")
                model.commit()
                assert migrated==list(model.iterdump()),"Migration changed data beyond paths and leases"
            finally:
                model.close()
            with sqlite3.connect((target/"var/workflow.sqlite3").as_uri()+"?mode=ro",uri=True) as check:
                package_path,=check.execute("select package_ref from tasks where task_id=?",("ENTRY-01",)).fetchone()
                package=Path(package_path)
                relative=package.relative_to(target/"var")
                assert package.read_bytes()==(root/"var"/relative).read_bytes()
            check.close()
            assert not (target/"var/desktop-link.json").exists()
            assert snapshot()==baseline
            offline=base/"原安装 离线"
            verify="""import json, sys, review_task as rt, backup_local as b, console_host as host
from pathlib import Path
root=Path.cwd()
assert Path(sys.executable).resolve()==root/"runtime/python.exe" and b.ROOT==host.HOME==root
assert json.loads((root/"nai-release.json").read_bytes())["version"]==sys.argv[1]
var=root/"var"
def setting(name):
    return json.loads((var/"config"/name).read_bytes())
service=setting("workflow-service.json")
assert (service["max_executor_calls"],service["poll_seconds"],service["bindings"])==(0,5,[])
assert setting("dispatch-bindings.json")==[]
assert setting("board-bindings.json")=={"schema_version":1,"bindings":[]}
assert setting("controller-hook-policy.json")=={"session_ids":[],"responsibility_bindings":{}}
servers=setting("control-console.mcp.json")["mcpServers"]
assert set(servers)=={"control_console"}
server=servers["control_console"]
assert Path(server["command"])==root/"runtime/python.exe" and Path(server["cwd"])==root
args=server["args"]
assert "--desktop-read-only" in args and str(root/"plugins/control-console/server.py") in args
assert args[args.index("--project-root")+1]==str(root)
task="ENTRY-01"
view=host.overview(project="测试")
assert view["health"]=="ok" and view["projects"]=={"测试":1}
assert [(row["task_id"],row["project"],row["status"]) for row in view["tasks"]]==[(task,"测试","result")]
review=rt.preview(var,task,project="测试")
assert review["entries"][0]["text"]=="报告 v2"
rt.decide(var,review,"accept","补交通过",True)
assert rt.control_preview(var,task)["status"]=="accepted"
info=b.verify(b.create(var),var.parent.parent/"再次恢复")
assert (info["artifacts"],info["historical_artifacts"])==(2,1)
assert rt.control_preview(var.parent.parent/"再次恢复",task)["status"]=="accepted"
"""
            root.rename(offline)
            try:
                subprocess.run([target/"runtime/python.exe","-B","-X","utf8","-c",verify,new_version],
                               cwd=target,env=env,creationflags=subprocess.CREATE_NO_WINDOW,check=True,timeout=60)
            finally:
                offline.rename(root)
            verify_program(first)
            assert snapshot()==baseline
            print("PASS:",first_version,"to",new_version,"project and task read offline, execution and connection reset",flush=True)
            print("PASS: source offline, revision 2 accepted, history restored and source unchanged",flush=True)
            print("PASS: migration preview declined then accepted, reopened and compared",flush=True)
    if previous:
        for entry,label,choice,expected in [
                ("Install.cmd","安装或更新",7,first),
                ("Install.cmd","安装或更新",6,source),
                ("Rollback.cmd","回退程序",7,source),
                ("Rollback.cmd","回退程序",6,first),
                ("Install.cmd","安装或更新",6,source),
                ("Uninstall.cmd","卸载主程序",7,source)]:
            launch(source,entry,[choose,("奈主控台",label,choice)])
            version=verify_program(expected)
            assert snapshot()==baseline
            if choice==6:
                launch(root,"NaiConsoles.cmd",[("奈主控台 · 本机管理","",0)])
                assert snapshot()==baseline
            print("PASS:",entry,"confirmed" if choice==6 else "declined",version,flush=True)
    if link:
        exe=shutil.which("codex.exe")
        if not exe:
            raise RuntimeError("Codex CLI required for --link")
        profile=base/"隔离 Codex"
        profile.mkdir()
        env["CODEX_HOME"]=str(profile)
        path=env["PATH"]
        config=profile/"config.toml"
        config.write_text('[mcp_servers.demo]\ncommand = "demo.exe"\nenabled = false\n',encoding="utf8")
        receipt=root/"var/desktop-link.json"
        market="nai-desktop-local"
        plugin="nai-sidebar-preview@"+market
        def state(connected,sidebar_only=False):
            cfg=tomllib.loads(config.read_text(encoding="utf8"))
            assert cfg["mcp_servers"]["demo"]==dict(command="demo.exe",enabled=False)
            assert ("control_console" in cfg["mcp_servers"])==(connected and not sidebar_only)
            assert (market in cfg.get("marketplaces",{}))==connected
            assert (plugin in cfg.get("plugins",{}))==connected
            assert receipt.exists()==connected
            if connected:
                details=json.loads(receipt.read_bytes())
                assert Path(details["home"])==profile
                assert details.get("sidebar_only",False) is sidebar_only
                assert cfg["plugins"][plugin]["enabled"] is True
        before=config.read_bytes()
        launch(source,"Connect.cmd",[choose,("奈主控台","连接本机任务服务",6),
               ("奈主控台 · 连接未完成","未找到 Codex CLI",1)],expected_error="未找到 Codex CLI")
        assert config.read_bytes()==before
        state(False)
        env["PATH"]=str(Path(exe).parent)+os.pathsep+path
        for entry,label,choice,connected in [
                ("Connect.cmd","连接本机任务服务",7,False),
                ("Connect.cmd","连接本机任务服务",6,True),
                ("Connect.cmd","连接本机任务服务",6,True),
                ("Disconnect.cmd","断开本次安装与",7,True),
                ("Disconnect.cmd","断开本次安装与",6,False),
                ("Disconnect.cmd","断开本次安装与",6,False)]:
            before=config.read_bytes()
            launch(source,entry,[choose,("奈主控台",label,choice)])
            state(connected)
            if choice==7:
                assert config.read_bytes()==before
            print("PASS:",entry,choice,connected,flush=True)
            if entry=="Disconnect.cmd" and choice==7:
                launch(source,"Uninstall.cmd",[choose,("奈主控台","卸载主程序",6),
                       ("奈主控台 · 维护未完成","请先运行 Disconnect.cmd",1)],
                       expected_error="请先运行 Disconnect.cmd")
                state(True)
                verify_program(source)
                assert config.read_bytes()==before
                print("PASS: linked uninstall refused without config changes")
        for entry,label,choice,connected in [
                ("ConnectSidebar.cmd","仅连接本机侧栏到",7,False),
                ("ConnectSidebar.cmd","仅连接本机侧栏到",6,True),
                ("Disconnect.cmd","断开本次安装与",6,False)]:
            before=config.read_bytes()
            launch(source,entry,[choose,("奈主控台",label,choice)])
            state(connected,sidebar_only=True)
            if choice==7:
                assert config.read_bytes()==before
            print("PASS: sidebar only",entry,choice,connected,flush=True)
        env["PATH"]=path
        assert records()==baseline[0]
        assert all(hashlib.sha256((root/p).read_bytes()).digest()==value for p,value in baseline[1].items())
        assert snapshot()==baseline, "Disconnect left generated files"
    launch(source,"Uninstall.cmd",[choose,("奈主控台","卸载主程序",6)])
    assert db.is_file() and not (root/"NaiConsoles.cmd").exists()
    assert snapshot()==baseline
    conn=sqlite3.connect(db.as_uri()+"?mode=ro",uri=True)
    try:
        assert conn.execute("pragma integrity_check").fetchall()==[("ok",)]
        assert conn.execute("select count(*) from tasks").fetchone()==(int(bool(previous)),)
    finally:
        conn.close()
    print("PASS: Uninstall.cmd retained verified database and configuration")
    if previous:
        launch(source,"Install.cmd",[choose,("奈主控台","安装或更新",6)])
        verify_program(source)
        launch(root,"NaiConsoles.cmd",[("奈主控台 · 本机管理","",0)])
        assert snapshot()==baseline
        print("PASS: reinstall reopened existing task library")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive",type=Path)
    parser.add_argument("--previous",type=Path)
    parser.add_argument("--link",action="store_true")
    args=parser.parse_args()
    name="NaiTest"+uuid.uuid4().hex
    desk=u.CreateDesktopW(name,None,None,0,0x1ff,None)
    if not desk:
        raise c.WinError(c.get_last_error())
    try:
        with tempfile.TemporaryDirectory() as tmp:
            exercise(args.archive,Path(tmp).resolve(),desk,name,args.previous,args.link)
    finally:
        u.CloseDesktop(desk)
