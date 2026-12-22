"""Run with the installed interpreter on a disposable copy of the upgrade fixture."""
from pathlib import Path
import json
import shutil
import tempfile
import tkinter as tk
from tkinter import ttk, messagebox
import manage_console as m
import new_task as nt


def widgets(parent):
    for child in parent.winfo_children():
        yield child
        yield from widgets(child)


def button(parent,label):
    return next(w for w in widgets(parent) if isinstance(w,ttk.Button) and w.cget("text")==label)


with tempfile.TemporaryDirectory() as tmp:
    root=Path(tmp).resolve()
    var=shutil.copytree(Path.cwd()/"var",root/"var")
    m.console_host.HOME=root
    flow=nt.Workflow(var/"workflow.sqlite3")
    for key in ("QA-RELEASE-2026-DECEMBER-0001","QA-RELEASE-2026-DECEMBER-0002"):
        nt.submit(var,dict(task_id=key,project="升级验证",worker="test",goal="交付文本",
                  criteria="包含编号\n包含证据",deps="",next="核对",constraints="",inputs=""),nt.owner())
        claim=flow.claim("test",lease_seconds=60,task_id=key)
        token=claim["claim_token"]
        flow.start(key,"test",token)
        path="deliverables/report.txt"
        flow.write_artifact(key,"test",token,"v1",claim["package_generation"],path,"evidence-"+key)
        flow.result(key,"test",token,{"scope_version":"v1","summary":"ok","artifacts":[{"path":path}]})
    app=tk.Tk()
    app.withdraw()
    errors=[]
    app.report_callback_exception=lambda kind,value,tb:errors.append(str(value))
    messagebox.showerror=lambda *args,**kw:errors.append(args)
    messagebox.showinfo=lambda *args,**kw:None
    tree,_,_=m.build(app,var)
    filters=tree.master.master.children["filters"].children
    project=filters["project"]
    project.current(project.cget("values").index("项目 · 升级验证"))
    filters["keyword"].insert(0,"QA-")
    button(app,"查询").invoke()
    assert len(tree.get_children())==2
    from contextlib import closing
    with closing(m.review_task.connect(var)) as db:
        order=[r[0] for r in db.execute("SELECT task_id FROM tasks WHERE status='result' ORDER BY updated_at DESC,task_id")]
    other,target=order
    tree.selection_set(next(i for i in tree.get_children() if tree.set(i,"id")==target))
    app.update()
    selection=tree.selection()
    app.deiconify()
    app.update()
    tree.focus_force()
    app.update()
    identity=tree.master.master.children["identity"].children["task_id"]
    tree.event_generate("<Control-i>")
    app.update()
    assert app.focus_get()==identity and identity.instate(["readonly"])
    assert identity.get()==target and identity.index("sel.first")==0 and identity.index("sel.last")==len(target)
    tree.selection_set(*tree.get_children())
    app.update()
    assert not identity.get() and not identity.selection_present()
    tree.selection_set(*selection)
    tree.focus_force()
    app.update()
    assert identity.get()==target
    print("PASS: long IDs with shared prefix, keyboard selection and multi-selection reset")
    tree.event_generate("<F1>")
    app.update()
    manual=app.children["manual"]
    assert m.console_host.HOST_VERSION in manual.title()
    body=manual.children["body"]
    entry=manual.children["search"].children["keyword"]
    body.focus_force()
    body.event_generate("<Control-f>")
    app.update()
    assert manual.focus_get()==entry
    entry.insert(0,"备份后隔离恢复")
    entry.event_generate("<Return>")
    app.update()
    assert body.get(*body.tag_ranges("hit"))=="备份后隔离恢复"
    chapters=manual.children["search"].children["chapters"]
    for title,relative in (("Python 与 Windows 运行库","runtime/LICENSE.txt"),
                           ("jKanban","web-board/vendor/LICENSE-jkanban"),
                           ("Dragula 与依赖","web-board/vendor/LICENSE-dragula")):
        chapters.current(chapters.cget("values").index("第三方声明 · "+title))
        chapters.event_generate("<<ComboboxSelected>>")
        app.update()
        assert body.get("searchStart","end").split("\n",1)[1].startswith(Path(relative).read_text(encoding="utf-8-sig"))
    entry.delete(0,"end")
    entry.insert(0,"Additional Conditions for this Windows binary build")
    entry.event_generate("<Return>")
    app.update()
    assert body.get(*body.tag_ranges("hit"))==entry.get() and chapters.get().endswith("Windows 运行库")
    print("PASS: installed offline notices and Windows terms lookup")
    entry.event_generate("<Escape>")
    app.update()
    assert "manual" not in app.children and not errors,errors
    assert tree.selection()==selection and filters["keyword"].get()=="QA-" and project.get()=="项目 · 升级验证"
    app.withdraw()
    print("PASS: installed manual F1, Ctrl+F, Return and Escape preserve filtered selection")
    def accept(move=False):
        window=next(w for w in app.winfo_children() if isinstance(w,tk.Toplevel))
        try:
            preview=next(w for w in widgets(window) if isinstance(w,tk.Text))
            body=preview.get("1.0","end")
            assert "evidence-"+target in body and "evidence-"+other not in body
            refs=preview.winfo_children()
            assert len(refs)==2
            for entry in refs:entry.insert(0,"1")
            next(w for w in widgets(window) if type(w)==ttk.Entry and w.master!=preview).insert(0,"已核对编号")
            next(w for w in widgets(window) if isinstance(w,ttk.Checkbutton)).invoke()
            def confirm(title,text,**kw):
                assert target in text and other not in text and "项目 升级验证" in text
                if move:
                    nt.assign(var,target,"v1",1,"临时项目",previous="升级验证")
                return True
            messagebox.askyesno=confirm
            button(window,"接受交付").invoke()
        finally:
            if window.winfo_exists():
                window.destroy()
    before=m.task_record(var,target)["history_head"]
    app.after(100,accept,True)
    button(app,"验收交付").invoke()
    assert len(errors)==1 and "任务所属项目已变化" in str(errors[0]),errors
    errors.clear()
    unchanged=m.task_record(var,target)
    assert unchanged["status"]=="result" and unchanged["history_head"]==before
    assert unchanged["project"]=="临时项目"
    nt.assign(var,target,"v1",1,"升级验证",previous="临时项目")
    button(app,"查询").invoke()
    tree.selection_set(next(i for i in tree.get_children() if tree.set(i,"id")==target))
    app.update()
    print("PASS: installed review refuses project change during confirmation without appending history")
    button(app,"任务详情").invoke()
    detail=next(w for w in app.winfo_children() if isinstance(w,tk.Toplevel))
    summary=next(w for w in widgets(detail) if isinstance(w,tk.Text)).get("1.0","end")
    assert target in summary and "包含编号" in summary and other not in summary
    registry=var/"config/task-projects.json"
    original=registry.read_bytes()
    config=json.loads(original)
    next(row for row in config["bindings"] if row["task_id"]==target)["project"]="改绑项目"
    registry.write_text(json.dumps(config),encoding="utf8")
    button(detail,"刷新详情").invoke()
    body=next(w for w in widgets(detail) if isinstance(w,tk.Text))
    assert "包含编号" not in body.get("1.0","end") and button(detail,"核对交付").instate(["disabled"])
    assert m.console_host.snapshot(project="改绑项目",task_id=target)["detail"]["task_id"]==target
    registry.write_bytes(original)
    button(detail,"刷新详情").invoke()
    assert "包含编号" in body.get("1.0","end") and not button(detail,"核对交付").instate(["disabled"])
    print("PASS: installed project change clears stale detail and disables review until restored")
    tree.selection_set(next(i for i in tree.get_children() if tree.set(i,"id")==other))
    app.update()
    app.after(100,accept)
    button(detail,"核对交付").invoke()
    assert not errors,errors
    statuses={tree.set(i,"id"):tree.set(i,"status") for i in tree.get_children()}
    assert statuses=={target:"已验收",other:"待验收"},statuses
    assert m.task_record(var,target)["checked_files"]==[["deliverables/report.txt"]]*2
    assert m.console_host.snapshot(task_id="UPGRADE")["detail"]["status"]=="submitted"
    # Exercise the installed buttons only on the disposable copy.
    key="UPGRADE"
    m.simpledialog.askstring=lambda *args,**kwargs:"隔离确认测试"
    import sqlite3
    with closing(sqlite3.connect(var/"workflow.sqlite3")) as db:
        with db:
            db.execute("update tasks set status='running' where task_id='UPGRADE'")
        assert m.backup_local.isolate_snapshot(db)==1
    for label,enabled,status in (("收回并暂停",False,"submitted"),("恢复领取",True,"submitted"),("暂停领取",False,"submitted"),("恢复领取",True,"submitted"),
                                 ("撤销任务",False,"cancelled")):
        button(app,"清除").invoke()
        assert project.get()=="项目 · 升级验证"
        tree.selection_set(next(i for i in tree.get_children() if tree.set(i,"id")==key))
        app.update()
        before=m.review_task.control_preview(var,key)
        def move_during_confirmation(title,text,**kwargs):
            assert title==label and "项目 升级验证" in text and key in text
            nt.assign(var,key,"v1",1,"临时项目",previous="升级验证")
            return True
        messagebox.askyesno=move_during_confirmation
        button(app,label).invoke()
        assert len(errors)==1 and "任务所属项目已变化" in str(errors[0]),errors
        errors.clear()
        assert m.review_task.control_preview(var,key)==before
        nt.assign(var,key,"v1",1,"升级验证",previous="临时项目")
        messagebox.askyesno=lambda *args,**kwargs:True
        button(app,label).invoke()
        assert not errors,errors
        after=m.review_task.control_preview(var,key)
        assert after["status"]==status and after["seq"]>before["seq"],after
        if status!="cancelled":
            assert after["enabled"]==enabled
    print("PASS: installed pause, resume and cancel reject moved task, succeed on reconfirmation")
    key="STALE-CLAIM"
    nt.submit(var,dict(task_id=key,project="升级验证",worker="test",goal="过期领取",
              criteria="检查",deps="",next="核对",constraints="",inputs=""),nt.owner())
    flow.claim("test",task_id=key)
    with closing(sqlite3.connect(var/"workflow.sqlite3")) as db:
        with db:
            db.execute("update tasks set lease_until=1 where task_id=?",(key,))
        button(app,"清除").invoke()
        item=next(i for i in tree.get_children() if tree.set(i,"id")==key)
        assert tree.set(item,"status").startswith("待恢复")
        tree.selection_set(item)
        app.update()
        assert db.execute("select status from tasks where task_id=?",(key,)).fetchone()==("claimed",)
        button(app,"收回并暂停").invoke()
        app.update()
        assert not errors,errors
        assert db.execute("select status,claim_token,lease_until from tasks where task_id=?",(key,)).fetchone()==("submitted",None,None)
        assert not flow._is_ready(key)
    print("PASS: installed expired claim stays read-only until manual recovery with pause")
    # The independent ReviewTask window must reject changes after it opens.
    for stale in (True,False):
        dialog=tk.Toplevel(app)
        fields,checked,yes,no=m.review_task.build_window(dialog,var,initial_task=other)
        preview=next(w for w in widgets(dialog) if isinstance(w,tk.Text))
        if stale:
            assert yes.instate(["!disabled"]) and no.instate(["!disabled"])
            with closing(sqlite3.connect(var/"workflow.sqlite3")) as db,db:
                db.execute("""INSERT INTO workflow_events(event_id,task_id,kind,actor,package_generation,created_at,payload)
                              VALUES('invalid-auth',?,'execution_authorization','test',1,1,'PRIVATE')""",(other,))
            for ref in preview.winfo_children():ref.insert(0,"1")
            fields[0].insert(0,"已核对")
            checked.set(True)
            messagebox.askyesno=lambda *args,**kwargs:True
            yes.invoke()
            assert len(errors)==1 and "授权记录异常" in str(errors[0]),errors
            errors.clear()
        else:
            assert yes.instate(["disabled"]) and no.instate(["disabled"])
            text=preview.get("1.0","end")
            assert "授权记录异常" in text and "PRIVATE" not in text and "evidence-" not in text
        dialog.destroy()
        assert m.task_record(var,other)["status"]=="result"
    print("PASS: standalone review blocks damaged authorization before preview and during commit")
    app.destroy()
    print("PASS: installed management filter, detail and exact delivery acceptance after selection change")
