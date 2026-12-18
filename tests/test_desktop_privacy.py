"""Run the production loopback handler with synthetic private query values."""
from contextlib import redirect_stderr
import http.client
import io
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"web-board"))
import console_host as host


class DesktopPrivacy(unittest.TestCase):
    def test_report_revision_shares_task_snapshot(self):
        import tempfile
        import sqlite3
        from contextlib import closing
        role=dict(role="review",thread_id="SECRET-thread")
        item=dict(id="A",scope_version="v1",package_generation=1,progress="SECRET-note")
        progress=dict(progress_cards=[dict(role,tasks=[item])])
        with tempfile.TemporaryDirectory() as tmp, patch.object(host,"HOME",Path(tmp).resolve()), \
                patch.object(host,"load_roles",return_value=[role]), \
                patch.object(host,"board_progress",return_value=progress):
            var=host.HOME/"var"
            var.mkdir()
            with closing(sqlite3.connect(var/"workflow.sqlite3")) as db:
                db.executescript("""
                    PRAGMA journal_mode=WAL;
                    CREATE TABLE tasks(task_id,worker,status,scope_version,package_generation,
                        updated_at,acceptor,dependencies,accepted_by,accepted_at,created_at);
                    INSERT INTO tasks VALUES('A','user','result','v1',1,1,'review','[]',NULL,NULL,1);
                    CREATE TABLE workflow_events(event_seq,task_id,kind,actor,created_at,package_generation);
                """)
                original=host.report_summary
                def revised(*args,**kwargs):
                    db.execute("UPDATE tasks SET scope_version='v2',package_generation=2")
                    db.commit()
                    return original(*args,**kwargs)
                with patch.object(host,"report_summary",side_effect=revised):
                    first=host.overview(task_id="A")
                second=host.overview(task_id="A")
            with patch.object(host,"board_progress",side_effect=ValueError("SECRET-format")):
                partial=host.overview(task_id="A")
            self.assertEqual(set(partial["issues"]),{"board"})
            self.assertEqual(partial["detail"]["scope_version"],"v2")
            self.assertNotIn("SECRET",str(partial))
            with patch.object(host,"database_uri",side_effect=OSError("SECRET-path")):
                unavailable=host.overview(task_id="A")
            self.assertEqual(set(unavailable["issues"]),{"workflow"})
            self.assertEqual(unavailable["reports"][0]["entries"][0]["link"],"unknown")
            self.assertNotIn("SECRET",str(unavailable))
            for data,scope,link in ((first,"v1","linked"),(second,"v2","stale")):
                self.assertEqual(data["health"],"ok")
                self.assertEqual(data["detail"]["scope_version"],scope)
                self.assertEqual(data["reports"][0]["entries"][0]["link"],link)
                self.assertNotIn("SECRET",str(data))

    def test_board_refusal(self):
        for flag in ("authorized","can_continue"):
            auth={flag:False,"decision":"pause","action":"SECRET","state":123,"token":"SECRET"}
            task=dict(id="A",state="进行中",execution_authorization=auth)
            data=dict(inventory={},role_coverage=[],progress_cards=[dict(tasks=[task])],historical_records=[task])
            with patch.object(host,"board_progress",return_value=data):
                page=host.desktop_board()
            for item in [page["progress_cards"][0]["tasks"][0],page["historical_records"][0]]:
                self.assertEqual(item["execution_authorization"],{flag:False,"decision":"pause"})
            self.assertNotIn("SECRET",str(page))

    def test_board_summary(self):
        proof = [{"label":"验收记录","path":"SECRET-path","extra":"SECRET-extra"}, "SECRET-url", {}, ""]
        accepted = dict(state="已验收", scope="模型", acceptor="审核", evidence=proof, note="SECRET-note")
        link = dict(summary="跟进", task_ids=["B"], token="SECRET-token")
        task = dict(id="A", title="建模", progress="已检查", thread_id="SECRET-thread",
                    acceptance=accepted, evidence=proof, private="SECRET-field",
                    execution_authorization=dict(decision="pause", token="SECRET-auth"),
                    dependencies=["B"], owner={"name":"SECRET-owner"})
        card = dict(role="设计", thread_id="SECRET-thread", tasks=[dict(task,
                    acceptance_review=dict(accepted, handoff=link, report_id="R"))])
        data = dict(inventory={"bound_task_count":1,"extra":"SECRET-inventory"},
                    role_coverage=[card], progress_cards=[card], historical_records=[task])
        with patch.object(host, "board_progress", return_value=data):
            result = host.desktop_board()
        self.assertNotIn("SECRET", str(result))
        self.assertEqual(task["evidence"][0]["path"], "SECRET-path")
        current = result["progress_cards"][0]["tasks"][0]
        self.assertEqual(current["execution_authorization"], {"decision":"pause"})
        self.assertEqual(current["dependencies"], ["B"])
        self.assertEqual(current["acceptance_review"]["handoff"]["task_ids"], ["B"])
        for item in (current, result["historical_records"][0]):
            self.assertEqual(item["progress"], "已检查")
            self.assertEqual(item["acceptance"]["evidence"],
                             [{"label":"验收记录","restricted":True},{"restricted":True},{},""])

    def test_public_worker_identity(self):
        sid="win:S-1-5-21-789"
        data=dict(tasks=[dict(worker=sid)],focus=[dict(worker=sid)],detail=dict(worker=sid,history=[]))
        with patch.object(host,"snapshot",return_value=data):
            result=host.public_snapshot()
        for item in (result["tasks"][0],result["focus"][0],result["detail"]):
            self.assertEqual(item["worker"],host.public_actor(sid))
            self.assertNotIn(sid,item["worker"])

    def test_access_and_parser_errors(self):
        log=io.StringIO()
        with redirect_stderr(log), patch.object(host,"snapshot",return_value={"tasks":[],"focus":[]}), host.LocalServer(("127.0.0.1",0),host.Console) as server:
            worker=threading.Thread(target=server.serve_forever,args=(0.02,))
            worker.start()
            try:
                for method,path,code in (
                    ("GET","/",200),
                    ("GET","/index.html",200),
                    ("GET","/app.js",200),
                    ("GET","/api/tasks?q=SECRET-word&task_id=SECRET-id&project=SECRET-project",200),
                    ("GET","/api/tasks?bad=SECRET-invalid",400),
                    ("GET","/SECRET-missing",404),
                    ("POST","/api/tasks?worker=SECRET-worker",403),
                    ("HEAD","/api/tasks?q=SECRET-head",405),
                    ("SECRETVERB","/SECRET-unknown",501),
                ):
                    conn=http.client.HTTPConnection(*server.server_address,timeout=3)
                    try:
                        conn.request(method,path,headers={"User-Agent":"SECRET-header"})
                        response=conn.getresponse()
                        self.assertEqual(response.status,code)
                        self.assertEqual(response.getheader("Referrer-Policy"),"no-referrer")
                        policy=response.getheader("Content-Security-Policy").split("; ")
                        for directive in ("default-src 'none'", "connect-src 'self'",
                                          "base-uri 'none'", "form-action 'none'", "frame-ancestors 'none'"):
                            self.assertIn(directive,policy)
                        self.assertEqual(response.getheader("X-Frame-Options"),"DENY")
                        self.assertEqual(response.getheader("Cross-Origin-Resource-Policy"),"same-origin")
                        self.assertEqual(response.getheader("Cache-Control"),"no-store")
                        self.assertNotIn(b"SECRET",response.read())
                    finally:
                        conn.close()
            finally:
                server.shutdown()
                worker.join()
        self.assertNotIn("SECRET",log.getvalue())
        self.assertIn("GET 200",log.getvalue())
        self.assertIn("OTHER 501",log.getvalue())

    def test_exception_without_path(self):
        log=io.StringIO()
        with redirect_stderr(log), host.LocalServer(("127.0.0.1",0),host.Console) as server:
            try:
                raise RuntimeError("SECRET-path")
            except RuntimeError:
                server.handle_error(None,None)
        self.assertIn("RuntimeError",log.getvalue())
        self.assertNotIn("SECRET",log.getvalue())

