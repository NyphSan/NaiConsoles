"""Map isolated Windows forms using Tk font scales, without changing OS DPI."""
from pathlib import Path
import tkinter as tk
from unittest.mock import patch
import sys

installed=sys.argv[1:]==["--installed"]
if installed:
    root=Path.cwd().resolve()
    import manage_console as manager
    # The isolated runtime excludes the external tests directory.
    original=sys.path[:]
    try:
        sys.path.insert(0,str(Path(__file__).resolve().parent))
        import test_new_task as fixture
    finally:
        sys.path[:]=original
    assert fixture.nt is manager.new_task
    for module in (manager,manager.new_task,manager.review_task,manager.console_host):
        assert Path(module.__file__).resolve().is_relative_to(root)
    assert Path(sys.executable).resolve().is_relative_to(root/"runtime")
    print("Installed native layout",manager.console_host.HOST_VERSION)
else:
    import test_new_task as fixture
    import manage_console as manager


def descendants(parent):
    for child in parent.winfo_children():
        yield child
        yield from descendants(child)


def clipped(window):
    bad=[]
    for w in descendants(window):
        if w.winfo_class() not in ("TButton","TCheckbutton","TCombobox","TEntry","Text","Treeview"):
            continue
        x=w.winfo_rootx()-window.winfo_rootx()
        y=w.winfo_rooty()-window.winfo_rooty()
        if ((w.winfo_class() in ("TButton","TCheckbutton") and (w.winfo_width()<w.winfo_reqwidth() or w.winfo_height()<w.winfo_reqheight())) or not w.winfo_ismapped() or x<0 or y<0 or x+w.winfo_width()>window.winfo_width()
                or y+w.winfo_height()>window.winfo_height()):
            bad.append(str(w))
    return bad


