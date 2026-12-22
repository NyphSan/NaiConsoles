"""Exercise cached sidebar entry points against an isolated Windows installation."""
from pathlib import Path
import hashlib
import json
import os
import socket
import subprocess
import time
from contextlib import contextmanager
from urllib.parse import urlsplit


def check_desktop_queries(home,server,env):
    """Run the exact installed stdio entry point with current and older registrations."""
    import ast
    import sqlite3
    source=home/"plugins/control-console/server.py"
    tree=ast.parse(source.read_text(encoding="utf-8-sig"))
    handlers=next(n.value for n in tree.body if isinstance(n,ast.AnnAssign) and n.target.id=="HANDLERS")
    denied=[k.value for k in handlers.keys if k.value!="workflow_status"]
    db=home/"var/workflow.sqlite3"
    def contents():
        conn=sqlite3.connect(db.as_uri()+"?mode=ro",uri=True)
        try:
            return hashlib.sha256("\n".join(conn.iterdump()).encode()).digest()
        finally:
            conn.close()
    before=contents()
    calls=[("initialize",{}),("tools/list",{}),
           ("tools/call",dict(name="workflow_list",arguments=dict(project="本机验证",limit=1))),
           ("tools/call",dict(name="workflow_status",arguments=dict(task_id="SIDEBAR-TEST"))),
           ("tools/call",dict(name="workflow_status",arguments=dict(task_id="SIDEBAR-TEST",actor="other")))]
    calls.extend(("tools/call",dict(name=name,arguments=dict(task_id="SIDEBAR-TEST",actor="test"))) for name in denied)
    wire=b"".join((json.dumps(dict(jsonrpc="2.0",id=i,method=m,params=p))+"\n").encode()
                  for i,(m,p) in enumerate(calls))
    if "--desktop-read-only" not in server["args"]:
        raise RuntimeError("Desktop configuration missing explicit read-only flag")
    for args in (server["args"],[s for s in server["args"] if s!="--desktop-read-only"]):
        result=subprocess.run([server["command"],*args],env=env,cwd=home,input=wire,
                              capture_output=True,timeout=20,check=True)
        replies=[json.loads(line)["result"] for line in result.stdout.splitlines()]
        if len(replies)!=len(calls) or replies[0]["serverInfo"]["name"]!="nai-desktop-queries":
            raise RuntimeError("Unexpected installed MCP server")
        if {t["name"] for t in replies[1]["tools"]}!={"workflow_status","workflow_list"}:
            raise RuntimeError("Unexpected exposed tools")
        if (replies[2]["structuredContent"]["matched"]!=1 or
            replies[3]["structuredContent"]["task_id"]!="SIDEBAR-TEST" or
            replies[3]["structuredContent"]["acceptor"]!="指定验收人（Windows）" or
            any(k in result.stdout for k in (b"S-1-",b"claim_token",b"package_ref",b"artifact_root",b"package_spec"))):
            raise RuntimeError("Unexpected desktop query projection")
        if not replies[4].get("isError") or not all(r.get("isError") and "desktop_read_only" in r["content"][0]["text"] for r in replies[5:]):
            raise RuntimeError("Unexpected access to legacy handler")
        if contents()!=before:
            raise RuntimeError("Desktop query changed workflow state")
    print("PASS: installed MCP, two queries, denied",len(denied),"legacy tools, SQLite logical contents unchanged")


