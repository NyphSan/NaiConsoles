"""Trusted local actions for the Windows desktop."""
import sys
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import tkinter as tk
from tkinter import ttk, messagebox, filedialog, simpledialog

import new_task
import review_task
import backup_local
import console_host
import task_project
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"plugins/control-console"))


def binding_summary(info):
    if info["remove"]:
        return removal_summary(info)
    selected=set(info["selected"])
    tasks=info["tasks"]
    lines=[f'{info["role"]} · {info["thread"]} · 共 {len(tasks)} 项',
           "仅允许整份报告导入，不启动任务。"]
    for chosen,label in ((True,"本次绑定或更新"),(False,"保留原绑定")):
        group=[t for t in tasks if (t["task_id"] in selected)==chosen]
        lines.append(f"\n{label} {len(group)} 项")
        lines.extend(f'{t["task_id"]} · {t["scope_version"]} · 第 {t["package_generation"]} 版' for t in group)
    return "\n".join(lines)


def confirm_binding(parent,info):
    import tkinter as tk
    from tkinter import ttk,simpledialog

    class Confirmation(simpledialog.Dialog):
        def body(self,master):
            self.geometry(f"{min(720,self.winfo_screenwidth()-60)}x{min(460,self.winfo_screenheight()-120)}")
            master.pack_configure(fill="both",expand=True)
            actions=ttk.Frame(master)
            actions.pack(side="bottom",fill="x",pady=6)
            label="确认解除" if info["remove"] else "确认绑定"
            ttk.Button(actions,text=label,command=self.ok).pack(side="right")
            self.cancel_button=ttk.Button(actions,text="取消",command=self.cancel)
            self.cancel_button.pack(side="right",padx=8)
            self.bind("<Escape>",self.cancel)
            bar=ttk.Scrollbar(master)
            bar.pack(side="right",fill="y")
            view=tk.Text(master,wrap="word",font="TkDefaultFont",padx=10,pady=8,
                         width=1,height=1,yscrollcommand=bar.set)
            bar.configure(command=view.yview)
            view.insert("1.0",binding_summary(info))
            view.configure(state="disabled")
            view.pack(fill="both",expand=True)
            return self.cancel_button

        def buttonbox(self):
            pass

        def apply(self):
            self.result=True

    return bool(Confirmation(parent,"确认岗位范围").result)


def removal_summary(info):
    lines=[f'{info["role"]} · {info["thread"]}',"解除以下任务的绑定，保留历史报告。"]
    for item in info["removed"]:
        binding=item["binding"]
        current=item["current"]
        line=f'{binding["task_id"]} · 已绑定 {binding["scope_version"]} 第 {binding["package_generation"]} 版'
        if not current:
            line+=" · 原任务已不存在"
        elif current[2:4]!=(binding["scope_version"],binding["package_generation"]):
            line+=f" · 当前 {current[2]} 第 {current[3]} 版"
        lines.append(line)
    return "\n".join(lines)


def bind_report_role(var,keys,role,thread,confirmed=None,*,remove=False):
    """Register a local report scope without creating a publisher or dispatch binding."""
    import hashlib
    import json
    import os
    import sqlite3
    import tempfile
    from board_sync import _read_bindings
    import progress_store as store
    role,thread=role.strip(),thread.strip()
    if (not role or not thread or len(role)>120 or len(thread)>128 or ":" in thread
            or not (role+thread).isprintable() or not 1<=len(keys)<=100):
        raise ValueError("请选 1 至 100 个任务并填写岗位和会话 ID，会话 ID 不得含冒号")
    roles=var/"board/roles.json"
    bindings=var/"config/board-bindings.json"
    database=var/"workflow.sqlite3"
    for path in (roles,bindings,database):
        if path.resolve()!=path or path.is_symlink() or not path.is_file():
            raise ValueError("请先初始化本机配置，并使用原始路径")
    actor=new_task.owner()
    db=sqlite3.connect(database.as_uri()+"?mode=rw",uri=True,timeout=3)
    try:
        db.execute("BEGIN" if confirmed is None else "BEGIN IMMEDIATE")
        raw=roles.read_bytes()
        rows=json.loads(raw.decode("utf-8-sig"))
        store.load_roles(roles)
        if any(b["thread_id"]==thread for b in _read_bindings(bindings)):
            raise ValueError("此会话已有发布绑定，不能通过本机导入设置修改")
        matched=[r for r in rows if r["thread_id"]==thread]
        if matched:
            if len(matched)!=1 or matched[0]["role"]!=role or matched[0].get("desktop_owner")!=actor:
                raise ValueError("会话已登记给其他岗位或不归当前用户管理")
            target=matched[0]
        else:
            target=dict(role=role,thread_id=thread,desktop_owner=actor,desktop_tasks=[])
            rows.append(target)
        prior={t["task_id"]:t for t in target["desktop_tasks"]}
        if remove and not set(keys).issubset(prior):
            raise ValueError("所选任务不在此岗位的本机绑定范围内")
        if len(prior)!=len(target["desktop_tasks"]) or len(set(keys)|set(prior))>100:
            raise ValueError("岗位任务重复或超过 100 项")
        tasks=[]
        removed=[]
        for key in sorted(set(keys)|set(prior)):
            row=db.execute("select worker,acceptor,scope_version,package_generation,status from tasks where task_id=?",(key,)).fetchone()
            if key in prior and prior[key].get("acceptor")!=actor:
                raise ValueError("已有任务不归当前验收人管理")
            if remove and key in keys:
                if row and row[1]!=actor:
                    raise ValueError("验收人已改变")
                removed.append(dict(binding=prior[key],current=tuple(row) if row else None))
                continue
            if key in prior and key not in keys:
                tasks.append(prior[key])
                continue
            if not row or row[1]!=actor or row[4]=="cancelled":
                raise ValueError("仅指定验收人可绑定未撤销的任务")
            tasks.append(dict(task_id=key,worker=row[0],acceptor=actor,scope_version=row[2],package_generation=row[3]))
        preview=dict(role=role,thread=thread,tasks=tasks,removed=removed,remove=remove,selected=sorted(keys),actor=actor,prior=hashlib.sha256(raw).hexdigest())
        if confirmed is None:
            return preview
        if confirmed!=preview:
            raise ValueError("配置、任务范围或状态已变化，请重新确认")
        retired=set(target.get("desktop_retired",[]))
        target["desktop_retired"]=sorted(retired.union(keys) if remove else retired.difference(keys))
        target["desktop_tasks"]=tasks
        with tempfile.TemporaryDirectory(dir=roles.parent) as tmp:
            candidate=Path(tmp)/"roles.json"
            candidate.write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding="utf-8")
            store.load_roles(candidate)
            if roles.read_bytes()!=raw:
                raise ValueError("岗位配置已被修改")
            os.replace(candidate,roles)
        return preview
    finally:
        db.close()


