"""Interactive review for packages created by the native owner window."""
import hashlib
import json
from pathlib import Path
import re
import sqlite3

import new_task as nt
from workflow_runtime import ContractError
from task_projects import project_view, display_status_sql


def connect(var):
    file=var/"workflow.sqlite3"
    if file.resolve()!=file:
        raise ValueError("工作库路径异常")
    conn=sqlite3.connect(file.as_uri()+"?mode=ro",uri=True)
    conn.row_factory=sqlite3.Row
    conn.execute("BEGIN")
    return conn


def _control_state(db,task,actor):
    import time
    row=db.execute("select *, "+display_status_sql(time.time())+" AS display_status from tasks where task_id=?",(task,)).fetchone()
    if not row or row["acceptor"]!=actor:
        raise ValueError("仅本机指定验收人可管理该任务")
    try:
        enabled,last=nt.Workflow._execution_decision(db,task)
    except ContractError:
        raise ValueError("授权记录异常，请核对工作库和备份") from None
    seq=db.execute("select max(event_seq) from workflow_events where task_id=?",(task,)).fetchone()[0]
    return dict(task=task,actor=actor,scope=row["scope_version"],generation=row["package_generation"],
                status=row["display_status"],enabled=enabled,seq=seq,updated=row["updated_at"],
                expired_from=row["status"] if row["display_status"]!=row["status"] else None,
                lease_until=row["lease_until"])


def control_preview(var,task,*,project=""):
    db=connect(var)
    try:
        state=_control_state(db,task,nt.owner())
        check_project(db,var,task,project)
        return dict(state,project_filter=project)
    finally:
        db.close()


def control(var,expected,action,reason):
    import time
    reason=reason.strip()
    if not reason or len(reason)>500 or action not in ("pause","resume","cancel","recover"):
        raise ValueError("操作无效或原因不在 1 至 500 字内")
    file=var/"workflow.sqlite3"
    if file.resolve()!=file:
        raise ValueError("工作库路径异常")
    actor=nt.owner()
    db=sqlite3.connect(file.as_uri()+"?mode=rw",uri=True,timeout=3)
    db.row_factory=sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE")
        task=expected["task"]
        state=_control_state(db,task,actor)
        state["project_filter"]=expected["project_filter"]
        check_project(db,var,task,state["project_filter"])
        if state!=expected:
            raise ValueError("任务已变化，请刷新后重新确认")
        if state["status"] not in ("submitted","claimed","running","blocked","recovery_required"):
            raise ValueError("当前状态不允许操作")
        if action=="recover":
            if state["status"]!="recovery_required":
                raise ValueError("仅待恢复任务可以收回")
        elif state["status"]=="recovery_required" and action!="cancel":
            raise ValueError("请先核对旧执行并收回任务")
        elif action=="cancel":
            if state["status"] in ("claimed","running"):
                raise ValueError("任务正在执行或已被领取，请先处理在途工作")
            for row in db.execute("select dependencies from tasks where status not in ('cancelled','accepted')"):
                if task in json.loads(row["dependencies"]):
                    raise ValueError("仍有未完成任务依赖此任务，请先处理下游任务")
        elif state["enabled"]!=(action=="pause"):
            raise ValueError("执行授权已处于目标状态")
        now=time.time()
        generation=state["generation"]
        payload=dict(scope_version=state["scope"],prior_status=state["status"],reason=reason,
                     decision=action,outcome="applied")
        if state["expired_from"]:
            nt.Workflow._append_event(db,task,generation,"lease_expired","workflow_runtime",
                                      dict(prior_status=state["expired_from"],lease_until=state["lease_until"]),now)
        if action=="recover":
            db.execute("""insert into recovery_events(task_id,recovered_by,recovered_at,prior_status,recovery_mode,reason)
                          values(?,?,?,?,?,?)""",(task,actor,now,state["status"],"manual_paused",reason))
            db.execute("update tasks set status='submitted',claim_token=null,lease_until=null,updated_at=? where task_id=?",(now,task))
            nt.Workflow._append_event(db,task,generation,"recovered",actor,
                dict(payload,recovery_mode="manual_paused"),now)
            payload.update(decision="pause",prior_status="submitted",source="manual_recovery")
        elif action=="cancel":
            db.execute("update tasks set status='cancelled',claim_token=null,lease_until=null,updated_at=? where task_id=?",(now,task))
        else:
            db.execute("update tasks set updated_at=? where task_id=?",(now,task))
        db.execute("""update workflow_handoffs set state='superseded',recorded_at=?,updated_at=?
                      where task_id=? and state='pending' and (kind='ready' or ?='cancel')""",(now,now,task,action))
        event=nt.Workflow._append_event(db,task,generation,"execution_authorization",actor,payload,now)
        db.commit()
        return event
    finally:
        db.close()


