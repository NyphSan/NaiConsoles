import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import review_task as rt


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.var=Path(tmp.name).resolve()/"var"
        (self.var/"config").mkdir(parents=True)
        self.db=self.var/"workflow.sqlite3"
        flow=rt.nt.Workflow(self.db)
        identity=patch.object(rt.nt,"owner",return_value="win:S-1-5-21-123")
        self.owner=identity.start()
        self.addCleanup(identity.stop)
        data=dict(task_id="REV",project="验证",worker="test",goal="交付文本",criteria="包含 OK",
                  deps="",next="开始",constraints="保留原件",inputs="")
        rt.nt.submit(self.var,data,self.owner())
        claim=flow.claim("test",lease_seconds=60,task_id="REV")
        token=claim["claim_token"]
        flow.start("REV","test",token)
        rel="deliverables/report.txt"
        flow.write_artifact("REV","test",token,"v1",claim["package_generation"],rel,"OK")
        flow.result("REV","test",token,{"scope_version":"v1","summary":"ok","artifacts":[{"path":rel}]})
        self.file=next(self.var.rglob("report.txt"))
        self.review=rt.preview(self.var,"REV")

    @unittest.skipUnless(sys.platform=="win32","Windows")
    def test_project_picker_no_fallback(self):
        import tkinter as tk
        from tkinter import ttk
        app=tk.Tk()
        app.withdraw()
        self.addCleanup(app.destroy)
        for project,expected in (("另一项目",""),("未关联",""),("验证","REV"),("","REV")):
            window=tk.Toplevel(app)
            window.withdraw()
            fields,_,yes,no=rt.build_window(window,self.var,project=project)
            picker=next(w for w in fields[0].master.winfo_children() if isinstance(w,ttk.Combobox))
            self.assertEqual(picker.get(),expected)
            self.assertEqual(bool(picker["values"]),bool(expected))
            self.assertEqual(no.instate(["disabled"]),not expected)
            self.assertEqual(yes.instate(["disabled"]),not expected)
            window.destroy()

    def test_project_changed_before_commit(self):
        review=rt.preview(self.var,"REV",project="验证")
        rt.nt.assign(self.var,"REV","v1",1,"另一项目",previous="验证")
        with self.assertRaisesRegex(ValueError,"项目已变化"):
            rt.preview(self.var,"REV",project="验证")
        for action in ("accept","reject"):
            with self.assertRaisesRegex(ValueError,"项目已变化"):
                rt.decide(self.var,review,action,"核对",True,"依据","下一步",project="验证")
            self.assertEqual(self.status(),"result")
        updated=rt.preview(self.var,"REV",project="另一项目")
        rt.decide(self.var,updated,"accept","核对",True,project="另一项目")
        self.assertEqual(self.status(),"accepted")

    def status(self):
        conn=sqlite3.connect(self.db)
        try:return conn.execute("select status from tasks").fetchone()[0]
        finally:conn.close()

    def test_legacy_same_windows_identity_cannot_accept(self):
        from contextlib import closing
        with closing(sqlite3.connect(self.db)) as db,db:
            db.execute("update tasks set worker=? where task_id='REV'",(self.owner().removeprefix("win:"),))
        with self.assertRaisesRegex(ValueError,"验收人与负责人"):
            rt.preview(self.var,"REV")
        with self.assertRaisesRegex(rt.ContractError,"distinct identities"):
            rt.nt.Workflow(self.db).accept("REV",self.owner(),"禁止自验")
        self.assertEqual(self.status(),"result")

    def test_review_authorization_change(self):
        from contextlib import closing
        with closing(sqlite3.connect(self.db)) as db,db:
            db.execute("""INSERT INTO workflow_events(event_id,task_id,kind,actor,package_generation,created_at,payload)
                        VALUES('invalid-auth','REV','execution_authorization','test',1,1,'PRIVATE')""")
        with self.assertRaisesRegex(ValueError,"授权记录异常"):
            rt.preview(self.var,"REV")
        for action in ("accept","reject"):
            with self.assertRaisesRegex(ValueError,"授权记录异常"):
                rt.decide(self.var,self.review,action,"核对",True,"依据","补交")
        self.assertEqual(self.status(),"result")
        with closing(sqlite3.connect(self.db)) as db,db:
            self.assertEqual(db.execute("select count(*) from workflow_events where kind in ('accepted','result_rejected')").fetchone()[0],0)
            db.execute("""INSERT INTO workflow_events(event_id,task_id,kind,actor,package_generation,created_at,payload)
                        VALUES('new-auth','REV','execution_authorization','test',1,2,'{"decision":"resume"}')""")
        with self.assertRaisesRegex(ValueError,"重新打开"):
            rt.decide(self.var,self.review,"accept","旧窗口",True)
        rt.decide(self.var,rt.preview(self.var,"REV"),"accept","再次核对",True)
        self.assertEqual(self.status(),"accepted")

    def test_local_detail_permissions(self):
        import manage_console as manager
        record=manager.task_record(self.var,"REV")
        self.assertTrue(record["can_review"])
        self.assertEqual(record["goal"],"交付文本")
        self.assertNotIn("payload",record)
        with patch.object(rt.nt,"owner",return_value="win:S-1-5-21-999"):
            other=manager.task_record(self.var,"REV")
            self.assertFalse(other["can_review"])
            self.assertNotIn("goal",other)
        next(self.var.rglob("package.json")).write_text("{}")
        broken=manager.task_record(self.var,"REV")
        self.assertFalse(broken["can_review"])
        self.assertNotIn("criteria",broken)

    def test_accept(self):
        import manage_console as manager
        self.assertEqual(self.review["entries"][0]["text"],"OK")
        with self.assertRaises(ValueError):
            rt.decide(self.var,self.review,"accept","OK")
        rt.decide(self.var,self.review,"accept","OK",True)
        self.assertEqual(self.status(),"accepted")
        record=manager.task_record(self.var,"REV")
        self.assertEqual(record["acceptance_decision"],"OK")
        self.assertNotIn("result",record)
        self.assertFalse(record["can_review"])
        with self.assertRaises(ValueError):
            rt.decide(self.var,self.review,"accept","OK",True)
        conn=sqlite3.connect(self.db)
        try:
            conn.execute("UPDATE tasks SET acceptance_decision='changed'")
            conn.commit()
        finally:
            conn.close()
        record=manager.task_record(self.var,"REV")
        self.assertNotIn("acceptance_decision",record)
        self.assertIn("无法核实",record["next_action"])

    def test_reject(self):
        import manage_console as manager
        with self.assertRaises(ValueError):
            rt.decide(self.var,self.review,"reject","缺少记录")
        rt.decide(self.var,self.review,"reject","缺少记录",False,"第1行","补充记录")
        self.assertEqual(self.status(),"blocked")
        view=manager.task_record(self.var,"REV")
        self.assertEqual(view["return_reason"],"缺少记录")
        self.assertEqual(view["return_evidence"],"第1行")
        self.assertEqual(view["next_action"],"补充记录")
        self.assertFalse(view["can_review"])
        with patch.object(rt.nt,"owner",return_value="win:S-1-5-21-999"):
            other=manager.task_record(self.var,"REV")
            self.assertNotIn("return_reason",other)
            self.assertNotIn("return_evidence",other)
        with patch.object(rt,"rejection",return_value={"result_event_id":"other","reason":"wrong",
                                                        "evidence":"wrong","next_action":"wrong"}):
            stale=manager.task_record(self.var,"REV")
            self.assertNotIn("return_reason",stale)
            self.assertIn("无法核实",stale["next_action"])

    def test_constraint_mismatch(self):
        self.assertEqual(self.review["constraints"],"保留原件")
        conn=sqlite3.connect(self.db)
        try:
            payload=json.loads(conn.execute("select payload from tasks").fetchone()[0])
            payload["package_spec"]["inputs"]=[]
            conn.execute("update tasks set payload=?",(json.dumps(payload),))
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(ValueError):
            rt.preview(self.var,"REV")

    def test_shared_file(self):
        (self.var/"outside.txt").hardlink_to(self.file)
        self.assertTrue(rt.preview(self.var,"REV")["entries"][0]["issue"])
        with self.assertRaises(ValueError):
            rt.decide(self.var,self.review,"accept","OK",True)

    def test_readback_mismatch(self):
        append=rt.nt.Workflow._append_event
        def altered(conn,task,generation,kind,actor,payload,now):
            return append(conn,task,generation,kind,actor,dict(payload,evidence="different"),now)
        with patch.object(rt.nt.Workflow,"_append_event",side_effect=altered):
            with self.assertRaisesRegex(RuntimeError,"勿重复提交"):
                rt.decide(self.var,self.review,"reject","缺口",False,"证据","补充")
        self.assertEqual(self.status(),"blocked")

    @unittest.skipUnless(sys.platform=="win32","Windows desktop")
    def test_return_summary(self):
        import tkinter as tk
        from tkinter import messagebox
        app=tk.Tk()
        app.withdraw()
        with patch.object(messagebox,"askyesno",side_effect=[False,True]) as ask,patch.object(messagebox,"showinfo"):
            fields,checked,yes,no=rt.build_window(app,self.var)
            values=["缺少原始表","附件只有摘要","附上原始表"]
            for f,v in zip(fields,values):
                f.insert(0,v)
            no.invoke()
            self.assertEqual(self.status(),"result")
            self.assertEqual([f.get() for f in fields],values)
            for v in values+[self.review["event"]]:
                self.assertIn(v,ask.call_args.args[1])
            no.invoke()
            self.assertEqual(self.status(),"blocked")

    def test_recent_delivery_scope(self):
        import manage_console as manager
        host=manager.console_host
        with patch.object(host,"HOME",self.var.parent):
            rt.decide(self.var,self.review,"reject","PRIVATE",False,"PRIVATE","PRIVATE")
            events=host.snapshot(project="验证")["activity"]
            self.assertEqual([e["kind"] for e in events],["result_rejected","result"])
            self.assertNotIn("PRIVATE",json.dumps(events))
            self.assertEqual(host.snapshot(project="other")["activity"],[])
            rt.rework(self.var,rt.rework_preview(self.var,"REV"))
            page=host.snapshot(task_id="REV")
            self.assertEqual(page["activity"],[])
            self.assertIn("result_rejected",[e["kind"] for e in page["detail"]["history"]])

    def test_rework(self):
        rt.decide(self.var,self.review,"reject","缺少记录",False,"第1行","补充记录")
        flow=rt.nt.Workflow(self.db)
        with self.assertRaisesRegex(ValueError,"项目已变化"):
            rt.rework_preview(self.var,"REV",project="未关联")
        plan=rt.rework_preview(self.var,"REV",project="验证")
        self.assertEqual(plan["project"],"验证")
        rt.rework(self.var,plan)
        self.assertEqual(self.status(),"submitted")
        state=rt.control_preview(self.var,"REV")
        self.assertFalse(state["enabled"])
        self.assertEqual(state["scope"],"v2")
        import manage_console as manager
        record=manager.task_record(self.var,"REV")
        self.assertEqual(record["next_action"],"补充记录")
        self.assertFalse(record["execution_enabled"])
        self.assertNotIn("return_reason",record)
        self.assertEqual(record["bound"],"deliverables/revision-2")
        self.assertFalse(record["can_review"])
        self.assertFalse(flow.claim("test",task_id="REV")["claimed"])
        backup=self.prepare_snapshot()
        dest=self.var.parent/"补交恢复"
        backup.verify(backup.create(self.var),dest)
        self.assertEqual((dest/self.file.relative_to(self.var)).read_text(),"OK")
        self.assertEqual(rt.control_preview(dest,"REV"),state)
        self.assertTrue(any(b["package_generation"]==2 and b["project"]=="验证"
                            for b in json.loads((dest/"config/task-projects.json").read_bytes())["bindings"]))
        flow=rt.nt.Workflow(dest/backup.DB)
        rt.control(dest,state,"resume","验证补交")
        token=flow.claim("test",task_id="REV")["claim_token"]
        flow.start("REV","test",token)
        rel="deliverables/revision-2/report.txt"
        flow.write_artifact("REV","test",token,"v2",2,rel,"OK v2")
        flow.result("REV","test",token,{"scope_version":"v2","summary":"ok","artifacts":[{"path":rel}]})
        review=rt.preview(dest,"REV")
        self.assertEqual(review["entries"][0]["text"],"OK v2")
        self.assertEqual(self.file.read_text(),"OK")
        rt.decide(dest,review,"accept","补交通过",True)
        self.assertEqual(rt.control_preview(dest,"REV")["status"],"accepted")
        self.assertEqual(self.status(),"submitted")

    @unittest.skipUnless(sys.platform=="win32","Windows desktop")
    def test_arrange_button(self):
        import tkinter as tk
        from tkinter import messagebox
        import manage_console as mc
        rt.decide(self.var,self.review,"reject","缺少记录",False,"第1行","补充记录")
        app=tk.Tk()
        app.withdraw()
        self.addCleanup(app.destroy)
        with patch.object(mc.console_host,"HOME",self.var.parent),patch.object(messagebox,"askyesno",side_effect=[False,True]),patch.object(messagebox,"showinfo"),patch.object(messagebox,"showerror") as errors:
            tree,_,_=mc.build(app,self.var)
            button=next(b for f in tree.master.master.winfo_children() for b in f.winfo_children()
                        if b.winfo_class()=="TButton" and b.cget("text")=="安排补交")
            tree.selection_set(tree.get_children()[0])
            app.update()
            self.assertFalse(button.instate(["disabled"]))
            button.invoke()
            self.assertEqual(self.status(),"blocked")
            button.invoke()
            errors.assert_not_called()
            self.assertEqual(self.status(),"submitted")
            self.assertIn("暂停领取",tree.set(tree.get_children()[0],"status"))

    def test_history_across_three_generations(self):
        backup=self.prepare_snapshot()
        var=self.var
        review=self.review
        for number in (2,3):
            rt.decide(var,review,"reject","缺少记录",False,"第1行","补充记录")
            rt.rework(var,rt.rework_preview(var,"REV"))
            dest=self.var.parent/f"恢复{number}"
            info=backup.verify(backup.create(var),dest)
            self.assertEqual(info["artifacts"],number-1)
            var=dest
            state=rt.control_preview(var,"REV")
            rt.control(var,state,"resume","测试")
            flow=rt.nt.Workflow(var/backup.DB)
            token=flow.claim("test",task_id="REV")["claim_token"]
            flow.start("REV","test",token)
            rel=f"deliverables/revision-{number}/report.txt"
            scope=f"v{number}"
            flow.write_artifact("REV","test",token,scope,number,rel,"OK "+scope)
            flow.result("REV","test",token,{"scope_version":scope,"artifacts":[{"path":rel}]})
            review=rt.preview(var,"REV")
        rt.decide(var,review,"accept","通过",True)
        info=backup.verify(backup.create(var))
        self.assertEqual((info["artifacts"],info["historical_artifacts"]),(3,2))
        first=var/self.file.relative_to(self.var)
        first.write_bytes(b"NO")
        with self.assertRaisesRegex(ValueError,"v1 历史原件"):
            backup.create(var)
        first.write_bytes(b"OK")
        (first.parent/"revision-2/report.txt").unlink()
        with self.assertRaisesRegex(ValueError,"v2 历史原件"):
            backup.create(var)

    def test_backup_acceptance_consistency(self):
        backup=self.prepare_snapshot()
        rt.decide(self.var,self.review,"accept","OK",True)
        backup.verify(backup.create(self.var))
        db=sqlite3.connect(self.db)
        self.addCleanup(db.close)
        for field,value in (("acceptance_decision","changed"),("accepted_by","other"),("status","result")):
            with self.subTest(field=field):
                original=db.execute(f"SELECT {field} FROM tasks").fetchone()[0]
                with db:
                    db.execute(f"UPDATE tasks SET {field}=?",(value,))
                try:
                    with self.assertRaisesRegex(ValueError,"验收记录"):
                        backup.create(self.var)
                finally:
                    with db:
                        db.execute(f"UPDATE tasks SET {field}=?",(original,))

    def test_current_result_must_match_event(self):
        backup=self.prepare_snapshot()
        db=sqlite3.connect(self.db)
        try:
            result=json.loads(db.execute("select result from tasks").fetchone()[0])
            result["artifacts"]=[]
            db.execute("update tasks set result=?",(json.dumps(result),))
            db.commit()
        finally:
            db.close()
        with self.assertRaisesRegex(ValueError,"当前交付与历史记录不一致"):
            backup.create(self.var)

    def test_stale_rework(self):
        rt.decide(self.var,self.review,"reject","缺少记录",False,"第1行","补充记录")
        plan=rt.rework_preview(self.var,"REV")
        self.file.write_text("NEW")
        with self.assertRaises(ValueError):
            rt.rework(self.var,plan)
        self.assertEqual(self.status(),"blocked")

    def test_changed(self):
        self.file.write_text("NO")
        with self.assertRaises(ValueError):
            rt.decide(self.var,self.review,"accept","OK",True)
        self.assertEqual(self.status(),"result")
        changed=rt.preview(self.var,"REV")
        self.assertTrue(changed["entries"][0]["issue"])
        with self.assertRaises(ValueError):
            rt.decide(self.var,changed,"accept","OK",True)

    def test_changed_actor_cannot_adopt_review(self):
        from contextlib import closing
        from workflow_runtime import WorkflowError
        def snapshot():
            with closing(sqlite3.connect(self.db)) as conn:
                return list(conn.iterdump())
        before=snapshot()
        self.owner.return_value="win:S-1-5-21-999"
        forged=dict(self.review,actor=self.owner())
        for action in ("accept","reject"):
            with self.subTest(action=action):
                with self.assertRaises((ValueError,WorkflowError)):
                    rt.decide(self.var,forged,action,"checked",True,"line 1","revise")
                self.assertEqual(snapshot(),before)
        with self.assertRaises(PermissionError):
            rt.nt.assign(self.var,"REV","v1",1,"new",previous=forged.get("project"))
        self.assertEqual(snapshot(),before)

    def test_other_user(self):
        self.owner.return_value="win:other"
        with self.assertRaises(ValueError):rt.preview(self.var,"REV")
        with self.assertRaises(ValueError):rt.decide(self.var,self.review,"accept","ok",True)
        self.assertEqual(self.status(),"result")

    def test_stale_revision(self):
        conn=sqlite3.connect(self.db)
        conn.execute("UPDATE tasks SET package_generation=2")
        conn.commit()
        conn.close()
        with self.assertRaises(ValueError):
            rt.decide(self.var,self.review,"reject","不符",False,"位置","复查")
        self.assertEqual(self.status(),"result")

    @unittest.skipUnless(sys.platform=="win32","Windows")
    def test_ui(self):
        import tkinter as tk
        from tkinter import messagebox
        app=tk.Tk()
        app.withdraw()
        with patch.object(messagebox,"askyesno",side_effect=[False,True]),patch.object(messagebox,"showinfo"):
            fields,checked,yes,no=rt.build_window(app,self.var)
            fields[0].insert(0,"reviewed")
            checked.set(True)
            yes.invoke()
            self.assertEqual(self.status(),"result")
            yes.invoke()
            self.assertEqual(self.status(),"accepted")

    @unittest.skipUnless(sys.platform=="win32","Windows")
    def test_locate_and_refresh(self):
        import tkinter as tk
        from tkinter import messagebox,simpledialog
        app=tk.Tk()
        app.withdraw()
        self.addCleanup(app.destroy)
        fields,checked,yes,no=rt.build_window(app,self.var)
        buttons={w.winfo_name():w for f in fields[0].master.winfo_children() for w in f.winfo_children()}
        fields[0].insert(0,"draft")
        checked.set(True)
        with patch.object(messagebox,"askyesno",side_effect=[False,True]),patch.object(simpledialog,"askstring",side_effect=["unknown","unknown"," REV "]):
            buttons["locate"].invoke()
            self.assertEqual(fields[0].get(),"draft")
            self.assertTrue(checked.get())
            buttons["locate"].invoke()
            self.assertTrue(yes.instate(["disabled"]) and no.instate(["disabled"]))
            self.assertFalse(checked.get())
            self.assertEqual(fields[0].get(),"")
            buttons["locate"].invoke()
            self.assertTrue(yes.instate(["!disabled"]))
            with patch.object(rt.nt,"owner",return_value="other"):
                buttons["refresh"].invoke()
                self.assertTrue(yes.instate(["disabled"]) and no.instate(["disabled"]))
            buttons["refresh"].invoke()
            self.assertTrue(yes.instate(["!disabled"]))
        self.assertEqual(self.status(),"result")

    @unittest.skipUnless(sys.platform=="win32","Windows")
    def test_selected_task_and_close(self):
        import tkinter as tk
        from tkinter import messagebox,ttk
        app=tk.Tk()
        app.withdraw()
        self.addCleanup(app.destroy)
        window=tk.Toplevel(app)
        window.withdraw()
        fields,checked,yes,no=rt.build_window(window,self.var,initial_task="OTHER")
        form=fields[0].master
        picker=next(w for w in form.winfo_children() if isinstance(w,ttk.Combobox))
        refresh=next(w for f in form.winfo_children() for w in f.winfo_children() if w.winfo_name()=="refresh")
        refresh.invoke()
        self.assertEqual(picker.get(),"")
        self.assertTrue(yes.instate(["disabled"]) and no.instate(["disabled"]))
        picker.set("REV")
        picker.event_generate("<<ComboboxSelected>>")
        self.assertTrue(yes.instate(["!disabled"]))
        fields[0].insert(0,"unfinished")
        with patch.object(messagebox,"askyesno",side_effect=[False,True]) as ask:
            close=window.protocol("WM_DELETE_WINDOW")
            window.tk.call(close)
            self.assertEqual(fields[0].get(),"unfinished")
            self.assertEqual(ask.call_args.kwargs["default"],"no")
            window.tk.call(close)
        self.assertFalse(window.winfo_exists())
        self.assertEqual(self.status(),"result")

    def test_missing_or_binary(self):
        self.file.unlink()
        self.assertTrue(rt.preview(self.var,"REV")["entries"][0]["issue"])
        self.file.write_bytes(b"\x00\xff")
        self.assertTrue(rt.preview(self.var,"REV")["entries"][0]["issue"])

    def test_restore_detects_inconsistent_contract_with_valid_hashes(self):
        from contextlib import closing
        backup=self.prepare_snapshot()
        with closing(sqlite3.connect(self.db)) as db, db:
            payload=json.loads(db.execute("select payload from tasks").fetchone()[0])
            payload["package_spec"]["write_bounds"]=["different"]
            db.execute("update tasks set payload=?",(json.dumps(payload),))
        with patch.object(backup,"verify"):
            old=backup.create(self.var)
        dest=self.var.parent/"invalid"
        with self.assertRaises(ValueError):
            backup.verify(old,dest)
        self.assertFalse(dest.exists())
        with self.assertRaises(ValueError):
            backup.create(self.var)

    def test_package_change(self):
        package=self.file.parent.parent/"package.json"
        data=json.loads(package.read_bytes())
        data["fields"]["criteria"]=["altered"]
        package.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            rt.decide(self.var,self.review,"accept","OK",True)
        self.assertEqual(self.status(),"result")

    def prepare_snapshot(self):
        import backup_local
        (self.var/"board").mkdir(exist_ok=True)
        (self.var/"board/roles.json").write_text("[]")
        return backup_local

    def test_multi_criterion_receipt_and_restore(self):
        import manage_console as manager
        import tkinter as tk
        from tkinter import ttk,messagebox
        data=dict(task_id="MULTI",project="验证",worker="test",goal="两份交付",criteria="含编号\n交叉核对",
                  deps="",next="提交",constraints="",inputs="")
        rt.nt.submit(self.var,data,self.owner())
        flow=rt.nt.Workflow(self.db)
        token=flow.claim("test",lease_seconds=60,task_id="MULTI")["claim_token"]
        flow.start("MULTI","test",token)
        paths=["deliverables/a.txt","deliverables/b.txt"]
        for path in paths:
            flow.write_artifact("MULTI","test",token,"v1",1,path,"OK 123")
        flow.result("MULTI","test",token,dict(scope_version="v1",summary="ok",artifacts=[dict(path=p) for p in paths]))
        review=rt.preview(self.var,"MULTI")
        for links in (None,["1"],["","2"],["1","2,2"],["1","3"],["1","0"]):
            with self.assertRaises(ValueError):
                rt.decide(self.var,review,"accept","通过",True,links=links)
        app=tk.Tk()
        app.withdraw()
        errors=[]
        app.report_callback_exception=lambda *args:errors.append(args)
        try:
            fields,checked,yes,_=rt.build_window(app,self.var,initial_task="MULTI")
            body=next(w for frame in app.winfo_children() for w in frame.winfo_children() if isinstance(w,tk.Text))
            refs=[w for w in body.winfo_children() if isinstance(w,ttk.Entry)]
            self.assertEqual(len(refs),2)
            fields[0].insert(0,"核对通过")
            checked.set(True)
            with patch.object(messagebox,"showerror") as error,patch.object(messagebox,"askyesno",return_value=True) as ask,patch.object(messagebox,"showinfo"):
                yes.invoke()
                error.assert_called_once()
                ask.assert_not_called()
                refs[0].insert(0,"2")
                refs[1].insert(0,"1，2")
                yes.invoke()
                ask.assert_called_once()
                self.assertFalse(errors)
        finally:
            try:app.destroy()
            except tk.TclError:pass
        files=[[paths[1]],paths]
        self.assertEqual(manager.task_record(self.var,"MULTI")["checked_files"],files)
        backup=self.prepare_snapshot()
        bundle=backup.create(self.var)
        dest=self.var.parent/"另一目录"
        backup.verify(bundle,dest)
        self.assertEqual(manager.task_record(dest,"MULTI")["checked_files"],files)
        self.assertTrue(backup.verify(backup.create(dest)))

    def test_restore_review_without_source(self):
        backup=self.prepare_snapshot()
        bundle=backup.create(self.var)
        dest=self.var.parent/"新 工作库"
        self.file.unlink()
        info=backup.verify(bundle,dest)
        self.assertEqual(info["artifacts"],1)
        review=rt.preview(dest,"REV")
        self.assertEqual(review["entries"][0]["text"],"OK")
        rt.decide(dest,review,"accept","OK",True)
        self.assertEqual(self.status(),"result")
        db=sqlite3.connect(dest/backup.DB)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("select status,claim_token,lease_until from tasks").fetchone(),("accepted",None,None))

    def test_changed_artifact_cannot_be_backed_up(self):
        backup=self.prepare_snapshot()
        self.file.write_text("NO")
        with self.assertRaisesRegex(ValueError,"交付证据"):
            backup.create(self.var)

    def test_expired_live_task_read_only_and_renewal_guard(self):
        import manage_console as m
        from contextlib import closing
        import time
        rt.nt.submit(self.var,dict(task_id="STALE",project="验证",worker="test",goal="工作",
            criteria="OK",deps="",next="开始",constraints="",inputs=""),self.owner())
        flow=rt.nt.Workflow(self.db)
        token=flow.claim("test",task_id="STALE")["claim_token"]
        flow.start("STALE","test",token)
        with closing(sqlite3.connect(self.db)) as db,patch.object(m.console_host,"HOME",self.var.parent):
            def deadline(value):
                with db:
                    db.execute("update tasks set lease_until=? where task_id='STALE'",(value,))
            deadline(1)
            before=list(db.iterdump())
            for project in ("","验证"):
                page=m.console_host.snapshot(status="recovery_required",task_id="STALE",project=project)
                self.assertEqual([t["task_id"] for t in page["tasks"]],["STALE"])
                for field in ("distribution","status_counts"):
                    self.assertEqual(page[field]["recovery_required"],1)
                self.assertEqual(page["detail"]["status"],"recovery_required")
                self.assertEqual(next(t for t in page["focus"] if t["task_id"]=="STALE")["status"],"recovery_required")
            self.assertIn("收回并暂停",m.task_record(self.var,"STALE")["next_action"])
            state=rt.control_preview(self.var,"STALE")
            self.assertEqual(list(db.iterdump()),before)
            deadline(time.time()+600)
            with self.assertRaises(ValueError):
                rt.control(self.var,state,"recover","expired")
            self.assertEqual(db.execute("select claim_token from tasks where task_id='STALE'").fetchone()[0],token)
            deadline(2)
            with self.assertRaises(ValueError):
                rt.control(self.var,state,"recover","changed")
            rt.control(self.var,rt.control_preview(self.var,"STALE"),"recover","checked")
            self.assertEqual(db.execute("select kind from workflow_events where task_id='STALE' order by event_seq desc limit 3").fetchall(),
                             [("execution_authorization",),("recovered",),("lease_expired",)])
            self.assertFalse(flow._is_ready("STALE"))

    def test_live_lease_stays_only_at_source(self):
        backup=self.prepare_snapshot()
        db=sqlite3.connect(self.db)
        self.addCleanup(db.close)
        rt.nt.submit(self.var,dict(task_id="LIVE",project="验证",worker="test",goal="运行中",
            criteria="OK",deps="",next="开始",constraints="",inputs=""),self.owner())
        flow=rt.nt.Workflow(self.db)
        token=flow.claim("test",task_id="LIVE")["claim_token"]
        flow.start("LIVE","test",token)
        self.assertTrue(token)
        dest=self.var.parent/"copy"
        info=backup.verify(backup.create(self.var),dest)
        self.assertEqual(info["isolated"],1)
        self.assertEqual(db.execute("select status,claim_token from tasks where task_id='LIVE'").fetchone(),("running",token))
        self.assertNotIn(token.encode(),(dest/backup.DB).read_bytes())
        copy=sqlite3.connect(dest/backup.DB)
        self.addCleanup(copy.close)
        self.assertEqual(copy.execute("select status,claim_token,lease_until from tasks where task_id='LIVE'").fetchone(),("recovery_required",None,None))
        self.assertEqual(copy.execute("select count(*) from workflow_events where kind='snapshot_lease_invalidated'").fetchone()[0],1)

        state=rt.control_preview(dest,"LIVE",project="验证")
        with self.assertRaises(ValueError):
            rt.control(dest,state,"resume","直接恢复")
        with patch.object(rt.nt,"owner",return_value="win:other"),self.assertRaises(ValueError):
            rt.control(dest,state,"recover","非指定用户")
        with patch.object(rt.nt.Workflow,"_append_event",side_effect=RuntimeError),self.assertRaises(RuntimeError):
            rt.control(dest,state,"recover","中断")
        self.assertEqual(copy.execute("select count(*) from recovery_events").fetchone()[0],0)
        self.assertEqual(rt.control_preview(dest,"LIVE",project="验证"),state)
        rt.control(dest,state,"recover","已核对")
        with self.assertRaises(ValueError):
            rt.control(dest,state,"recover","重复操作")
        after=rt.control_preview(dest,"LIVE")
        self.assertEqual((after["status"],after["enabled"]),("submitted",False))
        self.assertFalse(rt.nt.Workflow(dest/backup.DB)._is_ready("LIVE"))
        self.assertEqual(copy.execute("select reason from recovery_events").fetchall(),[("已核对",)])
        self.assertEqual(db.execute("select status,claim_token from tasks where task_id='LIVE'").fetchone(),("running",token))
        self.assertEqual(backup.verify(backup.create(dest))["isolated"],0)

    def test_release_document_and_explicit_files(self):
        import json
        backup=self.prepare_snapshot()
        folder=self.var/"releases"/"REV"
        folder.mkdir(parents=True)
        (folder/"private.txt").write_text("unrelated")
        doc=self.var.parent/"docs"/"release.md"
        doc.parent.mkdir()
        doc.write_text("requirements")
        payload=dict(artifact_root=str(folder),package_ref=str(doc))
        db=sqlite3.connect(self.db)
        with db:
            db.execute("update tasks set artifact_root=?,package_ref=?,payload=?,result=null,status='submitted'",
                       (str(folder),str(doc),json.dumps(payload)))
        db.close()
        # Simulate an earlier writer that omitted the referenced document.
        prior=backup.create(self.var)
        manifest=json.loads(backup.protect((prior/"manifest").read_bytes(),True))
        key="evidence/release-docs/release.md"
        index=list(manifest["files"]).index(key)
        (prior/str(index)).unlink()
        for i in range(index+1,len(manifest["files"])):
            (prior/str(i)).rename(prior/str(i-1))
        del manifest["files"][key]
        (prior/"manifest").write_bytes(backup.protect(json.dumps(manifest).encode()))
        target=self.var.parent/"incomplete"
        with self.assertRaisesRegex(ValueError,"另建当前快照"):
            backup.verify(prior,target)
        self.assertFalse(target.exists())
        self.assertTrue(doc.is_file())
        dest=self.var.parent/"restore"
        backup.verify(backup.create(self.var),dest)
        self.assertFalse((dest/"releases/REV/private.txt").exists())
        self.assertEqual((dest/"evidence/release-docs/release.md").read_text(),"requirements")
        self.assertEqual(backup.verify(backup.create(dest))["tasks"],1)

        artifact=folder/"original.txt"
        artifact.write_bytes(b"release")
        result=dict(scope_version="v1",artifacts=[dict(path=str(artifact),size=7,sha256=backup.digest(artifact))])
        db=sqlite3.connect(self.db)
        with db:
            db.execute("UPDATE tasks SET status='result',result=?",(json.dumps(result),))
        db.close()
        rt.nt.Workflow(self.db).accept("REV",self.owner(),"verified")
        bundle=backup.create(self.var)
        folder.rename(folder.with_name("offline"))
        restored=self.var.parent/"accepted-restore"
        self.assertEqual(backup.verify(bundle,restored)["artifacts"],1)
        self.assertEqual((restored/"releases/REV/original.txt").read_bytes(),b"release")
        self.assertEqual(backup.verify(backup.create(restored))["artifacts"],1)
        db=sqlite3.connect(restored/backup.DB)
        with db:
            db.execute("UPDATE tasks SET acceptance_decision='changed'")
        db.close()
        with self.assertRaisesRegex(ValueError,"验收记录"):
            backup.create(restored)
        db=sqlite3.connect(restored/backup.DB)
        with db:
            db.execute("UPDATE tasks SET acceptance_decision='verified',result=json_set(result,'$.scope_version','v2')")
        db.close()
        with self.assertRaisesRegex(ValueError,"验收记录"):
            backup.create(restored)