class SidebarPrivacy(unittest.TestCase):
    def setUp(self):
        import importlib.util
        folder=Path(__file__).resolve().parents[1]/"plugins/nai-sidebar-preview"
        def module(name):
            spec=importlib.util.spec_from_file_location(name,folder/(name+".py"))
            obj=importlib.util.module_from_spec(spec)
            spec.loader.exec_module(obj)
            return obj
        self.desktop=module("desktop")
        with patch.dict(sys.modules,{"desktop":self.desktop}):
            self.sidebar=module("server")

    def test_missing_ui(self):
        message=dict(jsonrpc="2.0",id=1,method="resources/read",params={"uri":self.sidebar.UI_URI})
        for exc in (FileNotFoundError("SECRET-path"),UnicodeError("SECRET-content")):
            with patch.object(Path,"read_text",side_effect=exc):
                result=self.sidebar.handle(message)
                self.assertEqual(result["error"]["code"],-32603)
                self.assertNotIn("SECRET",str(result))

    def test_reload_manifest(self):
        log=io.StringIO()
        with redirect_stderr(log),patch.object(self.desktop,"settings",return_value=(Path("SECRET-root"),1234)),patch.object(self.desktop.subprocess,"Popen") as child,patch.object(self.desktop,"check_version",side_effect=OSError("SECRET-path")):
            process=child.return_value.__enter__.return_value
            process.returncode=process.poll.return_value=75
            self.desktop.run()
        self.assertIn("版本清单",log.getvalue())
        self.assertNotIn("SECRET",log.getvalue())
