import sys
import tempfile
import sqlite3
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import manage_console as manager


@unittest.skipUnless(sys.platform=="win32","Windows")
class ManagementTests(unittest.TestCase):
    def test_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            home=Path(tmp).resolve()
            var=home/"var"
            (var/"config").mkdir(parents=True)
            (var/"board").mkdir()
            (var/"board/roles.json").write_text("[]")
            db=sqlite3.connect(var/"workflow.sqlite3")
            db.executescript("""
            CREATE TABLE tasks(task_id,status,worker,updated_at,scope_version,package_generation,
                acceptor,dependencies,accepted_by,accepted_at,created_at);
            INSERT INTO tasks VALUES ('T','submitted','worker',0,'v1',1,'owner','[]',NULL,NULL,0);
            CREATE TABLE workflow_events(event_seq,kind,actor,created_at,package_generation,task_id);
            """)
            db.close()
            app=manager.tk.Tk()
            self.addCleanup(app.destroy)
            app.withdraw()
            with patch.object(manager.new_task,"owner",return_value="owner"),patch.object(manager.console_host,"HOME",home),patch.object(manager.simpledialog,"askstring",return_value="项目一"),patch.object(manager.messagebox,"askyesno",return_value=True),patch.object(manager.messagebox,"showerror",side_effect=AssertionError),patch.object(manager.messagebox,"showinfo") as info:
                tree,change,perform=manager.build(app,var)
                tree.selection_set(tree.get_children()[0])
                change()
                self.assertEqual(tree.set(tree.get_children()[0],"project"),"项目一")
                perform("create")
                end=time.monotonic()+8
                while not info.called and time.monotonic()<end:
                    app.update()
                    time.sleep(.02)
                self.assertTrue(info.called)
                bundle=next((var/"backups").iterdir())
                self.assertEqual(manager.backup_local.verify(bundle)["tasks"],1)

    def test_review_routes_selected_id(self):
        app=manager.tk.Tk()
        self.addCleanup(app.destroy)
        app.withdraw()
        rows=[dict(task_id=k,project="P",worker="W",status="result") for k in ("A","B")]
        data=dict(tasks=rows,total=2,matched=2,projects={"P":2},status_counts={"result":2},list_revision="1",project_issue=None,has_more=False)
        def preview(window,var,initial_task,project):
            window.after(1,window.destroy)
        with tempfile.TemporaryDirectory() as folder, patch.object(manager.console_host,"snapshot",return_value=data), patch.object(manager.review_task,"build_window",side_effect=preview) as build, patch.object(manager.messagebox,"showerror") as error:
            tree,_,_=manager.build(app,Path(folder))
            button=next(w for f in tree.master.master.winfo_children() for w in f.winfo_children()
                        if isinstance(w,manager.ttk.Button) and w.cget("text")=="验收交付")
            picker=tree.master.master.children["filters"].children["project"]
            picker.current(1)
            picker.event_generate("<<ComboboxSelected>>")
            tree.selection_set(tree.get_children()[1])
            button.invoke()
            self.assertEqual(build.call_args.kwargs["project"],"P")
            self.assertEqual(build.call_args.kwargs["initial_task"],"B")
            self.assertFalse(app.attributes("-disabled"))
            error.assert_not_called()
            tree.selection_set(*tree.get_children())
            button.invoke()
            error.assert_called_once()
            self.assertEqual(build.call_count,1)

    def test_native_filters_and_moved_page(self):
        import json
        from contextlib import closing
        with tempfile.TemporaryDirectory() as tmp:
            home=Path(tmp).resolve()
            var=home/"var"
            (var/"config").mkdir(parents=True)
            path=var/"workflow.sqlite3"
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript("""
                CREATE TABLE tasks(task_id TEXT PRIMARY KEY,status,worker,updated_at,scope_version,package_generation);
                CREATE TABLE workflow_events(event_seq,kind,task_id);
                """)
                db.executemany("INSERT INTO tasks VALUES (?,?,?,0,'v1',1)",
                    [(f"T{i:02}", "result" if i>=25 else "submitted", "team" if i>=26 else "other") for i in range(30)])
            config=var/"config/task-projects.json"
            config.write_text(json.dumps(dict(version=1,bindings=[
                dict(task_id="T29",scope_version="v1",package_generation=1,project="全部项目")])))
            app=manager.tk.Tk()
            self.addCleanup(app.destroy)
            app.withdraw()
            with patch.object(manager.console_host,"HOME",home):
                tree,_,_=manager.build(app,var)
                panel=tree.master.master
                app.update_idletasks()
                self.assertGreaterEqual(app.minsize()[0],panel.winfo_reqwidth())
                controls=panel.children["filters"].children
                nxt=next(w for f in panel.winfo_children() for w in f.winfo_children()
                         if isinstance(w,manager.ttk.Button) and w.cget("text")=="下一页")
                def ids():
                    return [tree.set(i,"id") for i in tree.get_children()]
                self.assertEqual(len(ids()),25)
                nxt.invoke()
                self.assertEqual(ids()[0],"T25")
                controls["reset"].invoke()
                with closing(sqlite3.connect(path)) as db,db:
                    db.execute("UPDATE tasks SET updated_at=1 WHERE task_id='T29'")
                nxt.invoke()
                self.assertEqual(ids()[0],"T29")
                tree.selection_set(tree.get_children()[0])
                controls["keyword"].insert(0,"team")
                self.assertFalse(tree.selection())
                self.assertFalse(ids())
                controls["apply"].invoke()
                self.assertEqual(len(ids()),4)
                for key,value in [("status","待验收"),("project","项目 · 全部项目")]:
                    picker=controls[key]
                    picker.current(picker.cget("values").index(value))
                    picker.event_generate("<<ComboboxSelected>>")
                self.assertEqual(ids(),["T29"])
                controls["keyword"].insert(0,"unmatched")
                controls["reset"].invoke()
                self.assertEqual(controls["keyword"].get(),"")
                self.assertEqual(controls["status"].get(),"全部状态")
                self.assertEqual(controls["project"].get(),"项目 · 全部项目")
                self.assertEqual(ids(),["T29"])
                config.write_text("invalid")
                controls["apply"].invoke()
                self.assertFalse(ids())
                self.assertTrue(nxt.instate(["disabled"]))
                controls["reset"].invoke()
                self.assertFalse(ids())
                self.assertEqual(controls["project"].get(),"项目 · 全部项目")
                controls["project"].current(0)
                controls["project"].event_generate("<<ComboboxSelected>>")
                self.assertEqual(len(ids()),25)
                self.assertEqual(tree.set(tree.get_children()[0],"project"),"项目未知")

    def test_recovery_preview_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp).resolve()
            src=base/"selected-backup"
            src.mkdir()
            var=base/"var"
            app=manager.tk.Tk()
            self.addCleanup(app.destroy)
            app.withdraw()
            info=dict(created="now",tasks=2,workflow_events=3,reports=1,files=6,artifacts=1,
                      historical_artifacts=0,isolated=0,config_files=2,manifest_hash="a"*64)
            with patch.object(manager.console_host,"HOME",base), patch.object(manager.backup_local,"verify",return_value=info), patch.object(manager.backup_local,"recover") as recover, patch.object(manager.filedialog,"askdirectory",side_effect=[str(src),str(base)]), patch.object(manager.messagebox,"askyesno",return_value=False) as ask, patch.object(manager.messagebox,"showerror") as error:
                _,_,perform=manager.build(app,var)
                perform("stage")
                end=time.monotonic()+4
                while not ask.called and not error.called and time.monotonic()<end:
                    app.update()
                    time.sleep(.02)
                error.assert_not_called()
                ask.assert_called_once()
                text=ask.call_args.args[1]
                for field in (str(src),str(base/"Nai-Recovered-selected-backup"),"明文","配置文件 2","a"*12):
                    self.assertIn(field,text)
                self.assertEqual(ask.call_args.kwargs["default"],"no")
                recover.assert_not_called()
