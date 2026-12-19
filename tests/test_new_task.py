import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import new_task as nt


class TestCreation(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.var=Path(tmp.name).resolve()/"var"
        (self.var/"config").mkdir(parents=True)
        nt.Workflow(self.var/"workflow.sqlite3")
        self.actor="win:S-1-5-21-123"
        identity=patch.object(nt,"owner",return_value=self.actor)
        identity.start()
        self.addCleanup(identity.stop)
        self.data=dict(task_id="TEST-NEW",project="验证",worker="tester",goal="check",
                       constraints="只读输入",inputs="",criteria="A\nB",deps="",next="check source")

    def query(self,sql):
        db=sqlite3.connect(self.var/"workflow.sqlite3")
        try:
            return db.execute(sql).fetchall()
        finally:
            db.close()

    def test_same_windows_owner_alias(self):
        from workflow_runtime import ContractError
        for worker in ("S-1-5-21-123"," win:s-1-5-21-123 ","s-1-5-21-0123"):
            with self.subTest(worker=worker):
                with self.assertRaisesRegex(ValueError,"验收人与负责人"):
                    nt.submit(self.var,dict(self.data,worker=worker),self.actor)
                with self.assertRaisesRegex(ContractError,"distinct identities"):
                    nt.Workflow._payload(dict(task_id="SID",worker=worker,acceptor=self.actor,
                        scope_version="v1",dependencies=[],artifact_root="test",package_ref="test"))
        self.assertFalse((self.var/"evidence").exists())
        self.assertEqual(self.query("select * from tasks"),[])
        nt.submit(self.var,dict(self.data,worker="S-1-5-21-1234"),self.actor)
        self.assertEqual(self.query("select worker from tasks"),[("S-1-5-21-1234",)])

    def test_submit(self):
        nt.submit(self.var,self.data,self.actor)
        self.assertIn("未重复提交",nt.submit(self.var,self.data,self.actor))
        self.assertEqual(self.query("select status,acceptor,claim_token from tasks"),[("submitted",self.actor,None)])
        self.assertEqual(len(self.query("select * from workflow_events")),1)
        self.assertEqual(len(self.query("select * from workflow_handoffs")),1)
        self.assertEqual(json.loads((self.var/"config/task-projects.json").read_bytes())["bindings"][0]["project"],"验证")
        self.assertEqual(json.loads(self.query("select payload from tasks")[0][0])["package_spec"]["acceptance"],["A","B"])
        with self.assertRaises(ValueError):
            nt.submit(self.var,dict(self.data,goal="changed"),self.actor)

    def test_explicit_project_recovery(self):
        with patch.object(nt,"assign",side_effect=OSError):
            nt.submit(self.var,self.data,self.actor)
        def replay(callback):
            return nt.submit(self.var,self.data,self.actor,confirm_project=callback)
        self.assertIn("未关联",replay(lambda *_:False))
        self.assertFalse(nt.load_projects(self.var))
        self.assertIn("已关联项目",replay(lambda *_:True))
        self.assertIn("已保留",replay(lambda *_:self.fail("already assigned")))
        nt.assign(self.var,"TEST-NEW","v1",1,None,previous="验证")
        def intervening(task,project):
            nt.assign(self.var,task,"v1",1,"其他")
            return True
        self.assertIn("核对",replay(intervening))
        self.assertIn("其他",replay(lambda *_:self.fail("changed project")))
        self.assertEqual(nt.load_projects(self.var)[0][3],"其他")
        self.assertEqual(self.query("select count(*) from workflow_events"),[(1,)])

    def test_replay_after_unassign(self):
        nt.submit(self.var,self.data,self.actor)
        nt.assign(self.var,"TEST-NEW","v1",1,None,previous="验证")
        config=self.var/"config/task-projects.json"
        before=config.read_bytes()
        self.assertIn("未重复提交",nt.submit(self.var,self.data,self.actor))
        self.assertEqual(config.read_bytes(),before)
        self.assertEqual(self.query("select count(*) from workflow_events"),[(1,)])

    @unittest.skipUnless(sys.platform=="win32","Windows desktop")
    def test_draft_close(self):
        import tkinter as tk
        from tkinter import messagebox
        root=tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        form=tk.Toplevel(root)
        form.withdraw()
        widgets,act=nt.build_window(form,self.var)
        close=lambda:form.tk.call(form.protocol("WM_DELETE_WINDOW"))
        widgets["goal"].insert("1.0","还未填完")
        with patch.object(messagebox,"askyesnocancel",return_value=None):
            close()
        self.assertTrue(form.winfo_exists())
        with patch.object(messagebox,"askyesnocancel",return_value=True),patch.object(messagebox,"showerror") as error:
            with patch.object(nt,"save_json",side_effect=OSError("locked")):
                close()
            error.assert_called_once()
            self.assertTrue(form.winfo_exists())
            close()
        self.assertFalse(form.winfo_exists())
        draft=next(self.var.glob("draft-*.json"))
        self.assertEqual(json.loads(draft.read_bytes())["goal"],"还未填完")
        widgets,act=nt.build_window(root,self.var)
        widgets["goal"].insert("1.0","当前内容")
        draft.write_text('{"task_id":"OTHER"}')
        original={k:w.get("1.0","end-1c") for k,w in widgets.items()}
        with patch.object(messagebox,"askyesno",return_value=True),patch.object(messagebox,"showerror") as error:
            act("读取草稿")
            error.assert_called_once()
        self.assertEqual({k:w.get("1.0","end-1c") for k,w in widgets.items()},original)
        self.assertEqual(self.query("select count(*) from tasks"),[(0,)])

    def test_invalid(self):
        for field,value in (("worker",self.actor),("criteria"," "),("deps","MISSING"),("deps","TEST-NEW"),("task_id","../a")):
            with self.assertRaises(ValueError):
                nt.submit(self.var,dict(self.data,**{field:value}),self.actor)
        with self.assertRaises(ValueError):
            nt.submit(self.var,self.data,"master")
        self.assertEqual(self.query("select * from tasks"),[])

    def test_partial(self):
        with patch.object(nt,"assign",side_effect=ValueError):
            self.assertIn("已入库",nt.submit(self.var,self.data,self.actor))
        self.assertIn("未重复提交",nt.submit(self.var,self.data,self.actor))
        self.assertEqual(len(self.query("select * from tasks")),1)
    @unittest.skipUnless(sys.platform=="win32","Windows desktop")
    def test_manager_locates_submission_and_replay(self):
        import tkinter as tk
        from tkinter import messagebox, ttk
        import manage_console as manager
        app=tk.Tk()
        app.withdraw()
        self.addCleanup(app.destroy)
        errors=[]
        app.report_callback_exception=lambda kind,error,tb:errors.append(str(error))
        original=nt.build_window
        def button(parent,label):
            for child in parent.winfo_children():
                if isinstance(child,ttk.Button) and child.cget("text")==label:
                    return child
                match=button(child,label)
                if match is not None:return match
        def form(window,var,**kwargs):
            widgets,act=original(window,var,**kwargs)
            def submit():
                try:
                    for key,box in widgets.items():
                        box.delete("1.0","end")
                        box.insert("1.0",self.data[key])
                    act("预览提交")
                    button(window,"确认提交").invoke()
                finally:
                    if window.winfo_exists():window.destroy()
            window.after(10,submit)
            return widgets,act
        with patch.object(manager.console_host,"HOME",self.var.parent),patch.object(nt,"build_window",form), \
             patch.object(messagebox,"askyesno",return_value=True) as choice, \
             patch.object(messagebox,"showerror",side_effect=AssertionError):
            tree,_,_=manager.build(app,self.var)
            filters=tree.master.master.children["filters"].children
            for text in ("已提交","未重复提交"):
                filters["keyword"].insert(0,"other")
                filters["status"].current(1)
                button(app,"新建任务").invoke()
                self.assertFalse(errors)
                self.assertIn(text,choice.call_args.args[1])
                self.assertEqual(filters["keyword"].get(),"TEST-NEW")
                self.assertEqual(filters["status"].current(),0)
                self.assertEqual(tree.selection(),(tree.get_children()[0],))
                self.assertEqual(tree.set(tree.selection()[0],"id"),"TEST-NEW")
                detail=next(w for w in app.winfo_children() if isinstance(w,tk.Toplevel))
                body=next(w for w in detail.winfo_children() if isinstance(w,tk.Text))
                for expected in ("TEST-NEW · 已提交","只读输入","1. A","2. B","系统记录","check source"):
                    self.assertIn(expected,body.get("1.0","end"))
                self.assertTrue(button(detail,"核对交付").instate(["disabled"]))
                detail.destroy()
                if text=="已提交":
                    for i in range(26):
                        nt.submit(self.var,dict(self.data,task_id=f"TEST-NEW-{i}"),self.actor)
                    with sqlite3.connect(self.var/"workflow.sqlite3") as db:
                        db.execute("UPDATE tasks SET updated_at=0 WHERE task_id='TEST-NEW'")
                    db.close()
            self.assertEqual(self.query("select count(*) from workflow_events"),[(27,)])

    @unittest.skipUnless(sys.platform=="win32","Windows desktop")
    def test_window(self):
        import tkinter as tk
        from tkinter import messagebox
        app=tk.Tk()
        app.withdraw()
        self.addCleanup(app.destroy)
        with patch.object(messagebox,"showerror",side_effect=AssertionError),patch.object(messagebox,"showinfo"),patch.object(messagebox,"askyesno",return_value=True):
            widgets,act=nt.build_window(app,self.var)
            for k,box in widgets.items():
                box.delete("1.0","end")
                box.insert("1.0",self.data[k])
            act("保存草稿")
            widgets["goal"].delete("1.0","end")
            act("读取草稿")
            self.assertEqual(widgets["goal"].get("1.0","end-1c"),"check")
            for action in ("返回修改","确认提交"):
                act("预览提交")
                preview=next(w for w in app.winfo_children() if isinstance(w,tk.Toplevel))
                preview.withdraw()
                self.assertEqual(self.query("select count(*) from tasks"),[(0,)])
                next(w for w in preview.winfo_children() if w.winfo_class()=="TButton" and w.cget("text")==action).invoke()
            self.assertEqual(self.query("select count(*) from tasks"),[(1,)])
