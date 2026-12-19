from contextlib import closing
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"scripts"))
import manage_console as manager
import review_task as rt


class ControlTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name).resolve()
        self.var=self.home/"var"
        (self.var/"config").mkdir(parents=True)
        self.path=self.var/"workflow.sqlite3"
        self.flow=rt.nt.Workflow(self.path)
        self.actor="win:S-1-5-21-123"
        owner=patch.object(rt.nt,"owner",return_value=self.actor)
        self.actual_owner=rt.nt.owner
        owner.start()
        self.addCleanup(owner.stop)
        self.submit("A")

    def submit(self,key,deps=""):
        rt.nt.submit(self.var,dict(task_id=key,project="测试",worker="test",goal="验证",
            criteria="通过",deps=deps,next="开始",constraints="",inputs=""),self.actor)

    def state(self):
        return rt.control_preview(self.var,"A")

    def test_project_changed_during_control_confirmation(self):
        for action in ("pause","resume","cancel"):
            before=rt.control_preview(self.var,"A",project="测试")
            rt.nt.assign(self.var,"A","v1",1,"临时项目",previous="测试")
            with self.assertRaisesRegex(ValueError,"项目已变化"):
                rt.control(self.var,before,action,"旧确认")
            with self.assertRaisesRegex(ValueError,"项目已变化"):
                rt.control_preview(self.var,"A",project="测试")
            rt.nt.assign(self.var,"A","v1",1,"测试",previous="临时项目")
            current=rt.control_preview(self.var,"A",project="测试")
            self.assertEqual(before,current)
            rt.control(self.var,current,action,"新确认")
        self.assertEqual(self.state()["status"],"cancelled")

    def test_invalid_authorization_is_local_and_cannot_resume(self):
        self.submit("B")
        rt.control(self.var,self.state(),"pause","hold")
        with patch.object(manager.console_host,"HOME",self.home), closing(sqlite3.connect(self.path)) as db:
            for payload in ("PRIVATE", "null", "[]", '{"decision":"PRIVATE"}', '{"decision":["resume"]}'):
                with self.subTest(payload=payload):
                    db.execute("insert into workflow_events(event_id,task_id,kind,actor,package_generation,created_at,payload) values(hex(randomblob(16)),'A','execution_authorization','test',1,1,?)",(payload,))
                    db.commit()
                    data=manager.console_host.public_snapshot(task_id="A")
                    self.assertNotIn("PRIVATE",json.dumps(data))
                    for key in ("focus","tasks"):
                        rows={t["task_id"]:t for t in data[key]}
                        self.assertIs(rows["B"]["execution_enabled"],True)
                        self.assertIs(rows["A"]["execution_enabled"],False)
                        self.assertTrue(rows["A"]["authorization_issue"])
                    self.assertTrue(data["detail"]["authorization_issue"])
                    self.assertTrue(manager.task_record(self.var,"A")["authorization_issue"])
                    with self.assertRaisesRegex(ValueError,"授权记录"):
                        self.state()
                    with self.assertRaises(rt.ContractError):
                        self.flow.claim("test",task_id="A")
            rt.control(self.var,rt.control_preview(self.var,"B"),"pause","unaffected")

    def test_authority_and_double_click(self):
        old=self.state()
        with patch.object(rt.nt,"owner",return_value="win:S-1-5-21-999"):
            with self.assertRaises(ValueError):rt.control(self.var,old,"pause","wrong")
        rt.control(self.var,old,"pause","waiting")
        with patch.object(manager.console_host,"HOME",self.home):
            snapshot=manager.console_host.snapshot(task_id="A")
            self.assertFalse(snapshot["detail"]["execution_enabled"])
            self.assertFalse(snapshot["tasks"][0]["execution_enabled"])
            self.assertNotIn("waiting",json.dumps(snapshot))
        self.assertFalse(self.flow.claim("test")["claimed"])
        with self.assertRaises(ValueError):rt.control(self.var,old,"pause","again")
        rt.control(self.var,self.state(),"resume","ready")
        with self.assertRaises(ValueError):rt.control(self.var,old,"cancel","stale")
        db=sqlite3.connect(self.path)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("select count(*) from workflow_handoffs where state='pending' and kind='ready'").fetchone()[0],0)
        self.assertEqual(self.state()["status"],"submitted")
        self.assertTrue(self.flow.claim("test")["claimed"])
        with self.assertRaises(ValueError):rt.control(self.var,self.state(),"cancel","busy")

    def test_filtered_list_revision(self):
        with patch.object(manager.console_host,"HOME",self.home):
            read=manager.console_host.snapshot
            first=read(limit=1)
            filtered=read(q="A")
            self.submit("B","A")
            page=read(limit=1,offset=1)
            self.assertNotEqual(first["list_revision"],page["list_revision"])
            self.assertEqual(read(limit=1)["list_revision"],page["list_revision"])
            self.assertEqual(read(q="A")["list_revision"],filtered["list_revision"])
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE tasks SET updated_at='2030-01-01'")
            tied=read(limit=1)
            self.assertEqual(tied["tasks"][0]["task_id"],"A")
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE tasks SET updated_at='2031-01-01'WHERE task_id='B'")
            moved=read(limit=1)
            self.assertEqual(moved["tasks"][0]["task_id"],"B")
            self.assertNotEqual(tied["list_revision"],moved["list_revision"])

    def test_dependency_projection(self):
        self.submit("B","A")
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE tasks SET status='accepted' WHERE task_id='A'")
            deps=["missing-"+str(i) for i in range(400)]+["A"]
            db.execute("UPDATE tasks SET dependencies=? WHERE task_id='B'",(json.dumps(deps),))
        with patch.object(manager.console_host,"HOME",self.home):
            page=manager.console_host.snapshot(task_id="B",q="B",limit=1)
        self.assertEqual([t["task_id"] for t in page["tasks"]],["B"])
        detail=page["detail"]
        self.assertEqual(detail["dependencies"],deps)
        self.assertEqual(detail["dependency_states"][:-1],[None]*400)
        self.assertEqual(detail["dependency_states"][-1],dict(task_id="A",status="accepted",
                         scope_version="v1",package_generation=1))

    def test_detail_rechecks_project_on_history_page(self):
        config=self.var/"config/task-projects.json"
        with patch.object(manager.console_host,"HOME",self.home):
            snapshot=manager.console_host.snapshot
            detail=snapshot(task_id="A",project="测试")["detail"]
            self.assertEqual(detail["project"],"测试")
            self.assertIsNone(snapshot(task_id="A",project="未关联")["detail"])
            data=json.loads(config.read_bytes())
            data["bindings"][0]["project"]="其他"
            config.write_text(json.dumps(data),encoding="utf8")
            with self.assertRaisesRegex(ValueError,"找不到"):
                manager.task_record(self.var,"A",project="测试")
            for before in (0,detail["history_head"]):
                self.assertIsNone(snapshot(task_id="A",project="测试",before=before)["detail"])
            self.assertEqual(snapshot(task_id="A")["detail"]["project"],"其他")
            data["bindings"]=[]
            config.write_text(json.dumps(data),encoding="utf8")
            self.assertEqual(snapshot(task_id="A",project="未关联")["detail"]["task_id"],"A")
            config.write_text("{")
            self.assertIsNone(snapshot(task_id="A",project="未关联")["detail"])

    def test_history_decisions(self):
        for action in ("pause","resume","cancel"):
            rt.control(self.var,self.state(),action,"PRIVATE-NOTE")
        with patch.object(manager.console_host,"HOME",self.home):
            detail=manager.console_host.snapshot(task_id="A")["detail"]
        self.assertEqual(detail["history_head"],detail["history"][0]["event_seq"])
        self.assertEqual([e["decision"] for e in detail["history"][:3]],["cancel","resume","pause"])
        self.assertNotIn("PRIVATE-NOTE",json.dumps(detail))

    def test_cancel(self):
        self.submit("B","A")
        with self.assertRaisesRegex(ValueError,"依赖"):rt.control(self.var,self.state(),"cancel","blocked")
        rt.control(self.var,rt.control_preview(self.var,"B"),"cancel","removed")
        rt.control(self.var,self.state(),"cancel","removed")
        self.assertEqual(self.state()["status"],"cancelled")
        with self.assertRaises(ValueError):rt.control(self.var,self.state(),"resume","invalid")
        self.assertFalse(self.flow.claim("test")["claimed"])

    def test_scope(self):
        old=self.state()
        db=sqlite3.connect(self.path)
        self.addCleanup(db.close)
        with db:db.execute("update tasks set scope_version='v2'")
        with self.assertRaises(ValueError):rt.control(self.var,old,"pause","old")

    def test_mcp_cannot_assert_owner(self):
        spec=importlib.util.spec_from_file_location("nai_control_test",ROOT/"plugins/control-console/server.py")
        mod=importlib.util.module_from_spec(spec)
        sys.modules[spec.name]=mod
        self.addCleanup(sys.modules.pop,spec.name)
        with patch.object(sys,"path",[str(ROOT/"plugins/control-console"),*sys.path]):
            spec.loader.exec_module(mod)
        args=dict(task_id="A",actor=self.actor,scope_version="v1",package_generation=1,reason="test",decision="pause")
        value=mod._dispatch(None,dict(jsonrpc="2.0",id=1,method="tools/call",params=dict(name="workflow_set_execution_authorization",arguments=args)))
        self.assertIn("desktop_identity_requires_local_confirmation",str(value))

    def fixture_report(self):
        import progress_store as store
        board=self.var/"board"
        board.mkdir()
        progress=board/"progress"
        paths=patch.multiple(store,VAR_ROOT=board,CONFIG_PATH=board/"roles.json",
            PROGRESS_ROOT=progress,REPORTS_ROOT=progress/"reports",
            STATE_PATH=progress/"current.json",LOCK_PATH=progress/".store.lock")
        paths.start()
        self.addCleanup(paths.stop)
        role=dict(role="设计",thread_id="thread1")
        store.CONFIG_PATH.write_text(json.dumps([role]))
        binding=dict(role,tasks=[dict(task_id="A",worker="test",acceptor=self.actor)])
        (self.var/"config/board-bindings.json").write_text(json.dumps(dict(schema_version=1,bindings=[binding])))
        self.report=dict(role,schema_version=1,report_id="report-a",reported_at="2026-12-16T10:00:00Z",
                         tasks=[dict(id="A",scope_version="v1",package_generation=1,state="进行中")])
        self.source=self.home/"报告.json"
        self.source.write_text(json.dumps(self.report))
        return store

    def test_report_import(self):
        store=self.fixture_report()
        def send(preview=None):
            return manager.import_report(self.var,self.source,preview)
        preview=send()
        self.assertFalse(store.STATE_PATH.exists())
        self.assertFalse(send(preview)["idempotent"])
        self.assertTrue(send(preview)["idempotent"])
        self.assertEqual(self.state()["status"],"submitted")
        self.assertEqual(store.board_progress()["progress_cards"][0]["tasks"][0]["id"],"A")
        audit=store._read_state()["reports"]["report-a"]["local_import"]
        self.assertEqual(audit["actor"],self.actor)
        self.assertEqual(audit["sha256"],preview["sha256"])
        bundle=manager.backup_local.create(self.var)
        self.assertEqual(manager.backup_local.verify(bundle,self.home/"new")["reports"],1)
        self.report["tasks"][0]["state"]="已完成"
        self.source.write_text(json.dumps(self.report))
        with self.assertRaises(ValueError):send(preview)
        with self.assertRaises(store.ConflictError):send(send())

    def test_report_guards(self):
        store=self.fixture_report()
        for changes in [dict(id="B"),dict(scope_version="v2"),dict(package_generation=True),
                        dict(acceptance={"state":"已验收"})]:
            report=dict(self.report,tasks=[dict(self.report["tasks"][0],**changes)])
            self.source.write_text(json.dumps(report))
            with self.assertRaises(ValueError):manager.import_report(self.var,self.source)
        self.source.write_text(json.dumps(self.report))
        preview=manager.import_report(self.var,self.source)
        with patch.object(rt.nt,"owner",return_value="win:S-1-5-21-999"):
            with self.assertRaises(ValueError):manager.import_report(self.var,self.source,preview)
        rt.control(self.var,self.state(),"cancel","cancel")
        with self.assertRaises(ValueError):manager.import_report(self.var,self.source,preview)
        self.assertFalse(store.STATE_PATH.exists())

    def empty_roles(self):
        store=self.fixture_report()
        store.CONFIG_PATH.write_text("[]")
        (self.var/"config/board-bindings.json").write_text('{"schema_version":1,"bindings":[]}')
        return store

    @unittest.skipUnless(sys.platform=="win32","Windows desktop")
    def test_process_identity_and_foreign_records(self):
        import os
        import subprocess
        import csv
        exe=Path(os.environ["SystemRoot"])/"System32/whoami.exe"
        output=subprocess.check_output([str(exe),"/user","/fo","csv","/nh"],
                                       creationflags=subprocess.CREATE_NO_WINDOW)
        legacy="win:"+next(csv.reader(output.decode("ascii",errors="replace").splitlines()))[-1]
        with patch.dict(os.environ,SystemRoot=str(self.home),USERNAME="test",USERPROFILE=str(self.home)):
            self.assertTrue(self.actual_owner()==legacy)
        store=self.empty_roles()
        args=(self.var,["A"],"设计","thread1")
        manager.bind_report_role(*args,manager.bind_report_role(*args))
        report=manager.import_report(self.var,self.source)
        remove=manager.bind_report_role(*args,remove=True)
        state=self.state()
        roles=store.CONFIG_PATH.read_bytes()
        projects=self.var/"config/task-projects.json"
        prior=projects.read_bytes()
        with patch.object(rt.nt,"owner",self.actual_owner):
            with self.assertRaises(ValueError):manager.bind_report_role(*args,remove,remove=True)
            with self.assertRaises(ValueError):manager.import_report(self.var,self.source,report)
            with self.assertRaises(ValueError):rt.control(self.var,state,"cancel","foreign")
            with self.assertRaises(PermissionError):
                manager.task_project.assign(self.var,"A","v1",1,"changed","测试")
        self.assertEqual(roles,store.CONFIG_PATH.read_bytes())
        self.assertEqual(prior,projects.read_bytes())
        self.assertFalse(store.STATE_PATH.exists())
        self.assertEqual(state,self.state())

    def test_local_binding_and_import(self):
        store=self.empty_roles()
        args=(self.var,["A"],"设计","thread1")
        preview=manager.bind_report_role(*args)
        self.assertEqual(store.load_roles(),[])
        manager.bind_report_role(*args,preview)
        info=manager.import_report(self.var,self.source)
        self.assertTrue(manager.import_report(self.var,self.source,info)["ok"])
        self.assertEqual(json.loads((self.var/"config/board-bindings.json").read_bytes())["bindings"],[])
        self.submit("B")
        args=(self.var,["B"],"设计","thread1")
        manager.bind_report_role(*args,manager.bind_report_role(*args))
        with self.assertRaisesRegex(ValueError,"完整覆盖"):manager.import_report(self.var,self.source)

    def test_removal_requires_current_revision(self):
        store=self.empty_roles()
        args=(self.var,["A"],"设计","thread1")
        manager.bind_report_role(*args,manager.bind_report_role(*args))
        before=store.CONFIG_PATH.read_bytes()
        preview=manager.bind_report_role(*args,remove=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE tasks SET scope_version='v2',package_generation=2 WHERE task_id='A'")
        with self.assertRaisesRegex(ValueError,"重新确认"):
            manager.bind_report_role(*args,preview,remove=True)
        self.assertEqual(before,store.CONFIG_PATH.read_bytes())
        updated=manager.bind_report_role(*args,remove=True)
        summary=manager.removal_summary(updated)
        self.assertIn("已绑定 v1 第 1 版",summary)
        self.assertIn("当前 v2 第 2 版",summary)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE tasks SET status='cancelled' WHERE task_id='A'")
        with self.assertRaisesRegex(ValueError,"重新确认"):
            manager.bind_report_role(*args,updated,remove=True)
        self.assertEqual(before,store.CONFIG_PATH.read_bytes())
        fresh=manager.bind_report_role(*args,remove=True)
        manager.bind_report_role(*args,fresh,remove=True)
        self.assertEqual(json.loads(store.CONFIG_PATH.read_bytes())[0]["desktop_tasks"],[])

    def test_binding_conflicts(self):
        store=self.empty_roles()
        args=(self.var,["A"],"设计","thread1")
        preview=manager.bind_report_role(*args)
        with patch.object(rt.nt,"owner",return_value="win:S-1-5-21-999"):
            with self.assertRaises(ValueError):manager.bind_report_role(*args,preview)
        store.CONFIG_PATH.write_text('[{"role":"old","thread_id":"other","custom":42}]')
        with self.assertRaises(ValueError):manager.bind_report_role(*args,preview)
        manager.bind_report_role(*args,manager.bind_report_role(*args))
        with self.assertRaises(ValueError):manager.bind_report_role(self.var,["A"],"其他","thread1")
        self.assertEqual(json.loads(store.CONFIG_PATH.read_bytes())[0]["custom"],42)
        db=sqlite3.connect(self.path)
        with db:db.execute("update tasks set scope_version='v2'")
        db.close()
        self.report["tasks"][0]["scope_version"]="v2"
        self.source.write_text(json.dumps(self.report))
        with self.assertRaisesRegex(ValueError,"重新绑定"):manager.import_report(self.var,self.source)

    def test_cannot_replace_publisher(self):
        self.fixture_report()
        with self.assertRaisesRegex(ValueError,"发布绑定"):
            manager.bind_report_role(self.var,["A"],"设计","thread1")

    def test_unbind_cancelled_preserves_original(self):
        store=self.empty_roles()
        args=(self.var,["A"],"设计","thread1")
        manager.bind_report_role(*args,manager.bind_report_role(*args))
        manager.import_report(self.var,self.source,manager.import_report(self.var,self.source))
        original=store._report_path("report-a").read_bytes()
        rt.control(self.var,self.state(),"cancel","done")
        manager.bind_report_role(*args,manager.bind_report_role(*args,remove=True),remove=True)
        self.submit("B")
        args=(self.var,["B"],"设计","thread1")
        manager.bind_report_role(*args,manager.bind_report_role(*args))
        self.report.update(report_id="report-b",reported_at="2026-12-17T10:00:00Z")
        self.report["tasks"][0]["id"]="B"
        self.source.write_text(json.dumps(self.report))
        manager.import_report(self.var,self.source,manager.import_report(self.var,self.source))
        self.assertEqual(original,store._report_path("report-a").read_bytes())
        self.assertEqual(len(store._read_state()["reports"]),2)

    def test_desktop_role_rejects_unconfirmed_report(self):
        store=self.empty_roles()
        args=(self.var,["A"],"设计","thread1")
        manager.bind_report_role(*args,manager.bind_report_role(*args))
        with self.assertRaises(store.IdentityError):
            store.submit_report(self.report)
        self.assertFalse(store.STATE_PATH.exists())