def import_report(var,path,confirmed=None):
    """Preview or commit an explicitly bound, complete desktop self-report."""
    import hashlib
    import json
    import sqlite3
    import progress_store as store
    from board_sync import _read_bindings
    if var/"board"!=store.VAR_ROOT or var.resolve()!=var:
        raise ValueError("岗位目录与工作库不匹配")
    bindings=var/"config/board-bindings.json"
    database=var/"workflow.sqlite3"
    for file in (database,bindings,store.CONFIG_PATH,store.STATE_PATH,store.REPORTS_ROOT,store.LOCK_PATH,path):
        if file.resolve()!=file or file.is_symlink():
            raise ValueError("请使用本机原始路径")
    if not path.is_file() or path.suffix.lower()!=".json":
        raise ValueError("请选择 JSON 报告文件")
    with path.open("rb") as stream:
        raw=stream.read(store.MAX_PAYLOAD_BYTES+1)
    if len(raw)>store.MAX_PAYLOAD_BYTES:
        raise ValueError("报告超过 2 MiB")
    payload=json.loads(raw.decode("utf-8-sig"))
    report=store.normalize_report(payload,len(raw))
    if report.get("source_class")=="board_review" or not report["tasks"]:
        raise ValueError("仅支持含任务的岗位自报")
    role,thread=report["role"],report["thread_id"]
    registered=[r["role"] for r in store.load_roles() if r["thread_id"]==thread]
    if registered!=[role] or ":" in thread:
        raise ValueError("岗位与会话未唯一登记")
    file=store._report_path(report["report_id"])
    if file.resolve()!=file or file.is_symlink():
        raise ValueError("归档路径异常")
    matches=[b for b in _read_bindings(bindings) if (b["role"],b["thread_id"])==(role,thread)]
    registry=json.loads(store.CONFIG_PATH.read_text(encoding="utf-8-sig"))
    local=next(r for r in registry if r["thread_id"]==thread)
    actor=new_task.owner()
    if "desktop_tasks" in local:
        if matches or local.get("desktop_owner")!=actor:
            raise ValueError("本机岗位归属或发布配置冲突")
        tasks=local["desktop_tasks"]
    elif len(matches)==1:
        tasks=matches[0]["tasks"]
    else:
        raise ValueError("请先选择任务并点击绑定岗位")
    allowed={t["task_id"]:t for t in tasks}
    if set(allowed)!={t["id"] for t in report["tasks"]}:
        raise ValueError("报告必须完整覆盖且仅包含该岗位绑定的任务")
    db=sqlite3.connect(database.as_uri()+"?mode=rw",uri=True,timeout=3)
    try:
        db.execute("BEGIN" if confirmed is None else "BEGIN IMMEDIATE")
        if json.loads(store.CONFIG_PATH.read_text(encoding="utf-8-sig"))!=registry:
            raise ValueError("岗位配置已变更，请重试")
        revisions=[]
        for t in report["tasks"]:
            key=t["id"]
            row=db.execute("select worker,acceptor,scope_version,package_generation,status from tasks where task_id=?",(key,)).fetchone()
            if not row or row[:2]!=(allowed[key]["worker"],allowed[key]["acceptor"]) or row[1]!=actor:
                raise ValueError("任务绑定失效或当前用户不是指定验收人")
            if (type(t.get("package_generation")) is not int or row[2:4]!=(t.get("scope_version"),t["package_generation"])
                    or row[4]=="cancelled"):
                raise ValueError("任务已撤销或报告范围版本不匹配")
            if "desktop_tasks" in local and row[2:4]!=(allowed[key]["scope_version"],allowed[key]["package_generation"]):
                raise ValueError("任务版本已改变，请重新绑定岗位")
            if t["acceptance"]["state"] not in ("未知","未验收"):
                raise ValueError("岗位自报不得替代验收决定")
            revisions.append([key,*row])
        preview=dict(actor=actor,role=role,thread=thread,retired=local.get("desktop_retired",[]) if "desktop_tasks" in local else [],report_id=report["report_id"],
                     reported_at=report["reported_at"],tasks=revisions,sha256=hashlib.sha256(raw).hexdigest())
        if confirmed is None:
            return preview
        if confirmed!=preview:
            raise ValueError("报告、用户或任务已变化，请重新预览")
        return store.submit_report(payload,len(raw),desktop_audit=dict(preview,outcome="imported"))
    finally:
        db.close()


