"""Build a self-contained offline archive, then install and check its actual extracted files."""
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile
from urllib.request import urlopen
import windows_setup as setup
from release_check import inspect_archive


def build(output):
    receipt = output.with_suffix('.checks.json')
    if output.exists() or receipt.exists():
        raise FileExistsError(output)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        root=Path(temp).resolve()
        src=root/"source"
        setup.package(setup.SOURCE,src,bundled=True)
        archive=Path(shutil.make_archive(str(root/"candidate"),"zip",src))
        extracted=root/"解压"
        report = inspect_archive(archive, src)
        with zipfile.ZipFile(archive) as z:
            z.extractall(extracted)
        guide=(extracted/"使用说明.txt").read_text(encoding="utf-8-sig")
        version=json.loads((extracted/setup.MANIFEST).read_bytes())["version"]
        manual=(extracted/"docs/desktop.md").read_text(encoding="utf8")
        commands=set(re.findall(r"[\w-]+\.cmd\b",guide,re.ASCII))
        manual_commands=set(re.findall(r"[\w-]+\.cmd\b",manual,re.ASCII))
        if (version not in guide.splitlines()[0] or "无需另装 Python" not in guide
                or commands!={p.name for p in extracted.glob("*.cmd")}
                or not manual_commands<=commands or version not in manual.splitlines()[0]
                or re.search(r"tests[/\\]|(?:^|\s)python\s+-|\.ps1\b",manual,re.I|re.ASCII)
                or (extracted/"docs/desktop-development.md").exists()):
            raise ValueError("Windows quick start does not match the extracted release")
        print("PASS: quick start version and",len(commands),"command files")
        home=root/"独立 本机"
        env={key:v for key,v in os.environ.items() if not key.upper().startswith("PYTHON")}
        env["PATH"]=os.path.join(os.environ["SystemRoot"],"System32")
        env.pop("TCL_LIBRARY",None); env.pop("TK_LIBRARY",None)
        runner=[setup.python_for(extracted),"-B","-X","utf8",str(extracted/"scripts/windows_setup.py")]
        def invoke(action):
            subprocess.run([*runner,action,"--root",str(home)],cwd=extracted,env=env,check=True,timeout=40)
        invoke("install")
        setup.verify(home)
        test = """import sys, pathlib, tkinter, sqlite3, backup_local, json, ssl, platform
root=pathlib.Path.cwd()
assert pathlib.Path(sys.executable).resolve()==root/'runtime/python.exe'
assert all(pathlib.Path(d).resolve().is_relative_to(root) for d in sys.path)
window=tkinter.Tk()
window.withdraw()
import manage_console
manage_console.build(window,root/'var')
print("Tk",window.tk.call("info","library"),window.tk.getvar("tk_library"))
for directory in (window.tk.call("info","library"),window.tk.getvar("tk_library")):
    assert pathlib.Path(str(directory)).resolve().is_relative_to(root/'runtime')
versions=dict(tcl=str(window.tk.call("info","patchlevel")),tk=str(window.tk.call("package","provide","Tk")),
              python=platform.python_version(),sqlite=sqlite3.sqlite_version,openssl=ssl.OPENSSL_VERSION)
(root.parent/"runtime-versions.json").write_text(json.dumps(versions),encoding="utf8")
window.destroy()
print(backup_local.verify(backup_local.create(root/'var')))
"""
        subprocess.run([setup.python_for(home),"-B","-X","utf8","-c",test],env=env,cwd=home,check=True,timeout=30)
        versions=json.loads((root/"runtime-versions.json").read_bytes())
        for name,notice in report["embedded_notices"].items():
            if versions[name]!=notice["version"]:
                raise ValueError("Installed runtime version differs from notice: "+name)
        if versions["openssl"].split()[:2]!=["OpenSSL",report["windows_sections"]["openssl"]["version"]]:
            raise ValueError("Installed OpenSSL version differs from notice")
        report["runtime_versions"]=versions
        with subprocess.Popen([setup.python_for(home),"-B","-X","utf8","scripts/open_console.py","--standalone","--no-browser"],
                cwd=home,env=env,stdout=subprocess.PIPE,text=True,encoding="utf-8") as child:
            try:
                url=child.stdout.readline().split()[0]
                if not url.startswith("http://127.0.0.1:"):
                    raise RuntimeError("Invalid board endpoint")
                with urlopen(url+"api/console",timeout=5) as r:
                    data=json.load(r)
                if data["health"]!="ok" or data["total"]!=0:
                    raise RuntimeError("Unexpected clean installation")
                with urlopen(url,timeout=5) as r:
                    if "奈主控台" not in r.read().decode():
                        raise RuntimeError("Invalid UI")
                print("PASS: clean local HTTP service",data["host_version"])
            finally:
                child.terminate()
                child.wait(timeout=10)
        import runpy
        runpy.run_path(str(Path(__file__).resolve().parents[1]/"tests/standalone_board.py"))["check"](home,env)
        if shutil.which("codex.exe"):
            # Move a pristine installation before linking. No user data or absolute evidence paths.
            moved=root/"迁移 后的安装目录"
            home.rename(moved)
            home=moved
            setup.verify(home)
            profile=root/"isolated-codex"
            profile.mkdir()
            cfg=profile/"config.toml"
            cfg.write_text('[mcp_servers.unrelated]\ncommand = "example"\n',encoding="utf-8")
            isolated=dict(env,CODEX_HOME=str(profile),PATH=str(Path(shutil.which("codex.exe")).parent)+os.pathsep+env["PATH"])
            def link(action,success=True):
                result=subprocess.run([runner[0],"-B","-X","utf8",str(extracted/"scripts/desktop_link.py"),
                    action,"--root",str(home)],env=isolated,cwd=extracted,timeout=60,capture_output=True)
                if (result.returncode==0)!=success:
                    raise RuntimeError(result.stderr.decode("utf-8","replace")[-800:])
            link("connect")
            import tomllib
            parsed=tomllib.loads(cfg.read_text())
            server=parsed["mcp_servers"]["control_console"]
            assert server["command"]==setup.python_for(home)
            args=server["args"]
            if Path(args[args.index("--project-root")+1])!=home or Path(args[args.index("--state")+1])!=home/"var/workflow.sqlite3":
                raise RuntimeError("Moved registration still references the old path")
            print("PASS: moved clean installation, new root and database registered")
            cache=profile/"plugins/cache/nai-desktop-local/nai-sidebar-preview"
            assert json.loads(next(cache.glob("*/mcp.json")).read_bytes())["mcpServers"]["nai_sidebar_preview"]["command"]==server["command"]
            link("connect")
            entry=next(cache.glob("*/mcp.json"))
            original=entry.read_bytes()
            entry.write_bytes(b"{}")
            link("connect",False)
            assert entry.read_bytes()==b"{}"
            entry.unlink()
            link("connect")
            assert entry.read_bytes()==original
            print("PASS: changed cache preserved, missing cache restored")
            from check_sidebar import check
            check(home,cache,server,isolated)
            recovery = """import backup_local as b
from pathlib import Path
var=Path.cwd()/"var"
bundle=b.create(var)
info=b.verify(bundle)
dest=var.parent.parent/"恢复 验证"
out=b.recover(var,bundle,dest,info["manifest_hash"])
if not (b.inspect_db(dest/b.DB)["tasks"]==b.verify(Path(out["safety_backup"]))["tasks"]==1):
    raise RuntimeError("Installed recovery check failed")
print("PASS: installed recovery and pre-restore backup")
import manage_console as m
app=m.tk.Tk()
app.withdraw()
m.simpledialog.askstring=lambda *a,**k:"本机隔离测试"
m.messagebox.askyesno=lambda *a,**k:True
errors=[]
m.messagebox.showerror=lambda *a,**k:errors.append(a)
tree,_,_=m.build(app,var)
manual=m.show_manual(app)
if (m.console_host.HOST_VERSION not in manual.title() or
        "备份后隔离恢复" not in manual.children["body"].get("1.0","end")):
    raise RuntimeError("Installed user manual missing or out of date")
manual.destroy()
print("PASS: installed offline manual matches host version")
def widgets(parent):
    for child in parent.winfo_children():
        yield child
        yield from widgets(child)
import json
role=dict(role="测试岗位",thread_id="isolated")
tree.selection_set(tree.get_children()[0])
app.update()
def choose_binding(label):
    dialog=next(w for w in app.winfo_children() if isinstance(w,m.tk.Toplevel) and w.title()=="确认岗位范围")
    try:
        body=next(w for w in widgets(dialog) if isinstance(w,m.tk.Text)).get("1.0","end")
        if not all(value in body for value in ("SIDEBAR-TEST",role["role"],role["thread_id"],"v1","第 1 版")):
            errors.append("Incomplete binding preview")
            return
        next(w for w in widgets(dialog) if isinstance(w,m.ttk.Button) and w.cget("text")==label).invoke()
    finally:
        if dialog.winfo_exists():dialog.destroy()
config=var/"config/board-bindings.json"
before=config.read_bytes() if config.exists() else None
for choice in ("取消","确认绑定"):
    answers=iter([role["role"],role["thread_id"]])
    m.simpledialog.askstring=lambda *a,**k:next(answers)
    app.after(120,choose_binding,choice)
    next(w for w in widgets(app) if isinstance(w,m.ttk.Button) and w.cget("text")=="绑定岗位").invoke()
    if choice=="取消" and (config.read_bytes() if config.exists() else None)!=before:
        raise RuntimeError("Cancelled binding modified settings")
m.simpledialog.askstring=lambda *a,**k:"本机隔离测试"
if errors or json.loads((var/"config/board-bindings.json").read_bytes())["bindings"]:
    raise RuntimeError(("Local binding failed or enabled publishing",errors))
print("PASS: first-use role registration without publishing")
source=var.parent/"报告.json"
source.write_text(json.dumps(dict(role,schema_version=1,report_id="test-1",reported_at="2026-12-16T10:00:00Z",
    tasks=[dict(id="SIDEBAR-TEST",scope_version="v1",package_generation=1,state="进行中")])))
m.filedialog.askopenfilename=lambda *a,**k:str(source)
button=next(w for w in widgets(app) if isinstance(w,m.ttk.Button) and w.cget("text")=="导入岗位报告")
button.invoke()
button.invoke()
rows=m.console_host.overview()["reports"]
if errors or len(rows)!=1 or rows[0]["role"]!="测试岗位" or rows[0]["count"]!=1 or rows[0]["entries"][0]["link"]!="linked":
    raise RuntimeError((errors,rows))
if b.verify(b.create(var),dest.parent/"含报告恢复")["reports"]!=1:
    raise RuntimeError("Report restore failed")
print("PASS: installed native report import, replay, board overview and report restore")
for label,status,enabled in [("暂停领取","submitted",False),("恢复领取","submitted",True),("撤销任务","cancelled",False)]:
    tree.selection_set(tree.get_children()[0])
    app.update()
    btn=next(w for w in widgets(app) if isinstance(w,m.ttk.Button) and w.cget("text")==label)
    btn.invoke()
    app.update()
    state=m.console_host.snapshot(task_id="SIDEBAR-TEST")["detail"]
    if errors or state["status"]!=status or state["execution_enabled"]!=enabled:
        raise RuntimeError((label,errors,state["status"]))
app.destroy()
print("PASS: installed native pause, resume and cancel buttons")
"""
            subprocess.run([setup.python_for(home),"-B","-X","utf8","-c",recovery],cwd=home,env=isolated,check=True,timeout=30)
            assert tomllib.loads(cfg.read_text())==parsed
            try:
                setup.deploy(extracted,home,"uninstall")
            except RuntimeError as exc:
                assert "Disconnect.cmd" in str(exc)
            else:
                raise RuntimeError("Missing maintenance guard")
            link("disconnect")
            link("disconnect")
            cleaned=tomllib.loads(cfg.read_text())
            assert cleaned["mcp_servers"]=={"unrelated":{"command":"example"}}
            assert not cleaned.get("plugins") and not cleaned.get("marketplaces")
            with cfg.open("a") as f:
                f.write('\n[mcp_servers.control_console]\ncommand = "existing"\n')
            original=cfg.read_bytes()
            link("connect",False)
            assert cfg.read_bytes()==original
            from check_sidebar import check_migration
            check_migration(home,extracted,isolated)
            print("PASS: isolated Codex registration, repeated actions, maintenance and conflict guards")
        invoke("uninstall")
        if not (home/"var/workflow.sqlite3").is_file() or (home/"NaiConsoles.cmd").exists():
            raise RuntimeError("Uninstall check failed")
        if shutil.which("codex.exe"):
            host_test=setup.SOURCE/"tests/app_server_smoke.py"
            subprocess.run([sys.executable,"-B","-X","utf8",str(host_test),str(archive)],check=True)
            report["codex_app_server"]={
                "status":"passed",
                "version":subprocess.check_output(["codex.exe","--version"],text=True,timeout=15).strip(),
                "checks":["local_plugin","query_inventory","sidebar_resource","disconnect"]}
        else:
            report["codex_app_server"]={"status":"skipped","reason":"codex.exe unavailable"}
            report["pending"].append("Codex app-server discovery and resource checks")
        archive.rename(output)
        setup.write(receipt, report)
    print(output,setup.sha(output))


if __name__=="__main__":
    build(Path(sys.argv[1]).absolute())