def run(scale):
    case=fixture.TestCreation()
    case.setUp()
    app=tk.Tk()
    app.withdraw()
    app.tk.call("tk","scaling",scale*96/72)
    try:
        actual=float(app.tk.call("tk","scaling"))*72/96
        assert abs(actual-scale)<0.02,(actual,scale)
        with patch.object(manager.console_host,"HOME",case.var.parent):
            manager.new_task.submit(case.var,case.data,case.actor)
            rt=manager.review_task
            def transition(action):
                rt.control(case.var,rt.control_preview(case.var,"TEST-NEW"),action,"layout test")
            for _ in range(13):
                transition("pause")
                transition("resume")
            for name,build in (("manage",manager.build),("review",manager.review_task.build_window),
                               ("create",manager.new_task.build_window)):
                win=tk.Toplevel(app)
                win.withdraw()
                result=build(win,case.var)
                win.geometry("900x480+10+10")
                win.deiconify()
                win.update()
                print(scale,name,win.winfo_width(),win.winfo_height(),clipped(win))
                assert not clipped(win)
                if name=="manage":
                    info=dict(role="测试",thread="session",remove=False,selected=["T099"],
                              tasks=[dict(task_id=f"T{i:03}",scope_version="v1",package_generation=1) for i in range(100)])
                    for confirm in (False,True):
                        checks=[]
                        def inspect():
                            dialog=next(w for w in win.winfo_children() if isinstance(w,tk.Toplevel))
                            try:
                                view=next(w for w in descendants(dialog) if isinstance(w,tk.Text))
                                content=view.get("1.0","end")
                                view.see("end")
                                dialog.update_idletasks()
                                checks.append(not clipped(dialog) and content.index("T099")<content.index("T000")
                                              and "T098" in content and view.yview()[0]>0 and view.yview()[1]==1
                                              and view.winfo_height()>150 and str(view["state"])=="disabled")
                                next(w for w in descendants(dialog) if w.winfo_class()=="TButton"
                                     and w["text"]==("确认绑定" if confirm else "取消")).invoke()
                            finally:
                                if dialog.winfo_exists():dialog.destroy()
                        win.after(150,inspect)
                        assert manager.confirm_binding(win,info)==confirm and checks==[True],checks
                    tree=result[0]
                    tree.selection_set(tree.get_children()[0])
                    def button(parent,label):
                        return next(w for w in descendants(parent)
                                    if w.winfo_class()=="TButton" and w.cget("text")==label)
                    button(win,"使用手册  F1").invoke()
                    manual=win.children["manual"]
                    manual.geometry("1x1+10+10")
                    manual.update()
                    assert manager.show_manual(win) is manual
                    assert not clipped(manual),clipped(manual)
                    search=manual.children["search"].children
                    body=manual.children["body"]
                    assert str(body["state"])=="disabled"
                    chapters=search["chapters"]
                    if installed and tuple(map(int,manager.console_host.HOST_VERSION.split(".")))>=(0,4,39):
                        for label in ("expat 2.7.3","mpdecimal 4.0.0","zlib-ng 2.2.4","zlib 1.3.1"):
                            assert "第三方声明 · "+label in chapters["values"]
                        assert "jloup@gzip.org" in body.get("1.0","end")
                    chapters.set("Windows 本机备份")
                    chapters.event_generate("<<ComboboxSelected>>")
                    manual.update()
                    assert body.yview()[0]>0
                    field=search["keyword"]
                    field.insert(0,"备份")
                    find=button(manual,"下一处")
                    find.invoke()
                    first=body.tag_ranges("hit")
                    assert body.get(*first)=="备份" and chapters.get()=="Windows 本机备份"
                    find.invoke()
                    assert body.tag_ranges("hit")!=first
                    field.delete(0,"end")
                    field.insert(0,"不存在的词-TEST")
                    find.invoke()
                    assert not body.tag_ranges("hit")
                    print(scale,"manual",manual.winfo_width(),manual.winfo_height(),clipped(manual))
                    manual.destroy()
                    button(win,"任务详情").invoke()
                    detail=next(w for w in win.winfo_children() if isinstance(w,tk.Toplevel))
                    detail.geometry("1x1+10+10")
                    detail.update()
                    print(scale,"detail minimum",detail.winfo_width(),detail.winfo_height(),clipped(detail))
                    assert not clipped(detail)
                    body=next(w for w in detail.winfo_children() if isinstance(w,tk.Text))
                    def history():
                        return body.get("1.0","end").partition("系统记录 · 最新在前\n")[2].strip().splitlines()
                    older=button(detail,"更早记录")
                    assert len(history())==25
                    older.invoke()
                    detail.update()
                    assert len(history())==27 and older.instate(["disabled"])
                    assert body.yview()[0]>0
                    body.yview_moveto(1)
                    detail.update()
                    assert body.yview()[1]==1
                    button(detail,"刷新详情").invoke()
                    transition("pause")
                    older.invoke()
                    assert not history() and "刷新详情" in body.get("1.0","end")
                    assert older.instate(["disabled"]) and button(detail,"核对交付").instate(["disabled"])
                    button(detail,"刷新详情").invoke()
                    assert len(history())==25 and "暂停领取" in history()[0]
                    assert "已暂停领取" in body.get("1.0","end") and body.yview()[0]==0
                    import sqlite3
                    from contextlib import closing
                    manager.new_task.submit(case.var,dict(case.data,task_id="SECOND",local_role=True),case.actor)
                    with closing(sqlite3.connect(case.var/"workflow.sqlite3")) as db,db:
                        db.execute("""INSERT INTO workflow_events(event_id,task_id,kind,actor,package_generation,created_at,payload)
                                      VALUES('invalid-test','TEST-NEW','execution_authorization','test',1,1,'PRIVATE-TEST')""")
                    button(detail,"刷新详情").invoke()
                    detail.update()
                    text=body.get("1.0","end")
                    assert "授权记录异常" in text and "核对工作库和备份" in text
                    assert "PRIVATE-TEST" not in text and "已暂停领取" not in text
                    assert button(detail,"核对交付").instate(["disabled"]) and not clipped(detail)
                    detail.destroy()
                    button(win,"查询").invoke()
                    win.update()
                    states={tree.set(i,"id"):tree.item(i,"values")[-1] for i in tree.get_children()}
                    assert "授权异常" in states["TEST-NEW"] and "授权异常" not in states["SECOND"]
                    from tkinter import ttk as themed
                    font=themed.Style(tree).lookup("Treeview","font") or "TkDefaultFont"
                    needed=tree.tk.call("font","measure",font,states["TEST-NEW"])+8
                    assert tree.column("status","width")>=needed,(scale,needed,tree.column("status","width"))
                    print(scale,"PASS: isolated authorization warning",needed,tree.column("status","width"))
                    if hasattr(rt,"delivery_preview"):
                        tree.selection_set(next(i for i in tree.get_children() if tree.set(i,"id")=="SECOND"))
                        button(win,"任务详情").invoke()
                        detail=next(w for w in win.winfo_children() if isinstance(w,tk.Toplevel))
                        detail.geometry("1x1+10+10")
                        detail.update()
                        assert not clipped(detail),clipped(detail)
                        button(detail,"提交文本").invoke()
                        editor=detail.children["delivery"]
                        editor.geometry("1x1+10+10")
                        editor.update()
                        print(scale,"delivery minimum",editor.winfo_width(),editor.winfo_height(),clipped(editor))
                        assert not clipped(editor),clipped(editor)
                        button(editor,"取消").invoke()
                        detail.destroy()
                if name=="create":
                    win.geometry("1x1")
                    win.update()
                    print("minimum",win.winfo_width(),win.winfo_height(),clipped(win))
                    assert not clipped(win)
                if name=="create":
                    fields,act=result
                    for k,w in fields.items():
                        w.delete("1.0","end")
                        w.insert("1.0",case.data[k])
                    fields["goal"].insert("end","\nmore"*35)
                    fields["goal"].yview_moveto(1)
                    win.update()
                    assert fields["goal"].yview()[1]==1
                    act("预览提交")
                    preview=next(w for w in win.winfo_children() if isinstance(w,tk.Toplevel))
                    preview.geometry("800x400+20+20")
                    preview.update()
                    print(scale,"preview",clipped(preview))
                    assert not clipped(preview)
                    body=next(w for w in preview.winfo_children() if isinstance(w,tk.Text))
                    assert body.yview()[1]<1
                    body.yview_moveto(1)
                    preview.update()
                    assert body.yview()[1]==1
                    preview.destroy()
                win.destroy()
    finally:
        app.destroy()
        case.doCleanups()


if __name__=="__main__":
    for scale in (1,1.25,1.5,2):
        run(scale)

