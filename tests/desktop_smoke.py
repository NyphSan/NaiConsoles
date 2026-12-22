"""Exercise the installed protocol against disposable local state."""
import uuid, json, os, shutil, socket, sqlite3, subprocess, sys, tempfile, time
from pathlib import Path
from urllib.request import urlopen, Request
from urllib.error import HTTPError

base = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    for folder in ("web-board", "plugins/nai-sidebar-preview"):
        shutil.copytree(base/folder, root/folder, ignore=shutil.ignore_patterns("__pycache__"))
    (root/"var/board").mkdir(parents=True)
    (root/"var/board/roles.json").write_text("[]")
    db = sqlite3.connect(root/"var/workflow.sqlite3")
    db.execute("create table tasks(task_id,status,worker,updated_at)")
    db.execute("insert into tasks values ('TEST-1','running','test',1)")
    db.commit()
    db.close()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        port=sock.getsockname()[1]
    url=f"http://127.0.0.1:{port}"
    (root/"config.toml").write_text(f"""[mcp_servers.control_console]
args=["--project-root", "{root.as_posix()}","--state","{root.as_posix()}/var/workflow.sqlite3"]
[mcp_servers.control_console.env]
NAICONSOLES_BOARD_URL="{url}/api/progress"
""", encoding="utf-8")
    # Instrument only the disposable host to simulate an unexpected child exit.
    host=root/"web-board/console_host.py"
    host.write_text(host.read_text(encoding="utf-8").replace("                server.handle_request()", """                if (HOME/"exit-once").exists():
                    (HOME/"exit-once").unlink()
                    os._exit(9)
                server.handle_request()"""),encoding="utf-8")
    procs=[]
    def launch():
        p=subprocess.Popen([sys.executable,"-B",str(root/"plugins/nai-sidebar-preview/server.py")],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,env=dict(os.environ,CODEX_HOME=tmp))
        procs.append(p)
        return p
    def check(p):
        p.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"open_nai_console_preview","arguments":{}}}\n')
        p.stdin.flush()
        data=json.loads(p.stdout.readline())["result"]["structuredContent"]
        assert data["tasks"][0]["task_id"]=="TEST-1",data
        assert json.load(urlopen(url+"/api/board",timeout=3))["cards"]==[]
        assert b"board-data.js" not in urlopen(url+"/index.html",timeout=3).read()
    try:
        a=launch()
        check(a)
        sys.path.insert(0,str(base/"plugins/control-console"))
        from board_sync import BoardSync
        from unittest.mock import patch
        with patch.dict(os.environ,NAICONSOLES_BOARD_URL=url+"/api/progress"):
            assert not BoardSync._can_publish()
        for endpoint,method,status in [("/api/progress","POST",403),("/api/import-inbox","POST",403),
                                      ("/console_host.py","GET",404),("/console_host.py","HEAD",405)]:
            req=Request(url+endpoint,method=method,data=b"" if method=="POST" else None)
            try:
                urlopen(req,timeout=3).close()
                raise AssertionError("Unexpected success for "+endpoint)
            except HTTPError as exc:
                assert exc.code==status,(exc.code,endpoint)
        page=urlopen(url+"/index.html",timeout=3).read()
        assert b'id="open-import" disabled' in page and b'id="sync-inbox" disabled' in page
        for asset in ("app.js","board-state.js","styles.css","vendor/jkanban.min.js","vendor/jkanban.min.css"):
            assert urlopen(url+"/"+asset,timeout=3).status==200
        print("PASS: read-only desktop HTTP, no publisher capability, board assets")
        def overview():
            return json.load(urlopen(url+"/api/console",timeout=3))
        def wait_replacement(previous):
            deadline=time.monotonic()+6
            while time.monotonic()<deadline:
                try:
                    live=overview()
                    if live["instance"]!=previous:
                        assert live["health"]=="ok" and live["tasks"][0]["task_id"]=="TEST-1"
                        return live["instance"]
                except OSError:
                    pass
                time.sleep(.1)
            raise AssertionError("no fresh instance")
        original=overview()["instance"]
        marker=root/"var/desktop-release.json"
        marker.write_text("invalid")
        time.sleep(.5)
        assert overview()["instance"]==original
        marker.write_text(json.dumps({"release":str(uuid.uuid4())}))
        upgraded=wait_replacement(original)
        (root/"exit-once").touch()
        recovered=wait_replacement(upgraded)
        check(a)
        print("PASS: ignored malformed release, replaced server on upgrade and recovered after child crash")
        roles=root/"var/board/roles.json"
        roles.write_text("{")
        d=overview()
        assert d["total"]==1 and "board" in d["issues"] and d["role_count"] is None
        roles.write_text("[]")
        database=root/"var/workflow.sqlite3"
        database.rename(root/"saved.db")
        d=overview()
        assert d["total"] is None and "workflow" in d["issues"] and d["role_count"]==0
        assert not database.exists()
        (root/"saved.db").rename(database)
        db=sqlite3.connect(database)
        db.executemany("insert into tasks values (?, 'submitted', null, 0)",[(str(i),) for i in range(110)])
        db.commit()
        db.close()
        d=overview()
        assert d["health"]=="ok" and len(d["tasks"])==100 and d["total"]==111
        assert d["status_counts"]=={"running":1,"submitted":110}
        def page(query):
            return json.load(urlopen(url+"/api/tasks?"+query, timeout=3))
        first, last = page("limit=100"),page("offset=100")
        assert first["has_more"] and not last["has_more"]
        assert len({r["task_id"] for r in first["tasks"]+last["tasks"]})==111
        assert page("q="+last["tasks"][-1]["task_id"])["matched"]>=1
        assert page("worker=test&status=running")["matched"]==1
        assert page("q=%25")["matched"]==0
        for invalid in ("limit=101","offset=-1","q=a&q=b","path=other"):
            try:
                page(invalid)
                raise AssertionError(invalid)
            except HTTPError as exc:
                assert exc.code==400
        db=sqlite3.connect(database)
        for column in ("acceptor","scope_version","package_generation","dependencies","accepted_by","accepted_at","created_at","claim_token","artifact_root","payload"):
            db.execute("ALTER TABLE tasks ADD COLUMN "+column)
        db.execute("UPDATE tasks SET claim_token='PRIVATE',artifact_root='PRIVATE',payload='PRIVATE',dependencies='[]'")
        db.execute("CREATE TABLE workflow_events(event_seq INTEGER PRIMARY KEY,task_id,kind,actor,created_at,package_generation,payload)")
        db.executemany("INSERT INTO workflow_events(task_id,kind,actor,created_at,package_generation,payload) VALUES(?, 'running','worker',1,1,'PRIVATE')",
                       [('TEST-1',)]*30+[('other',)])
        db.execute("UPDATE tasks SET acceptor='win:S-1-5-21-123',accepted_by='win:S-1-5-21-456'")
        db.execute("UPDATE tasks SET worker='win:S-1-5-21-789' WHERE task_id='TEST-1'")
        db.execute("UPDATE workflow_events SET actor='win:S-1-5-21-123' WHERE task_id='TEST-1'")
        db.commit()
        db.close()
        data=page("task_id=TEST-1")
        assert "S-1-" not in json.dumps(data)
        assert page("q=S-1-5-21-789")["matched"]==0
        assert page("worker=win%3AS-1-5-21-789")["matched"]==0
        detail=data["detail"]
        from urllib.parse import quote
        assert page("worker="+quote(detail["worker"]))["matched"]==1
        older=page("task_id=TEST-1&before="+str(detail["before"]))["detail"]
        assert [x["event_seq"] for x in detail["history"]+older["history"]]==list(range(30,0,-1))
        assert "S-1-" not in json.dumps([detail,older])
        assert detail["acceptor"]==older["history"][0]["actor"]=="指定验收人（Windows）"
        assert detail["accepted_by"]=="Windows 用户（身份隐藏）"
        assert not older["before"] and "PRIVATE" not in json.dumps([detail,older])
        assert page("task_id=missing")["detail"] is None
        a.stdin.write(b'{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"open_nai_console_preview","arguments":{"task_id":"TEST-1"}}}\n')
        a.stdin.flush()
        assert json.loads(a.stdout.readline())["result"]["structuredContent"]["detail"]==detail
        b=launch()
        check(b)
        a.stdin.close()
        a.wait(4)
        wait_replacement(recovered)
        check(b)
        print("PASS: live task, no demos, concurrent launch, owner exit and takeover")
    finally:
        for p in procs:
            p.stdin.close()
            p.wait(4)
            p.stdout.close()
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1",port))!=0,"orphaned board"
    print("PASS: last session released listener")