def check(home, cache, server, env):
    manifest = next(cache.glob("*/mcp.json"))
    plugin = json.loads(manifest.read_bytes())["mcpServers"]["nai_sidebar_preview"]
    command = [plugin["command"], *(arg.replace("${PLUGIN_ROOT}", str(manifest.parent))
                                    for arg in plugin["args"])]
    port = urlsplit(server["env"]["NAICONSOLES_BOARD_URL"]).port
    expected = hashlib.sha256(os.path.normcase(str(home)).encode()).hexdigest()
    seed = """import new_task as nt
from pathlib import Path
nt.submit(Path.cwd()/'var',dict(task_id='SIDEBAR-TEST',project='本机验证',worker='test',
          goal='隔离验证',criteria='只读',deps='',next='检查',constraints='',inputs=''),nt.owner())"""
    subprocess.run([server["command"],"-X","utf8","-B","-c",seed],cwd=home,env=env,
                   timeout=20,check=True)
    check_desktop_queries(home,server,env)
    requests = [("initialize", {"protocolVersion":"2025-06-18"}),
                ("resources/read", {"uri":"ui://nai-sidebar-preview/home"}),
                ("tools/call", {"name":"open_nai_console_preview","arguments":{"task_id":"SIDEBAR-TEST"}})]
    wire = b"".join((json.dumps(dict(jsonrpc="2.0",id=i,method=method,params=params))+"\n").encode()
                    for i,(method,params) in enumerate(requests))

    @contextmanager
    def session():
        with subprocess.Popen(command,cwd=manifest.parent,env=env,stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE) as proc:
            try:
                yield proc
            finally:
                if proc.poll() is None:
                    try:
                        proc.communicate(timeout=12)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        raise

    def query(proc, *, listener_live=False):
        output,_ = proc.communicate(wire,timeout=25)
        init,ui,result = [json.loads(line)["result"] for line in output.splitlines()]
        data = result["structuredContent"]
        if (proc.returncode or init["protocolVersion"]!="2025-06-18" or
                "奈主控台" not in ui["contents"][0]["text"] or data.get("health")!="ok" or
                data["installation"]!=expected or data["total"]!=1 or
                "SIDEBAR-TEST" not in json.dumps(data["detail"])):
            raise RuntimeError("Installed sidebar returned unexpected data: "+str(data.get("error")))
        if "S-1-" in json.dumps(data["detail"]):
            raise RuntimeError("Sidebar identity projection mismatch")
        if listener_live:
            from urllib.request import urlopen
            with urlopen(f"http://127.0.0.1:{port}/api/tasks?task_id=SIDEBAR-TEST",timeout=5) as response:
                task=json.load(response)["detail"]
            if task!=data["detail"] or "S-1-" in json.dumps(task) or task["acceptor"]!="指定验收人（Windows）":
                raise RuntimeError("Desktop identity projection mismatch")
        return data["instance"]

    def released():
        with socket.socket() as sock:
            sock.settimeout(.3)
            if sock.connect_ex(("127.0.0.1",port))==0:
                raise RuntimeError("Sidebar listener survived last session")

    with session() as primary:
        primary.stdin.write(wire)
        primary.stdin.flush()
        # Wait for the primary to own the port before opening a second client.
        for _ in range(50):
            with socket.socket() as sock:
                sock.settimeout(.1)
                if sock.connect_ex(("127.0.0.1",port))==0:
                    break
            time.sleep(.1)
        else:
            raise RuntimeError("Sidebar did not start the listener")
        with session() as secondary:
            first=query(secondary,listener_live=True)
        output,_=primary.communicate(timeout=15)
        if json.loads(output.splitlines()[-1])["result"]["structuredContent"]["instance"]!=first:
            raise RuntimeError("Two sidebar sessions did not share one instance")
    released()
    with session() as restarted:
        if query(restarted)==first:
            raise RuntimeError("Sidebar did not restart")
    released()
    print("PASS: cached sidebar initialization, UI resource, task detail, shared instance, shutdown and restart")