def revision_dir(generation):
    return "deliverables" if generation==1 else f"deliverables/revision-{generation}"


def rejection(conn,task,generation,actor):
    row=conn.execute("""SELECT payload,actor FROM workflow_events
        WHERE task_id=? AND package_generation=? AND kind='result_rejected'
        ORDER BY event_seq DESC LIMIT 1""",(task,generation)).fetchone()
    if not row or row["actor"]!=actor:
        raise ValueError("此版本没有本机验收人的退回记录")
    return json.loads(row["payload"])


def verified_package(var,conn,row,actor):
    if row is None or row["acceptor"]!=actor:
        raise ValueError("仅指定验收人可查看本机任务包")
    if nt.Workflow.same_identity(row["worker"],actor):
        raise ValueError("验收人与负责人必须不同，请核对原任务身份")
    root=Path(row["artifact_root"])
    if root.parent!=var/"evidence"/"packages" or root.resolve()!=root:
        raise ValueError("仅支持本机创建的任务及其补交版本")
    package=root/"package.json"
    nt.Workflow._reject_reparse(package)
    return verify_contract(conn,row,package,actor)


def verify_contract(conn,row,package,actor):
    """Read only the supplied local copy. Original paths may refer to an offline machine."""
    root=Path(row["artifact_root"])
    generation=row["package_generation"]
    if (not re.fullmatch("[0-9a-f]{64}",root.name) or type(generation) is not int
            or generation<1 or row["scope_version"]!="v"+str(generation)):
        raise ValueError("仅支持本机创建的任务及其补交版本")
    payload=json.loads(row["payload"])
    if package.stat().st_nlink!=1 or package.stat().st_size>256*1024:
        raise ValueError("任务包超出本机创建范围")
    original=json.loads(package.read_bytes())
    fields=original["fields"]
    digest=hashlib.sha256(json.dumps([actor,fields],sort_keys=True).encode()).hexdigest()
    spec=payload["package_spec"]
    expected=nt.package_spec(fields)
    bound=revision_dir(generation)
    expected["write_bounds"]=[bound]
    if generation>1:
        prior=rejection(conn,row["task_id"],generation-1,actor)
        expected["next_action"]=prior["next_action"]
        revised=conn.execute("""SELECT payload FROM workflow_events WHERE task_id=? AND package_generation=?
            AND kind='revised' AND actor=?""",(row["task_id"],generation,actor)).fetchone()
        if not revised or json.loads(revised[0])["package_spec"]!=expected:
            raise ValueError("补交版本缺少匹配的修订记录")
    if (digest!=root.name or original.get("owner")!=actor or fields["task_id"]!=row["task_id"]
            or fields["worker"]!=row["worker"] or spec!=expected
            or original.get("scope_version")!="v1"
            or original.get("write_bounds")!=["deliverables"]):
        raise ValueError("任务目标、范围或验收标准与原始包不一致")
    return root,fields,spec,bound


