"""Kill only a synthetic writer around the SQLite commit in an isolated install."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

import new_task as nt
import review_task as rt


def operate(var, action, key):
    if action == "submit":
        return nt.submit(var, dict(task_id=key, project="恢复测试", worker="test",
                         goal="核对", criteria="编号", deps="", next="核对",
                         constraints="", inputs=""), nt.owner())
    return rt.decide(var, rt.preview(var, key), action, "核对编号", True, "报告", "补齐编号")


def child(var, action, key, phase):
    if not (var/".synthetic-commit-test").is_file():
        raise RuntimeError("Missing disposable fixture")
    connect = sqlite3.connect

    class Writer(sqlite3.Connection):
        event = False

        def execute(self, sql, *args, **kwargs):
            result = super().execute(sql, *args, **kwargs)
            if "INSERT INTO WORKFLOW_EVENTS" in sql.upper():
                self.event = True
            return result

        def commit(self):
            if self.event and phase == "before":
                os._exit(81)
            super().commit()
            if self.event:
                os._exit(82)

    sqlite3.connect = lambda *a, **kw: connect(*a, factory=Writer, **kw)
    operate(var, action, key)
    raise AssertionError("No workflow event detected")


def run(var):
    (var/"config").mkdir(parents=True)
    (var/".synthetic-commit-test").touch(exist_ok=False)
    db = var/"workflow.sqlite3"
    flow = nt.Workflow(db)
    for action, status, kind in (("submit","submitted","submitted"),
                                 ("accept","accepted","accepted"),
                                 ("reject","blocked","result_rejected")):
        key = "TEST-" + action.upper()
        if action != "submit":
            operate(var, "submit", key)
            claim = flow.claim("test", lease_seconds=60, task_id=key)
            token = claim["claim_token"]
            flow.start(key, "test", token)
            path = "deliverables/report.txt"
            flow.write_artifact(key,"test",token,"v1",claim["package_generation"],path,key)
            flow.result(key,"test",token,dict(scope_version="v1",summary="ok",artifacts=[dict(path=path)]))

        def read():
            conn = sqlite3.connect(db)
            try:
                assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
                assert not conn.execute("PRAGMA foreign_key_check").fetchall()
                return (conn.execute("SELECT status FROM tasks WHERE task_id=?", (key,)).fetchall(),
                        conn.execute("SELECT count(*) FROM workflow_events WHERE task_id=? AND kind=?",
                                     (key,kind)).fetchone()[0])
            finally:
                conn.close()

        def snapshot():
            conn = sqlite3.connect(db)
            try:
                return list(conn.iterdump())
            finally:
                conn.close()

        baseline = snapshot()
        initial = read()
        assert initial == (([] if action=="submit" else [("result",)]),0)
        for phase, code in (("before",81),("after",82)):
            proc = subprocess.run([sys.executable,"-B","-X","utf8",str(Path(__file__).resolve()),
                                   str(var),action,key,phase],timeout=15)
            if phase=="before":
                assert snapshot()==baseline
            assert proc.returncode == code, (action, phase, proc.returncode)
            assert read() == (initial if phase=="before" else ([(status,)],1))
        if action=="submit":
            mapping = var/"config/task-projects.json"
            assert not mapping.exists()
            message = operate(var,action,key)
            assert "未重复提交" in message and "调整项目" in message
            assert not mapping.exists()
            import tkinter as tk
            from tkinter import messagebox, ttk
            from unittest.mock import patch
            if hasattr(nt,"load_projects"):
                app=tk.Tk()
                app.withdraw()
                try:
                    fields,act=nt.build_window(app,var)
                    for k,v in dict(task_id=key, project="恢复测试", worker="test",
                                    goal="核对", criteria="编号", next="核对").items():
                        fields[k].delete("1.0","end")
                        fields[k].insert("1.0",v)
                    for answer in (False,True):
                        with patch.object(messagebox,"askyesno",return_value=answer) as prompt, \
                             patch.object(messagebox,"showinfo") as info, patch.object(messagebox,"showerror") as error:
                            act("预览提交")
                            dialog=next(w for w in app.winfo_children() if isinstance(w,tk.Toplevel))
                            next(w for w in dialog.winfo_children() if isinstance(w,ttk.Button)
                                 and w.cget("text")=="确认提交").invoke()
                            error.assert_not_called()
                            info.assert_called_once()
                            prompt.assert_called_once()
                            assert prompt.call_args.kwargs["default"]=="no"
                            assert key in prompt.call_args.args[1] and "恢复测试" in prompt.call_args.args[1]
                            assert mapping.exists()==answer
                finally:
                    app.destroy()
                print("PASS: replay form declines then confirms missing project")
            else:
                nt.assign(var,key,"v1",1,"恢复测试",previous=None)
            assert json.loads(mapping.read_bytes())["bindings"][0]["project"]=="恢复测试"
        else:
            try:
                rt.preview(var,key)
            except ValueError:
                pass
            else:
                raise AssertionError("Closed result still reviewable")
        assert read() == ([(status,)],1)
        print("PASS: pre/post commit exit and reopen", action)


if __name__=="__main__":
    if len(sys.argv)==1:
        with tempfile.TemporaryDirectory() as folder:
            run(Path(folder).resolve()/"var")
    else:
        child(Path(sys.argv[1]),*sys.argv[2:])