def check_migration(home,extracted,env):
    seed="""from pathlib import Path
import new_task as nt, backup_local as backup
var=Path.cwd()/"var"
nt.submit(var,dict(task_id="MIGRATE",project="迁移验证",worker="test",goal="验证",criteria="OK",
                   deps="",next="检查",constraints="",inputs=""),nt.owner())
flow=nt.Workflow(var/"workflow.sqlite3")
claim=flow.claim("test",task_id="MIGRATE")
token=claim["claim_token"]
flow.start("MIGRATE","test",token)
flow.write_artifact("MIGRATE","test",token,"v1",1,"deliverables/report.txt","OK")
flow.result("MIGRATE","test",token,{"scope_version":"v1","summary":"ok","artifacts":[{"path":"deliverables/report.txt"}]})
import json
from board_sync import _read_bindings
config=var/"config"
binding=dict(role="测试岗位",thread_id="isolated",tasks=[dict(task_id="MIGRATE",worker="test",acceptor=nt.owner())])
(config/"board-bindings.json").write_text(json.dumps(dict(schema_version=1,bindings=[binding])),encoding="utf8")
assert _read_bindings(config/"board-bindings.json")
(config/"controller-hook-policy.json").write_text(json.dumps(dict(session_ids=["old-session"],responsibility_bindings={})))
print(backup.create(var))
"""
    def run(root,code,*args):
        return subprocess.run([str(root/"runtime/python.exe"),"-B","-X","utf8","-c",code,*map(str,args)],
                              cwd=root,env=env,check=True,timeout=60,stdout=subprocess.PIPE).stdout.decode("utf-8").strip()
    bundle=Path(run(home,seed))
    def config_snapshot():
        return {p.name:p.read_bytes() for p in (home/"var/config").glob("*.json")}
    original=config_snapshot()
    target=home.parent/"独立 恢复"
    migrate="""from pathlib import Path
import sys, windows_setup as setup, backup_local as backup
bundle,target=map(Path,sys.argv[1:])
fingerprint=backup.verify(bundle)["manifest_hash"]
for path,tag in [(target.parent,"existing"),(target,"changed")]:
    try:setup.migrate(setup.SOURCE,bundle,path,"invalid" if tag=="changed" else fingerprint)
    except ValueError:pass
    else:raise RuntimeError("Migration guard failed")
if target.exists():raise RuntimeError("Unexpected partial target")
setup.migrate(setup.SOURCE,bundle,target,fingerprint)
"""
    run(extracted,migrate,bundle,target)
    hidden=home.parent/"原安装暂时离线"
    home.rename(hidden)
    try:
        verify="""from pathlib import Path
import json,console_host as host,review_task as rt,backup_local as backup
root=Path.cwd()
var=root/"var"
mcp=json.loads((var/"config/control-console.mcp.json").read_bytes())["mcpServers"]["control_console"]
assert Path(mcp["cwd"])==root and Path(mcp["command"])==root/"runtime/python.exe"
assert not (var/"desktop-link.json").exists()
assert json.loads((var/"config/dispatch-bindings.json").read_bytes())==[]
assert json.loads((var/"config/board-bindings.json").read_bytes())=={"schema_version":1,"bindings":[]}
assert json.loads((var/"config/controller-hook-policy.json").read_bytes())=={"session_ids":[],"responsibility_bindings":{}}
service=json.loads((var/"config/workflow-service.json").read_bytes())
assert service["bindings"]==[] and service["max_executor_calls"]==0
data=host.overview(task_id="MIGRATE")
assert data["total"]==2 and data["detail"]["project"]=="迁移验证" and len(data["reports"])==1
review=rt.preview(var,"MIGRATE")
assert review["entries"][0]["text"]=="OK"
rt.decide(var,review,"accept","验收通过",True)
assert host.snapshot(task_id="MIGRATE")["detail"]["status"]=="accepted"
assert backup.verify(backup.create(var))["reports"]==1
"""
        run(target,verify)
    finally:
        hidden.rename(home)
    run(home,'import console_host as h; assert h.snapshot(task_id="MIGRATE")["detail"]["status"]=="result"')
    assert original==config_snapshot()
    print("PASS: publishing grants and hook settings reset, source config unchanged")
    print("PASS: populated migration, source offline, task review, report, new backup and original unchanged")