def inspect_result(var,conn,row,actor,*,returned=False):
    if row is None or row["acceptor"]!=actor or row["status"]!=("blocked" if returned else "result"):
        raise ValueError("当前用户没有此待验收任务，或状态已变化")
    # Both preview and the in-transaction decision guard read the same event head.
    state=_control_state(conn,row["task_id"],actor)
    root,fields,spec,bound=verified_package(var,conn,row,actor)
    result=json.loads(row["result"])
    event=nt.Workflow._latest_event_id(conn,row["task_id"],"result")
    if not event or result.get("scope_version")!=row["scope_version"]:
        raise ValueError("交付记录或范围不一致")
    entries=[]
    remaining=512*1024
    for item in result.get("artifacts",[]):
        path=Path(item["path"])
        entry={"path":"未核验文件","issue":"文件超出交付目录或不可读"}
        entries.append(entry)
        try:
            if not path.is_absolute() or not path.is_relative_to(root/bound):
                continue
            if ".." in path.parts or any(":" in p for p in path.parts[1:]):
                continue
            nt.Workflow._reject_reparse(path)
            if not path.is_file() or path.resolve()!=path or path.stat().st_nlink!=1:
                continue
            entry["path"]=path.relative_to(root).as_posix()
            if path.stat().st_size>remaining:
                entry["issue"]="超过本轮文本预览总量 512 KiB"
                continue
            with path.open("rb") as stream:
                data=stream.read(remaining+1)
            remaining-=len(data)
            digest=hashlib.sha256(data).hexdigest()
            if remaining<0 or len(data)!=item["size"] or digest!=item["sha256"]:
                entry["issue"]="文件与交付时的大小或摘要不一致"
                continue
            text=data.decode("utf-8-sig")
            if not text.strip() or any(ord(c)<32 and c not in "\r\n\t" for c in text):
                raise ValueError
            entry.update(issue=None,text=text,sha256=digest)
        except (OSError,ValueError,ContractError):
            entry["issue"]="原件缺失、链接异常或非可预览 UTF-8 文本"
    return dict(task=row["task_id"],actor=actor,event=event,history_head=state["seq"],scope=row["scope_version"],
                generation=row["package_generation"],worker=row["worker"],goal=spec["goal"],
                local_role=result.get("submission_mode")=="local_role",
                criteria=spec["acceptance"],constraints=fields["constraints"],bound=bound,entries=entries,
                fingerprint=hashlib.sha256((row["payload"]+row["result"]).encode()).hexdigest())


def _rework(var,db,task,actor):
    from task_projects import load_projects
    state=_control_state(db,task,actor)
    row=db.execute("SELECT * FROM tasks WHERE task_id=?",(task,)).fetchone()
    feedback=rejection(db,task,state["generation"],actor)
    review=inspect_result(var,db,row,actor,returned=True)
    if feedback["result_event_id"]!=review["event"]:
        raise ValueError("退回记录与交付不一致")
    generation=state["generation"]+1
    spec=json.loads(row["payload"])["package_spec"]
    spec["next_action"]=feedback["next_action"]
    spec["write_bounds"]=[revision_dir(generation)]
    target=Path(row["artifact_root"])/revision_dir(generation)
    if (target.is_symlink() or target.resolve()!=target or
            (target.exists() and (not target.is_dir() or any(target.iterdir())))):
        raise ValueError("补交目录已存在或路径异常，未覆盖旧文件")
    project=next((label for t,s,g,label in load_projects(var)
                  if (t,s,g)==(task,state["scope"],state["generation"])),None)
    return dict(state=state,feedback=feedback,spec=spec,project=project,review=review)


def rework_preview(var,task,*,project=""):
    db=connect(var)
    try:
        check_project(db,var,task,project)
        return _rework(var,db,task,nt.owner())
    finally:
        db.close()


def rework(var,expected):
    actor=nt.owner()
    state=expected["state"]
    task=state["task"]
    generation=state["generation"]+1
    scope="v"+str(generation)
    def guard(db,row,now):
        if _rework(var,db,task,actor)!=expected:
            raise ValueError("任务或交付已变化，请重新核对")
        target=Path(row["artifact_root"])/revision_dir(generation)
        target.mkdir(parents=True,exist_ok=True)
        nt.Workflow._reject_reparse(target)
        f=expected["feedback"]
        nt.Workflow._append_event(db,task,generation-1,"owner_analysis",actor,
            dict(analysis=f["reason"],evidence=f["evidence"],disposition="revise",
                 next_action=f["next_action"],result_event_id=f["result_event_id"]),now)
        nt.Workflow._append_event(db,task,generation,"execution_authorization",actor,
            dict(scope_version=scope,prior_status="blocked",decision="pause",reason="补交待确认",outcome="applied"),now)
    file=var/"workflow.sqlite3"
    if file.resolve()!=file or not file.is_file() or actor!=state["actor"]:
        raise ValueError("工作库或当前用户已变化")
    result=nt.Workflow(file).revise(task,actor,scope,expected["spec"],revision_guard=guard)
    current=control_preview(var,task)
    if (current["scope"],current["generation"],current["status"],current["enabled"])!=(scope,generation,"submitted",False):
        raise RuntimeError("补交状态已变化，请核对历史，勿重复提交")
    if expected["project"]:
        try:
            nt.assign(var,task,scope,generation,expected["project"])
        except (ValueError,OSError,sqlite3.Error):
            return result["event_id"]+" · 已安排补交，请手动核对项目关联"
    return result["event_id"]