def task_record(var,key,before=0,*,project=""):
    """Local-only view. Keep task instructions out of the browser snapshot."""
    from contextlib import closing
    with closing(review_task.connect(var)) as db:
        issue=console_host.project_view(db,var,require_mapping=bool(project))
        detail=console_host.task_detail(db,key,before,project)
        if not detail:
            raise ValueError("找不到这条任务，请刷新列表")
        if issue:detail["project"]="关联未核实"
        try:
            detail["execution_enabled"]=new_task.Workflow._execution_decision(db,key)[0]
        except review_task.ContractError:
            detail.update(execution_enabled=False,authorization_issue=True,can_review=False,
                          notice="授权记录异常，请核对工作库和备份")
            return detail
        actor=new_task.owner()
        detail["can_review"]=False
        if detail["acceptor"]!=actor:
            detail["notice"]="仅指定验收人可以查看本机任务包"
            return detail
        row=db.execute("SELECT * FROM tasks WHERE task_id=?",(key,)).fetchone()
        try:
            _,fields,spec,bound=review_task.verified_package(var,db,row,actor)
            detail.update(goal=spec["goal"],constraints=fields["constraints"],criteria=spec["acceptance"],
                          local_role=fields.get("local_role") is True,
                          bound=bound,next_action=spec["next_action"],can_review=row["status"]=="result")
        except (OSError,ValueError,RuntimeError,KeyError,TypeError,review_task.ContractError):
            detail["notice"]="无法核实本机任务包，请核对原件、版本及来源"
            return detail
        generation=row["package_generation"]
        if row["status"]=="accepted":
            import json
            receipt=db.execute("""SELECT actor,payload FROM workflow_events WHERE task_id=? AND package_generation=?
                AND kind='accepted' ORDER BY event_seq DESC LIMIT 1""",(key,generation)).fetchone()
            try:
                decision=row["acceptance_decision"]
                if not receipt or row["accepted_by"]!=actor or receipt["actor"]!=actor:
                    raise ValueError
                payload=json.loads(receipt["payload"])
                if not isinstance(decision,str) or not decision.strip() or payload["decision"]!=decision:
                    raise ValueError
                detail["checked_files"]=review_task.accepted_evidence(row,payload,detail["criteria"])
            except (KeyError,TypeError,ValueError):
                detail["next_action"]="验收记录无法核实，请核对交付版本"
            else:
                detail.update(acceptance_decision=decision,next_action="已完成验收，无需重复操作")
        elif row["status"]=="cancelled":
            detail["next_action"]="已撤销，保留历史记录"
        elif row["status"]=="result":
            detail["next_action"]="点击「核对交付」，检查本轮原件和验收标准"
        elif detail["status"]=="recovery_required":
            detail["next_action"]="核对上次执行记录和已有产物，确认旧执行已停止后点击「收回并暂停」"
        elif row["status"]=="blocked":
            latest=db.execute("""SELECT kind FROM workflow_events WHERE task_id=? AND package_generation=?
                AND kind IN ('blocked','result_rejected','result') ORDER BY event_seq DESC LIMIT 1""",
                (key,generation)).fetchone()
            if latest and latest["kind"]=="result_rejected":
                result=db.execute("""SELECT event_id FROM workflow_events WHERE task_id=? AND package_generation=?
                    AND kind='result' ORDER BY event_seq DESC LIMIT 1""",(key,generation)).fetchone()
                try:
                    feedback=review_task.rejection(db,key,generation,actor)
                    if (not result or feedback["result_event_id"]!=result["event_id"] or
                            not all(isinstance(feedback[k],str) and feedback[k].strip()
                                    for k in ("reason","evidence","next_action"))):
                        raise ValueError
                except (KeyError,TypeError,ValueError):
                    detail["next_action"]="退回记录无法核实，请核对交付版本"
                else:
                    detail.update(return_reason=feedback["reason"],return_evidence=feedback["evidence"],
                                  next_action=feedback["next_action"])
            else:
                detail["next_action"]="请先核对阻塞记录和依赖状态"
        return detail


def show_delivery(parent,var,expected,done):
    """A local role is a declaration on a trusted desktop, never an authenticated account."""
    win=tk.Toplevel(parent,name="delivery")
    win.title("本机文本交付 · "+expected["task"])
    win.transient(parent)
    ui=ttk.Frame(win,padding=16)
    ui.pack(fill="both",expand=True)
    ui.columnconfigure(0,weight=1)
    ui.rowconfigure(4,weight=1)
    title=ttk.Label(ui,text=f'{expected["task"]}  ·  {expected["scope"]}',
                    font=("Microsoft YaHei UI",12,"bold"),wraplength=520)
    title.grid(row=0,sticky="w")
    notice=ttk.Label(ui,text="身份自报，仅限受信任的本机角色。提交后仍须由验收人核对。",wraplength=520)
    notice.grid(row=1,sticky="w",pady=(4,12))
    def wrap(event):
        for field in (title,notice):field.configure(wraplength=max(240,event.width-56))
    ui.bind("<Configure>",wrap)
    line=ttk.Frame(ui)
    line.grid(row=2,sticky="ew")
    ttk.Label(line,text="负责人角色名").pack(side="left")
    worker=ttk.Entry(line,name="worker")
    worker.pack(side="left",fill="x",expand=True,padx=(10,0))
    ttk.Label(ui,text="交付正文  ·  UTF-8 纯文本，最多 512 KiB").grid(row=3,sticky="w",pady=(12,4))
    body=tk.Text(ui,name="content",width=68,height=14,wrap="word",undo=True,padx=8,pady=8)
    body.grid(row=4,sticky="nsew")
    scroll=ttk.Scrollbar(ui,command=body.yview)
    scroll.grid(row=4,column=1,sticky="ns")
    body.configure(yscrollcommand=scroll.set)
    bar=ttk.Frame(ui)
    bar.grid(row=5,sticky="ew",pady=(12,0))
    def close(*_):
        if not (worker.get() or body.get("1.0","end-1c")) or messagebox.askyesno(
                "放弃交付？","关闭后将丢失尚未提交的正文。确认关闭？",default="no",parent=win):
            win.destroy()
    def send():
        name=worker.get().strip()
        text=body.get("1.0","end-1c")
        try:
            review_task.check_text_delivery(expected,name,text)
            prompt=(f'{expected["task"]} · {expected["scope"]}\n负责人角色 {name}（身份自报）\n'
                    f'{len(text.encode("utf-8"))} 字节 · {expected["bound"]}/submission.txt\n\n'
                    '确认按当前正文提交？提交后需退回才能补交。')
            if not messagebox.askyesno("确认提交交付",prompt,default="no",parent=win):return
            event=review_task.deliver(var,expected,name,text)
        except Exception as exc:
            messagebox.showerror("请核对交付状态，未自动重试",str(exc),parent=win)
            return
        win.destroy()
        done()
        messagebox.showinfo("交付已回读","待验收 · "+expected["task"]+"\n事件 "+event,parent=parent)
    ttk.Button(bar,text="提交交付",command=send).pack(side="right")
    ttk.Button(bar,text="取消",command=close).pack(side="right",padx=8)
    win.bind("<Escape>",close)
    win.protocol("WM_DELETE_WINDOW",close)
    win.minsize(max(440,line.winfo_reqwidth()+40),310)
    win.grab_set()
    worker.focus_set()
    return win


def show_manual(app):
    existing=app.children.get("manual")
    if existing is not None:
        existing.deiconify()
        existing.lift()
        existing.children["search"].children["keyword"].focus_set()
        return existing
    path=Path(__file__).resolve().parents[1]/"docs"/"desktop.md"
    try:
        lines=path.read_text(encoding="utf-8-sig").splitlines()
        if not lines or not lines[0].startswith("# "):
            raise ValueError
    except (OSError,UnicodeError,ValueError):
        messagebox.showerror("无法打开使用手册","请检查安装目录中的 docs/desktop.md 是否完整。",parent=app)
        return
    win=tk.Toplevel(app,name="manual")
    win.title(lines[0][2:]+" · 使用手册")
    win.transient(app)
    win.geometry(f"{min(760,win.winfo_screenwidth()-60)}x{min(600,win.winfo_screenheight()-120)}")
    top=ttk.Frame(win,name="search",padding=10)
    top.pack(fill="x")
    top.columnconfigure(1,weight=1)
    ttk.Label(top,text="章节").grid(row=0,column=0)
    chapters=ttk.Combobox(top,name="chapters",state="readonly",width=16)
    chapters.grid(row=0,column=1,columnspan=3,sticky="ew",padx=6)
    ttk.Label(top,text="查找").grid(row=1,column=0)
    entry=ttk.Entry(top,name="keyword",width=10)
    entry.grid(row=1,column=1,sticky="ew",padx=6,pady=6)
    result=ttk.Label(top,width=10,anchor="center")
    result.grid(row=1,column=3)
    bar=ttk.Scrollbar(win)
    bar.pack(side="right",fill="y")
    body=tk.Text(win,name="body",width=1,height=1,wrap="char",font="TkDefaultFont",
                 padx=14,pady=8,spacing2=4,yscrollcommand=bar.set)
    body.pack(fill="both",expand=True)
    bar.configure(command=body.yview)
    body.tag_configure("title",font=("Microsoft YaHei UI",13,"bold"),spacing1=8,spacing3=4)
    body.tag_configure("hit",background="#ffe293",foreground="#161616")
    sections={}
    for line in lines[1:]:
        if line.startswith(("## ","### ")):
            title=line.split(" ",1)[1]
            sections[title]=body.index("end-1c")
            body.insert("end",title+"\n","title")
        else:
            body.insert("end",line+"\n")
    from windows_setup import safe
    root=path.parents[1]
    notices=[("jKanban","web-board/vendor/LICENSE-jkanban"),
             ("Dragula 与依赖","web-board/vendor/LICENSE-dragula")]
    if (root/"runtime").exists():
        notices.insert(0,("Python 与 Windows 运行库","runtime/LICENSE.txt"))
    for label,relative in notices:
        title="第三方声明 · "+label
        sections[title]=body.index("end-1c")
        body.insert("end",title+"\n","title")
        try:
            notice=safe(root,relative).read_text(encoding="utf-8-sig")
            if not notice.strip():
                raise ValueError
        except (OSError,ValueError,RuntimeError):
            notice="无法读取声明，请核对安装文件 "+relative
        body.insert("end",notice+"\n\n")
    body.configure(state="disabled")
    chapters.configure(values=list(sections))
    def jump(_):
        body.mark_set("searchStart",sections[chapters.get()])
        body.tag_remove("hit","1.0","end")
        result.configure(text="")
        body.yview(sections[chapters.get()])
    body.mark_set("searchStart","1.0")
    chapters.bind("<<ComboboxSelected>>",jump)
    def find(_=None):
        word=entry.get().strip()
        old=body.tag_ranges("hit")
        start=old[-1] if old and body.get(*old).casefold()==word.casefold() else "searchStart"
        body.tag_remove("hit","1.0","end")
        result.configure(text="")
        if not word:return
        size=tk.IntVar(master=win)
        index=body.search(word,start,nocase=True,count=size)
        if not index:
            result.configure(text="未找到")
            return
        body.tag_add("hit",index,f"{index}+{size.get()}c")
        body.see(index)
        for name,pos in reversed(list(sections.items())):
            if body.compare(index,">=",pos):
                chapters.set(name)
                break
    ttk.Button(top,text="下一处",command=find).grid(row=1,column=2)
    entry.bind("<Return>",find)
    win.bind("<Control-f>",lambda _:entry.focus_set())
    win.bind("<Escape>",lambda _:win.destroy())
    win.minsize(max(400,top.winfo_reqwidth()),max(260,top.winfo_reqheight()+130))
    entry.focus_set()
    return win


def plugin_settings(app,var):
    import json
    import webbrowser
    path=var/"config/art-review.json"
    try:
        if path.resolve()!=path or (path.exists() and (not path.is_file() or path.stat().st_nlink!=1 or path.stat().st_size>1024)):
            raise ValueError
        saved=path.read_bytes() if path.exists() else None
        config=json.loads(saved) if saved is not None else {"enabled":False}
        if not isinstance(config,dict) or set(config)!={"enabled"} or type(config["enabled"]) is not bool:
            raise ValueError
    except (OSError,ValueError):
        messagebox.showerror("无法读取插件配置","请核对本机美术审核配置，原文件已保留。",parent=app)
        return
    win=tk.Toplevel(app,name="plugins")
    win.title("主控台插件")
    win.transient(app)
    box=ttk.Frame(win,padding=18)
    box.pack(fill="both",expand=True)
    ttk.Label(box,text="美术审核",font=("Microsoft YaHei UI",14,"bold")).pack(anchor="w")
    ttk.Label(box,wraplength=430,justify="left",text=(
        "启用后，在侧栏或看板的「插件」页按需查看本机审核集合与数量。"
        "原图、审核意见与最终决定留在原审核台。此处不会启动审核服务。")).pack(anchor="w",pady=10)
    enabled=tk.BooleanVar(win,config["enabled"])
    ttk.Checkbutton(box,name="art_review",text="启用本机美术审核插件",variable=enabled).pack(anchor="w")
    bar=ttk.Frame(box)
    bar.pack(fill="x",pady=(16,0))
    def save():
        try:
            if path.resolve()!=path or (path.read_bytes() if path.exists() else None)!=saved:
                raise ValueError("配置已变更，请重新打开")
            new_task.save_json(path,{"enabled":enabled.get()})
        except (OSError,ValueError) as exc:
            messagebox.showerror("配置未保存",str(exc),parent=win)
            return
        win.destroy()
    if config["enabled"]:
        ttk.Button(bar,text="打开本机审核台",command=lambda:webbrowser.open("http://127.0.0.1:4317/")).pack(side="left")
    ttk.Button(bar,text="保存",command=save).pack(side="right")
    ttk.Button(bar,text="取消",command=win.destroy).pack(side="right",padx=6)
    win.grab_set()
    return win