def check_project(conn,var,task,project):
    if not project:
        return
    issue=project_view(conn,var,require_mapping=True)
    if issue:
        raise ValueError(issue)
    if not conn.execute("""SELECT 1 FROM scoped_tasks WHERE task_id=?
                            AND coalesce(project_label,'未关联')=?""",(task,project)).fetchone():
        raise ValueError("任务所属项目已变化，请返回列表刷新")


def _delivery_snapshot(var,conn,row,actor,project):
    if row is None or row["status"]!="submitted":
        raise ValueError("仅未领取的已提交任务可在本机交付，请刷新详情")
    task=row["task_id"]
    issue=project_view(conn,var,require_mapping=True)
    if issue:raise ValueError(issue)
    actual=conn.execute("SELECT project_label FROM scoped_tasks WHERE task_id=?",(task,)).fetchone()[0]
    if project and project!=(actual or "未关联"):
        raise ValueError("任务所属项目已变化，请返回列表刷新")
    state=_control_state(conn,task,actor)
    root,fields,spec,bound=verified_package(var,conn,row,actor)
    if fields.get("local_role") is not True:
        raise ValueError("创建任务时未允许本机角色提交")
    if not state["enabled"]:
        raise ValueError("任务已暂停，请先核对原因并恢复领取")
    if json.loads(row["dependencies"])!=sorted(fields["deps"]):
        raise ValueError("任务依赖与原始包不一致")
    if not nt.Workflow._dependencies_accepted(conn,row):
        raise ValueError("请先完成前置任务的验收")
    return dict(state,project_filter=project,project=actual,worker=row["worker"],goal=spec["goal"],
                criteria=spec["acceptance"],next_action=spec["next_action"],bound=bound,
                package=root.name)


def delivery_preview(var,task,*,project=""):
    conn=connect(var)
    try:
        row=conn.execute("SELECT * FROM tasks WHERE task_id=?",(task,)).fetchone()
        return _delivery_snapshot(var,conn,row,nt.owner(),project)
    finally:
        conn.close()


def check_text_delivery(expected,worker,content):
    if not isinstance(worker,str) or worker!=expected["worker"] or re.match(r"^(?:win:|s-1-\d)",worker,re.I):
        raise ValueError("请填写任务指定的负责人角色名，不能使用 Windows 账户")
    if (not isinstance(content,str) or not content.strip() or content.startswith("\ufeff")
            or len(content.encode("utf-8"))>512*1024
            or any((ord(c)<32 and c not in "\r\n\t") or 127<=ord(c)<=159 for c in content)):
        raise ValueError("请输入非空纯文本，限 512 KiB UTF-8，不含 BOM 或异常控制字符")


def deliver(var,expected,worker,content):
    check_text_delivery(expected,worker,content)
    task=expected["task"]
    project=expected["project_filter"]
    def guard(db,row):
        current=_delivery_snapshot(var,db,row,nt.owner(),project)
        if current["project"]!=expected["project"]:
            raise ValueError("任务所属项目已变化，请返回列表刷新")
        if current!=expected:
            raise ValueError("任务已变化，请刷新详情后重新核对")
    file=var/"workflow.sqlite3"
    if file.resolve()!=file or not file.is_file():
        raise ValueError("本机工作库不可用")
    # Fixed relative name for this generation. The runtime refuses overwrites.
    path=expected["bound"]+"/submission.txt"
    result=nt.Workflow(file).submit_local_text(task,worker,expected["scope"],expected["generation"],
                                              path,content,submission_guard=guard)
    review=preview(var,task,project=project)
    if (review["event"]!=result["event_id"] or not review["local_role"]
            or review["generation"]!=expected["generation"] or len(review["entries"])!=1
            or review["entries"][0].get("text")!=content or review["entries"][0]["path"]!=path):
        raise RuntimeError("交付已写入，回读结果有变化，请核对历史，勿重复提交")
    return review["event"]


def preview(var,task,*,project=""):
    conn=connect(var)
    try:
        row=conn.execute("SELECT * FROM tasks WHERE task_id=?",(task,)).fetchone()
        check_project(conn,var,task,project)
        return inspect_result(var,conn,row,nt.owner())
    finally:
        conn.close()