def build(app,var):
    app.title("奈主控台 · 本机管理")
    panel=ttk.Frame(app,padding=22)
    panel.pack(fill="both",expand=True)
    header=ttk.Frame(panel)
    header.pack(fill="x")
    ttk.Label(header,text="奈主控台    /    本机管理",font=("Microsoft YaHei UI",16,"bold")).pack(side="left")
    ttk.Label(header,text="  "+console_host.HOST_VERSION+" 内测").pack(side="left")
    ttk.Button(header,text="使用手册  F1",command=lambda:show_manual(app)).pack(side="right")
    ttk.Button(header,text="插件",command=lambda:plugin_settings(app,var)).pack(side="right",padx=6)
    app.bind("<F1>",lambda _:show_manual(app))
    note=tk.StringVar(master=app)
    ttk.Label(panel,textvariable=note,wraplength=590).pack(anchor="w",pady=12)
    tools=ttk.Frame(panel)
    tools.pack(fill="x")
    labels={"cancelled":"已撤销","submitted":"已提交","claimed":"已领取","running":"进行中",
            "accepted":"已验收","result":"待验收","blocked":"受阻","recovery_required":"待恢复"}
    filters=ttk.Frame(panel,name="filters")
    filters.pack(fill="x",pady=(8,0))
    ttk.Label(filters,text="ID 或负责人").pack(side="left")
    keyword=tk.StringVar(master=app)
    search=ttk.Entry(filters,name="keyword",textvariable=keyword,width=14)
    search.pack(side="left",fill="x",expand=True,padx=4)
    def dropdown(name,title):
        field=ttk.Combobox(filters,name=name,state="readonly",width=11,values=[title])
        field.current(0)
        field.pack(side="left",padx=2)
        field.bind("<<ComboboxSelected>>",lambda _:refresh(reset=True))
        return field
    project=dropdown("project","全部项目")
    state_filter=dropdown("status","全部状态")
    status_keys=["",*labels]
    state_filter.configure(values=["全部状态",*labels.values()])
    project_keys=[""]
    table=ttk.Frame(panel)
    tree=ttk.Treeview(table,columns=("id","project","worker","status"),show="headings",height=9)
    for key,title in zip(tree["columns"],("任务 ID","项目","负责人","工作流状态")):
        tree.heading(key,text=title)
        tree.column(key,width=140,minwidth=80)
    scroll=ttk.Scrollbar(table,command=tree.yview)
    scroll.pack(side="right",fill="y")
    tree.configure(yscrollcommand=scroll.set)
    tree.pack(fill="both",expand=True)
    offset=0
    revision_id=None
    def clear_rows():
        tree.delete(*tree.get_children())
        prev.configure(state="disabled")
        nxt.configure(state="disabled")
        selected()
    def editing(*_):
        nonlocal offset
        offset=0
        clear_rows()
        note.set("按回车或点击查询，按当前项目与状态搜索")
    def refresh(delta=0,*,reset=False):
        nonlocal offset,revision_id,project_keys,status_keys
        start=0 if reset else max(0,offset+delta)
        clear_rows()
        try:
            active_project=project_keys[project.current()]
            active_status=status_keys[state_filter.current()]
            args=dict(limit=25,q=keyword.get().strip(),project=active_project,status=active_status)
            data=console_host.snapshot(offset=start,**args)
            moved=start and revision_id and data["list_revision"]!=revision_id
            if moved:
                start=0
                data=console_host.snapshot(offset=0,**args)
            offset=start
            revision_id=data["list_revision"]
            project_keys=["",*sorted(set(data["projects"])|({active_project} if active_project else set()))]
            project.configure(values=["全部项目",*["项目 · "+k for k in project_keys[1:]]])
            project.current(project_keys.index(active_project))
            extra=set(data["status_counts"])-set(labels)
            if active_status and active_status not in labels:extra.add(active_status)
            status_keys=["",*labels,*sorted(extra)]
            state_filter.configure(values=["全部状态",*labels.values(),*["状态 · "+k for k in sorted(extra)]])
            state_filter.current(status_keys.index(active_status))
            if active_project and data["project_issue"]:
                note.set(data["project_issue"]+"，可选择「全部项目」查看任务，项目将显示为未知")
                return
            summary=f'匹配 {data["matched"]} / 全部 {data["total"]} 条任务 · 第 {offset//25+1} 页'
            if moved:summary+=" · 列表已变化，已返回第一页"
            if data["project_issue"]:summary+=" · "+data["project_issue"]
            note.set(summary)
            for t in data["tasks"]:
                status=labels.get(t["status"],t["status"])
                if t.get("authorization_issue"):
                    status+=" · 授权异常"
                elif t.get("execution_enabled") is False and t["status"]!="cancelled":
                    status+=" · 暂停领取"
                title="项目未知" if data["project_issue"] else t["project"] or "未关联"
                tree.insert("","end",values=(t["task_id"],title,t["worker"],status))
            prev.configure(state="normal" if offset else "disabled")
            nxt.configure(state="normal" if data["has_more"] else "disabled")
        except Exception as exc:
            clear_rows()
            note.set("读取失败："+str(exc))
    def reset_filters():
        keyword.set("")
        state_filter.current(0)
        refresh(reset=True)
    keyword.trace_add("write",editing)
    search.bind("<Return>",lambda _:refresh(reset=True))
    ttk.Button(filters,text="查询",name="apply",width=5,command=lambda:refresh(reset=True)).pack(side="left")
    ttk.Button(filters,text="清除",name="reset",width=5,command=reset_filters).pack(side="left")
    def open_form(module,task_id=None,*,scope=None):
        window=tk.Toplevel(app)
        submitted=None
        def locate(task_id):
            nonlocal submitted
            submitted=task_id
        try:
            if module is review_task:
                selection=tree.selection()
                if task_id is None and len(selection)>1:
                    raise ValueError("请只选择一条待验收任务")
                target=task_id if task_id is not None else tree.set(selection[0],"id") if selection else None
                if scope is None:scope=project_keys[project.current()]
                module.build_window(window,var,initial_task=target,project=scope)
            elif module is new_task:
                module.build_window(window,var,on_locate=locate)
            else:
                module.build_window(window,var)
            window.transient(app)
            if module in (new_task,review_task) and app.tk.call("tk","windowingsystem")=="win32":
                app.attributes("-disabled",True)
                try:
                    app.wait_window(window)
                finally:
                    app.attributes("-disabled",False)
                    app.lift()
            else:
                app.wait_window(window)
        except Exception as exc:
            if window.winfo_exists():window.destroy()
            messagebox.showerror("无法打开",str(exc),parent=app)
        if submitted:
            project.current(0)
            state_filter.current(0)
            keyword.set(submitted)
            refresh(reset=True)
            for item in tree.get_children():
                if tree.set(item,"id")==submitted:
                    tree.selection_set(item)
                    tree.focus(item)
                    tree.see(item)
                    note.set("已定位 "+submitted+" · "+note.get())
                    show_detail()
                    return
            note.set("未能定位已提交任务，请刷新核对，勿重复提交 · "+note.get())
            return
        refresh()
    def show_detail(event=None):
        from datetime import datetime
        if len(tree.selection())!=1:
            note.set("请只选择一条任务查看详情")
            return
        key=tree.set(tree.selection()[0],"id")
        selected_project=project_keys[project.current()]
        win=tk.Toplevel(app)
        win.title("任务详情 · "+key)
        win.transient(app)
        win.minsize(460,300)
        bar=ttk.Frame(win,padding=8)
        bar.pack(side="bottom",fill="x")
        body=tk.Text(win,width=72,height=26,wrap="word",padx=16,pady=12)
        scroll=ttk.Scrollbar(win,command=body.yview)
        scroll.pack(side="right",fill="y")
        body.configure(yscrollcommand=scroll.set,state="disabled")
        body.pack(fill="both",expand=True)
        body.tag_configure("title",font=("Microsoft YaHei UI",11,"bold"),spacing1=8,spacing3=4)
        cursor=version=None
        can_deliver=False
        def stamp(d):
            return (d["scope_version"],d["package_generation"],d["history_head"],d["status"],d["acceptor"],
                    d.get("notice"),d.get("next_action"),d.get("project"))
        def load(before=0):
            nonlocal cursor,version,can_deliver
            can_deliver=False
            review.configure(text="核对交付",state="disabled")
            older.configure(state="disabled")
            body.configure(state="normal")
            try:
                d=task_record(var,key,before,project=selected_project)
                if before and stamp(d)!=version:
                    raise ValueError("记录已变化，请刷新详情")
                if not before:
                    body.delete("1.0","end")
                    version=stamp(d)
                    body.insert("end",key+" · "+labels.get(d["status"],d["status"])+"\n","title")
                    body.insert("end",f'项目 {d["project"] or "未关联"} · {d["scope_version"]} · 第 {d["package_generation"]} 版\n'
                                f'负责人 {d["worker"]}\n验收人 {d["acceptor"]}\n')
                    if not d.get("authorization_issue") and not d["execution_enabled"] and d["status"]!="cancelled":
                        body.insert("end","已暂停领取 · 不会自动恢复\n")
                    if "notice" in d:
                        body.insert("end",d["notice"]+"\n")
                    else:
                        if d.get("local_role"):
                            body.insert("end","允许本机角色提交文本 · 身份自报，请独立核实来源。\n")
                            if d["status"]=="submitted" and d["execution_enabled"]:
                                body.insert("end","前置任务验收后，由负责人点击「提交文本」。\n")
                        if "acceptance_decision" in d:
                            body.insert("end","本轮验收意见\n","title")
                            body.insert("end",d["acceptance_decision"]+"\n")
                        if "return_reason" in d:
                            body.insert("end","本轮退回 · 验收人反馈\n","title")
                            body.insert("end",f'原因 {d["return_reason"]}\n依据 {d["return_evidence"]}\n')
                            if d["checked_files"] is None:
                                body.insert("end","旧记录未保存逐项原件关联。\n")
                        criteria="\n".join(f"{i}. {v}"+("\n    通过 · "+"、".join(d["checked_files"][i-1])
                                           if d.get("checked_files") else "") for i,v in enumerate(d["criteria"],1))
                        for title,value in (("目标",d["goal"]),("约束",d["constraints"]),("验收标准",criteria),
                                            ("允许写入",d["bound"]),("下一步",d["next_action"])):
                            body.insert("end",title+"\n","title")
                            body.insert("end",(value or "未提供")+"\n")
                    body.insert("end","依赖任务\n","title")
                    if not d["dependency_states"]:body.insert("end","无\n")
                    for dep in d["dependency_states"]:
                        body.insert("end",dep["task_id"]+" · "+labels.get(dep.get("status"),"状态待核")+"\n")
                    body.insert("end","系统记录 · 最新在前\n","title")
                events=dict(labels,result_rejected="退回交付",revised="修订任务",result="提交交付",artifact_write="保存交付原件",
                            lease_expired="领取已过期",recovered="收回任务",snapshot_lease_invalidated="备份隔离旧领取记录",started="开始执行",pause="暂停领取",resume="恢复领取",cancel="撤销任务")
                start=body.index("end-1c")
                for e in d["history"]:
                    when=datetime.fromtimestamp(e["created_at"]).strftime("%Y-%m-%d %H:%M")
                    action=events.get(e["decision"] or e["kind"],e["kind"])
                    body.insert("end",f'{when} · 第 {e["package_generation"]} 版 · {action} · {e["actor"]}\n')
                cursor=d["before"]
                body.yview(start if before else "1.0")
                if cursor:older.configure(state="normal")
                if d["can_review"]:review.configure(state="normal")
                if d.get("local_role") and d["status"]=="submitted" and d["execution_enabled"]:
                    can_deliver=True
                    review.configure(text="提交文本",state="normal")
            except Exception:
                body.delete("1.0","end")
                body.insert("end","任务记录已变化或无法读取，请刷新详情。")
            finally:
                body.configure(state="disabled")
        def inspect():
            try:
                d=task_record(var,key,project=selected_project)
                if not d["can_review"] or stamp(d)!=version:
                    raise ValueError
            except Exception:
                load()
                messagebox.showwarning("请重新核对","任务已变化或无法核实，请核对最新记录。",parent=win)
                return
            win.destroy()
            open_form(review_task,key,scope=selected_project)
        older=ttk.Button(bar,text="更早记录",command=lambda:load(cursor))
        older.pack(side="left")
        ttk.Button(bar,text="刷新详情",command=load).pack(side="left")
        ttk.Button(bar,text="关闭",command=win.destroy).pack(side="right")
        def deliver():
            try:
                snapshot=review_task.delivery_preview(var,key,project=selected_project)
                if ((snapshot["scope"],snapshot["generation"],snapshot["seq"])!=version[:3]
                        or snapshot["project"]!=version[-1]):
                    raise ValueError("任务已变化，请刷新详情后重新核对")
            except Exception as exc:
                messagebox.showwarning("暂不能交付",str(exc),parent=win)
                return
            def done():
                refresh()
                load()
            show_delivery(win,var,snapshot,done)
        def primary():
            if can_deliver:deliver()
            else:inspect()
        review=ttk.Button(bar,text="核对交付",command=primary)
        review.pack(side="right")
        win.bind("<Escape>",lambda _:win.destroy())
        load()
    tree.bind("<Return>",show_detail)
    tree.bind("<Double-1>",lambda e:show_detail() if tree.identify_row(e.y) else None)
    def change():
        try:
            if len(tree.selection())!=1:
                note.set("请只选择一条任务")
                return
            key=tree.set(tree.selection()[0],"id")
            data=console_host.snapshot(task_id=key)
            if data["project_issue"]:raise ValueError(data["project_issue"])
            d=data["detail"]
            if not d or d["acceptor"]!=new_task.owner():
                raise PermissionError("仅任务指定的本机验收人可以调整项目")
            name=simpledialog.askstring("调整项目",key+" · 留空解除关联",initialvalue=d["project"] or "",parent=app)
            if name is None:return
            label=name.strip() or None
            if label==d["project"]:return
            if messagebox.askyesno("确认项目归属",key+" → "+(label or "未关联"),default="no",parent=app):
                task_project.assign(var,key,d["scope_version"],d["package_generation"],label,d["project"])
                refresh()
        except Exception as exc:
            messagebox.showerror("未更新项目",str(exc),parent=app)
    for title,fn in (("新建任务",lambda:open_form(new_task)),("验收交付",lambda:open_form(review_task)),("调整项目",change),("刷新",refresh)):
        ttk.Button(tools,text=title,command=fn).pack(side="left",padx=2)
    nxt=ttk.Button(tools,text="下一页",command=lambda:refresh(25))
    prev=ttk.Button(tools,text="上一页",command=lambda:refresh(-25))
    for btn in (nxt,prev):btn.pack(side="right")
    controls=ttk.Frame(panel)
    ttk.Button(controls,text="任务详情",command=show_detail).pack(side="left")
    def manage(cancel=False):
        try:
            if len(tree.selection())!=1:
                raise ValueError("请选择一条任务")
            key=tree.set(tree.selection()[0],"id")
            state=review_task.control_preview(var,key,project=project_keys[project.current()])
            action="cancel" if cancel else ("pause" if state["enabled"] else "resume")
            if not cancel and state["status"]=="recovery_required":
                action="recover"
            title,detail={
                "recover":("收回并暂停","请确认原工作库已停止执行并核对已有产物。收回后回到已提交，保留原件并暂停领取。此操作无法终止原工作库中的进程。"),
                "pause":("暂停领取","禁止新领取或开始。已运行的工作不会被强制终止。"),
                "resume":("恢复领取","允许再次领取。不会启动或派发任务。"),
                "cancel":("撤销任务","永久停止该任务，保留记录和证据。此操作不可撤回。")
            }[action]
            text=f'{key} · {state["scope"]} · 第 {state["generation"]} 版'
            if state["project_filter"]:text+="\n项目 "+state["project_filter"]
            reason=simpledialog.askstring(title,text+"\n"+detail+"\n请填写原因",parent=app)
            if reason is None:return
            if not messagebox.askyesno(title,text+"\n"+detail+"\n"+reason,default="no",parent=app):return
            event=review_task.control(var,state,action,reason)
            refresh()
            note.set(f"{key} · {title}成功 · 记录 {event[:12]}")
        except Exception as exc:
            messagebox.showerror("未执行操作",str(exc),parent=app)
    def arrange():
        try:
            if len(tree.selection())!=1:return
            key=tree.set(tree.selection()[0],"id")
            plan=review_task.rework_preview(var,key,project=project_keys[project.current()])
            feedback=plan["feedback"]
            text=(key+" · "+plan["state"]["scope"]+" → v"+str(plan["state"]["generation"]+1)
                  +"\n项目 "+(plan["project"] or "未关联")+"\n缺口 "+feedback["reason"]+"\n依据 "+feedback["evidence"]
                  +"\n下一步 "+feedback["next_action"]+"\n新交付目录 "+plan["spec"]["write_bounds"][0]
                  +"\n保留原目标、约束和验收标准。新版本暂停领取，不自动派发。确认安排补交？")
            if not messagebox.askyesno("安排补交",text,default="no",parent=app):return
            event=review_task.rework(var,plan)
            messagebox.showinfo("已安排补交",key+" · 暂停领取\n"+event,parent=app)
        except Exception as exc:
            messagebox.showerror("请核对任务记录，不自动重试",str(exc),parent=app)
        refresh()
    revision=ttk.Button(tools,text="安排补交",command=arrange,state="disabled")
    revision.pack(side="left",padx=2)
    toggle=ttk.Button(controls,text="暂停或恢复领取",command=manage,state="disabled")
    revoke=ttk.Button(controls,text="撤销任务",command=lambda:manage(True),state="disabled")
    for btn in (toggle,revoke):btn.pack(side="left",padx=2)
    identity=ttk.Frame(panel,name="identity")
    caption=ttk.Label(identity,text="任务 ID")
    caption.pack(side="left",padx=4)
    current_id=tk.StringVar(master=app)
    identifier=ttk.Entry(identity,name="task_id",textvariable=current_id,state="readonly",exportselection=False)
    identifier.pack(side="left",fill="x",expand=True,padx=4)
    def focus_id(event):
        if len(tree.selection())==1:
            identifier.focus_set()
            identifier.selection_range(0,"end")
        return "break"
    tree.bind("<Control-i>",focus_id)
    def selected(*_):
        rows=tree.selection()
        identifier.selection_clear()
        current_id.set(tree.set(rows[0],"id") if len(rows)==1 else "")
        identifier.xview_moveto(1)
        caption.configure(text="任务 ID  Ctrl+I" if len(rows)==1 else f"已选 {len(rows)} 项" if rows else "未选择任务")
        toggle.configure(text="暂停或恢复领取",state="disabled")
        revoke.configure(state="disabled")
        revision.configure(state="disabled")
        if len(tree.selection())!=1:return
        try:
            state=review_task.control_preview(var,tree.set(tree.selection()[0],"id"),project=project_keys[project.current()])
        except Exception:
            return
        if state["status"] in ("submitted","claimed","running","blocked","recovery_required"):
            if state["status"]=="blocked":revision.configure(state="normal")
            toggle.configure(text="暂停领取" if state["enabled"] else "恢复领取",state="normal")
            if state["status"]=="recovery_required":toggle.configure(text="收回并暂停")
            if state["status"] not in ("claimed","running"):revoke.configure(state="normal")
    tree.bind("<<TreeviewSelect>>",selected)
    def bind_selected(remove=False):
        try:
            keys=[tree.set(item,"id") for item in tree.selection()]
            if not keys:raise ValueError("请先在列表选择任务，可按 Ctrl 多选")
            title="解除绑定" if remove else "绑定岗位"
            role=simpledialog.askstring(title,"岗位名称（仅用于本机报告）",parent=app)
            if role is None:return
            thread=simpledialog.askstring(title,"填写报告中的会话 ID（thread_id）",parent=app)
            if thread is None:return
            info=bind_report_role(var,keys,role,thread,remove=remove)
            if not confirm_binding(app,info):return
            bind_report_role(var,keys,role,thread,info,remove=remove)
            if remove:
                note.set(f'已解除 {len(keys)} 项绑定，保留历史报告')
                return
            note.set(f'已绑定 {info["role"]} · 本次 {len(keys)} 项，共 {len(info["tasks"])} 项')
        except Exception as exc:
            messagebox.showerror("未绑定岗位",str(exc),parent=app)
    ttk.Button(controls,text="绑定岗位",command=bind_selected).pack(side="left",padx=2)
    ttk.Button(controls,text="解除绑定",command=lambda:bind_selected(True)).pack(side="left",padx=2)
    def choose_report():
        name=filedialog.askopenfilename(parent=app,title="选择岗位自报",filetypes=[("JSON 报告","*.json")])
        if not name:return
        try:
            path=Path(name)
            info=import_report(var,path)
            lines=[f"{t[0]} · {t[3]} · 第 {t[4]} 版" for t in info["tasks"]]
            text=f'{info["role"]} · {info["thread"]}\n{info["report_id"]} · {info["reported_at"]}\n'
            text+="\n".join(lines[:8])
            if len(lines)>8:text+=f"\n…共 {len(lines)} 条"
            text+="\n将更新岗位报告，不改变任务进度或验收结果。"
            if not messagebox.askyesno("确认导入整份岗位报告",text,parent=app,default="no"):return
            receipt=import_report(var,path,info)
            note.set(("已存在，未重复导入" if receipt["idempotent"] else "已导入")+" · "+receipt["report_id"]+" · "+receipt["received_at"])
        except Exception as exc:
            messagebox.showerror("导入未确认，请核对报告编号后重试",str(exc),parent=app)
    ttk.Button(controls,text="导入岗位报告",command=choose_report).pack(side="left",padx=2)
    jobs=ThreadPoolExecutor(max_workers=1)
    backup=ttk.LabelFrame(panel,text="本机加密备份 · 仅当前 Windows 用户可用",padding=10)
    backup.pack(side="bottom",fill="x")
    controls.pack(side="bottom",fill="x",pady=(0,10))
    identity.pack(side="bottom",fill="x",pady=(0,6))
    table.pack(fill="both",expand=True,pady=6)
    def perform(action):
        path=None
        if action!="create":
            selected=filedialog.askdirectory(parent=app,initialdir=var/"backups",title="选择含 manifest 的备份目录")
            if not selected:return
            path=Path(selected).resolve()
        def run(fn,done):
            for button in backup.winfo_children():button.configure(state="disabled")
            note.set("正在处理，请等待校验完成…")
            pending=jobs.submit(fn)
            def finish():
                if not pending.done():
                    app.after(100,finish)
                    return
                for button in backup.winfo_children():button.configure(state="normal")
                try:
                    result=pending.result()
                    refresh()
                    done(result)
                except Exception as exc:
                    note.set("操作失败，请检查备份和目标目录")
                    messagebox.showerror("操作失败",str(exc),parent=app)
            app.after(100,finish)
        def preview(info):
            text=f'{info["created"]}\n任务 {info["tasks"]} · 事件 {info["workflow_events"]} · 报告 {info["reports"]} · 文件 {info["files"]}\n已核验证据 {info["artifacts"]}（含历史 {info["historical_artifacts"]}） · 已隔离运行任务 {info["isolated"]}'
            text+=f'\n配置文件 {info["config_files"]} · 备份标识 {info["manifest_hash"][:12]}\n来源 {path}'
            if action=="verify":
                messagebox.showinfo("校验通过",text,parent=app)
                return
            explain = ("只解包，不备份当前库。适用于原库损坏时。" if action=="extract" else
                       "先创建并校验当前工作库的加密备份，失败时停止。")
            target=filedialog.askdirectory(parent=app,title="选择私有目录，用于存放解密后的工作库")
            if not target:return
            dest=backup_local.recovery_target(var,path,Path(target)/("Nai-Recovered-"+path.name))
            text+=f"\n解密目标 {dest}\n{explain}\n新目录中的文件为明文，不替换当前工作库。"
            if not messagebox.askyesno("确认隔离恢复",text,default="no",parent=app):return
            def complete(result):
                msg=f"已恢复到 {dest}\n任务 {result['tasks']} · 报告 {result['reports']}"
                if result["safety_backup"]:
                    msg+="\n当前库备份保存在 "+result["safety_backup"]
                messagebox.showinfo("隔离恢复完成",msg,parent=app)
            run(lambda:backup_local.recover(var,path,dest,info["manifest_hash"],extract_only=action=="extract"),complete)
        if action=="create":
            run(lambda:backup_local.create(var),lambda p:messagebox.showinfo("备份已校验",str(p),parent=app))
        else:
            run(lambda:backup_local.verify(path),preview)
    for key,title in (("create","创建备份"),("verify","校验与预览"),("stage","备份后隔离恢复"),("extract","仅解包到新目录")):
        ttk.Button(backup,text=title,command=lambda k=key:perform(k)).pack(side="left",padx=4)
    refresh()
    # Reserve the command rows at the current Windows font scale.
    tree.configure(height=4)
    app.update_idletasks()
    app.minsize(max(640,panel.winfo_reqwidth()),max(420,panel.winfo_reqheight()+32))
    tree.configure(height=9)
    return tree,change,perform


if __name__=="__main__":
    root=tk.Tk()
    build(root,new_task.ROOT/"var")
    root.mainloop()