def criterion_checks(review,links):
    criteria=review["criteria"]
    entries=review["entries"]
    if links is None and len(criteria)==len(entries)==1:
        links=["1"]
    if not criteria or not isinstance(links,list) or len(links)!=len(criteria):
        raise ValueError("请为每条验收标准填写对应的原件编号")
    checks=[]
    for i,(criterion,text) in enumerate(zip(criteria,links),1):
        numbers=text.replace("，",",").split(",")
        if any(not re.fullmatch("[1-9][0-9]{0,5}",v.strip()) for v in numbers):
            raise ValueError(f"标准 {i} 请填写有效原件编号，多个编号用逗号分隔")
        ids=[int(v) for v in numbers]
        if len(set(ids))!=len(ids) or max(ids)>len(entries):
            raise ValueError(f"标准 {i} 的原件编号重复或超出范围")
        checks.append(dict(criterion_sha256=hashlib.sha256(criterion.encode()).hexdigest(),
                           originals=ids,passed=True))
    return checks


def accepted_evidence(row,receipt,criteria):
    """Compare paths relative to the same package across restores, without opening old paths."""
    root=Path(row["artifact_root"])
    def relative_result(result):
        paths=[]
        for item in result["artifacts"]:
            path=Path(item["path"])
            package=next((p for p in path.parents if p.parts[-3:]==root.parts[-3:]),None)
            if not path.is_absolute() or ".." in path.parts or not package:
                raise ValueError("交付路径无法核实")
            relative=path.relative_to(package)
            if not relative.is_relative_to(revision_dir(row["package_generation"])):
                raise ValueError("交付目录与版本不一致")
            item["path"]=relative.as_posix()
            paths.append(item["path"])
        return result,paths
    result,paths=relative_result(json.loads(row["result"]))
    if relative_result(receipt["result"])[0]!=result:
        raise ValueError("验收交付不一致")
    if "criterion_checks" not in receipt:
        return None
    checks=receipt["criterion_checks"]
    if not isinstance(checks,list) or not all(isinstance(c,dict) and c.get("passed") is True
            and isinstance(c.get("originals"),list) and all(type(n) is int for n in c["originals"]) for c in checks):
        raise ValueError("验收明细异常")
    links=[",".join(map(str,c["originals"])) for c in checks]
    if checks!=criterion_checks(dict(criteria=criteria,entries=paths),links):
        raise ValueError("验收标准不一致")
    return [[paths[n-1] for n in c["originals"]] for c in checks]


def decide(var,review,action,note,checked=False,evidence="",next_step="",links=None,*,project=""):
    actor=nt.owner()
    if actor!=review["actor"] or not note.strip():
        raise ValueError("请核对当前用户并填写具体结论")
    if action=="accept":
        if not checked or not review["entries"] or any(e["issue"] for e in review["entries"]):
            raise ValueError("必须先核验所有原件和标准")
        checks=criterion_checks(review,links)
    elif action!="reject" or not evidence.strip() or not next_step.strip():
        raise ValueError("退回需填写缺口、依据和下一步")
    task=review["task"]
    def guard(conn,row):
        check_project(conn,var,task,project)
        if inspect_result(var,conn,row,actor)!=review:
            raise ValueError("任务记录或交付证据已变更，请重新打开并核验")
    if not (var/"workflow.sqlite3").is_file() or (var/"workflow.sqlite3").resolve()!=var/"workflow.sqlite3":
        raise ValueError("工作库不可用")
    flow=nt.Workflow(var/"workflow.sqlite3")
    if action=="accept":
        result=flow.accept(task,actor,note.strip(),review_guard=guard,criterion_checks=checks)
    else:
        result=flow.reject_result(task,actor,note.strip(),evidence.strip(),next_step.strip(),review_guard=guard)
    conn=connect(var)
    try:
        record=conn.execute("""SELECT t.status,e.kind,e.actor,e.payload,e.package_generation FROM tasks t JOIN workflow_events e
             ON t.task_id=e.task_id WHERE t.task_id=? AND e.event_id=?""",(task,result["event_id"])).fetchone()
        expected=("accepted","accepted") if action=="accept" else ("blocked","result_rejected")
        content=json.loads(record["payload"]) if record else {}
        required=({"decision":note.strip(),"criterion_checks":checks} if action=="accept" else
                  {"reason":note.strip(),"evidence":evidence.strip(),"next_action":next_step.strip(),
                   "result_event_id":review["event"]})
        if (not record or tuple(record)[:3]!=(*expected,actor)
                or record["package_generation"]!=review["generation"]
                or any(content.get(k)!=v for k,v in required.items())):
            raise RuntimeError("记录已变化，请先核对历史，勿重复提交")
        return result["event_id"]
    finally:
        conn.close()


def build_window(app,var,*,initial_task=None,project=""):
    import tkinter as tk
    from tkinter import ttk,messagebox
    app.title("奈主控台 · 本机验收"+(" · 项目 "+project if project else ""))
    frame=ttk.Frame(app,padding=14)
    frame.pack(fill="both",expand=True)
    frame.columnconfigure(1,weight=1)
    frame.rowconfigure(1,weight=1)
    from tkinter import simpledialog
    def pending_ids():
        conn=connect(var)
        try:
            if project:
                issue=project_view(conn,var,require_mapping=True)
                if issue:
                    raise ValueError(issue)
                return [r[0] for r in conn.execute("""SELECT task_id FROM scoped_tasks
                    WHERE acceptor=? AND status='result' AND coalesce(project_label,'未关联')=?
                    ORDER BY updated_at DESC,task_id""",(nt.owner(),project))]
            return [r[0] for r in conn.execute("SELECT task_id FROM tasks WHERE acceptor=? AND status='result' ORDER BY updated_at DESC,task_id",(nt.owner(),))]
        finally:
            conn.close()
    ids=pending_ids()
    ttk.Label(frame,text="待验收任务").grid(row=0,column=0)
    picker=ttk.Combobox(frame,values=ids,state="readonly")
    picker.grid(row=0,column=1,sticky="ew")
    body=tk.Text(frame,wrap="word",width=72,height=21,padx=10,pady=10)
    body.grid(row=1,column=0,columnspan=3,sticky="nsew",pady=10)
    scroll=ttk.Scrollbar(frame,command=body.yview)
    scroll.grid(row=1,column=3,sticky="ns")
    body.configure(yscrollcommand=scroll.set)
    fields=[]
    for i,label in enumerate(("结论或具体缺口","退回依据","退回后下一步"),2):
        ttk.Label(frame,text=label).grid(row=i,column=0,sticky="w")
        field=ttk.Entry(frame)
        field.grid(row=i,column=1,sticky="ew",pady=3)
        fields.append(field)
    checked=tk.BooleanVar(master=app)
    ttk.Checkbutton(frame,text="我已逐项核对验收标准并阅读全部原件",variable=checked).grid(row=5,columnspan=2,sticky="w")
    buttons=ttk.Frame(frame)
    buttons.grid(row=6,columnspan=2,sticky="e")
    review=None
    references=[]
    selected=""
    def load(message=""):
        nonlocal review,selected
        selected=picker.get()
        review=None
        references.clear()
        checked.set(False)
        for field in fields:
            field.delete(0,"end")
        yes.config(state="disabled")
        no.config(state="disabled")
        body.config(state="normal")
        body.delete("1.0","end")
        try:
            if not picker.get():
                body.insert("end",message or "当前 Windows 用户暂无待验收任务。")
                return
            r=preview(var,picker.get(),project=project)
            if r["local_role"]:
                body.insert("end","本机角色交付 · 身份自报，请独立核实来源和正文。\n")
            body.insert("end",f"任务 {r['task']} · {r['scope']} · {r['worker']}\n交付事件 {r['event']}\n目标 {r['goal']}\n约束 {r['constraints'] or '未提供'}\n写入范围 {r['bound']}\n\n验收标准\n")
            multiple=len(r["criteria"])>1 or len(r["entries"])>1
            if multiple and r["entries"]:
                body.insert("end","接受前逐条填写原件编号，多个用逗号分隔。退回无需填写。\n")
            for i,c in enumerate(r["criteria"],1):
                body.insert("end",f"{i}. {c}\n")
                if multiple and r["entries"]:
                    link=ttk.Entry(body,width=18)
                    references.append(link)
                    body.insert("end","    对应原件 ")
                    body.window_create("end",window=link)
                    body.insert("end","\n")
            if not r["entries"]:
                body.insert("end","没有可核验原件，只能退回。")
            for number,item in enumerate(r["entries"],1):
                body.insert("end",f"\n—— 原件 {number} · "+item["path"]+" ——\n"+(item["issue"] or item["sha256"]+"\n"+item["text"])+"\n")
            review=r
            no.config(state="normal")
            if r["entries"] and all(not e["issue"] for e in r["entries"]):
                yes.config(state="normal")
        except Exception as exc:
            body.insert("end",str(exc))
        finally:
            body.config(state="disabled")
            body.yview_moveto(0)
    def commit(action):
        if not review:return
        label="接受交付" if action=="accept" else "退回并标记受阻"
        note,evidence,next_step=[f.get().strip() for f in fields]
        verified=checked.get()
        if not note or (action=="reject" and (not evidence or not next_step)):
            messagebox.showerror("请补全验收意见","接受需填写结论，退回需填写缺口、依据和下一步。",parent=app)
            return
        if action=="accept" and not verified:
            messagebox.showerror("尚未核验","请先核对全部原件与验收标准并勾选确认。",parent=app)
            return
        summary=review["task"]+" · "+review["scope"]+"\n交付事件 "+review["event"]
        if project:summary+="\n项目 "+project
        links=[entry.get() for entry in references] or None
        if action=="reject":
            summary+="\n缺口 "+note+"\n依据 "+evidence+"\n下一步 "+next_step
        else:
            try:
                checks=criterion_checks(review,links)
            except ValueError as exc:
                messagebox.showerror("请核对原件编号",str(exc),parent=app)
                return
            summary+=f"\n确认全部 {len(checks)} 条标准通过，关联原件编号已核对。\n结论 "+note
        if not messagebox.askyesno(label,summary+"\n确认"+label+"？",default="no",parent=app):return
        try:
            event=decide(var,review,action,note,verified,evidence,next_step,links,project=project)
        except Exception as exc:
            messagebox.showerror("请核对记录，未自动重试",str(exc))
            return
        messagebox.showinfo("已回读验收记录",label+"\n"+event)
        app.destroy()
    no=ttk.Button(buttons,text="退回",command=lambda:commit("reject"))
    yes=ttk.Button(buttons,text="接受交付",command=lambda:commit("accept"))
    for button in (no,yes):button.pack(side="left",padx=5,pady=10)
    def dirty():
        return checked.get() or any(field.get() for field in fields+references)
    def close():
        if not dirty() or messagebox.askyesno("放弃未提交的验收意见？","关闭后将丢失当前意见和核验勾选。确认放弃并关闭？",default="no",parent=app):
            app.destroy()
    app.protocol("WM_DELETE_WINDOW",close)
    missing="该 ID 不在你的待验收列表中。请核对编号或重新选择任务。"
    def change(target,refresh=False):
        nonlocal selected
        picker.set(selected if selected in picker.cget("values") else "")
        if not refresh and target==selected and review is not None:
            return
        if dirty():
            if not messagebox.askyesno("放弃未提交的验收意见？","重新读取会清空当前意见和核验勾选。是否继续？",default="no",parent=app):
                return
        if refresh:
            try:
                available=pending_ids()
            except Exception as exc:
                messagebox.showerror("读取失败，保留原预览",str(exc),parent=app)
                return
            picker.configure(values=available)
            if target and target not in available:
                picker.set("")
                load(missing)
                selected=target
                return
            if not target and available:
                target=available[0]
        picker.set(target)
        load()
    def locate():
        value=simpledialog.askstring("按 ID 定位","粘贴任务 ID，仅查询当前用户的待验收任务。",parent=app)
        if value and value.strip():
            change(value.strip(),True)
    tools=ttk.Frame(frame)
    tools.grid(row=0,column=2,sticky="e")
    ttk.Button(tools,name="locate",text="按 ID 定位",command=locate).pack(side="left")
    ttk.Button(tools,name="refresh",text="刷新",command=lambda:change(selected,True)).pack(side="left")
    picker.bind("<<ComboboxSelected>>",lambda _:change(picker.get()))
    if initial_task is not None and initial_task not in ids:
        load(missing)
        selected=initial_task
    else:
        if ids:picker.current(ids.index(initial_task) if initial_task is not None else 0)
        load()
    return fields,checked,yes,no


if __name__=="__main__":
    import tkinter as tk
    app=tk.Tk()
    build_window(app,nt.ROOT/"var")
    app.mainloop()

