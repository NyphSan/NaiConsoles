"""Local, interactive creation of workflow packages. No HTTP or MCP write endpoint."""
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools/workflow-runtime"))
from workflow_runtime import Workflow
from task_project import assign
from task_projects import load_projects

FIELDS = {"task_id":"任务 ID","project":"项目","worker":"负责人","goal":"目标",
          "constraints":"约束","inputs":"输入说明（每行一项）","criteria":"验收标准（每行一项）",
          "deps":"依赖任务 ID（每行一项）","next":"下一步"}


def owner():
    """Read the local process user without a shell, executable path or localized output."""
    import ctypes as ct
    from ctypes import wintypes as wt
    kernel=ct.WinDLL("kernel32",use_last_error=True)
    adv=ct.WinDLL("advapi32",use_last_error=True)
    kernel.GetCurrentProcess.restype=wt.HANDLE
    kernel.CloseHandle.argtypes=[wt.HANDLE]
    kernel.LocalFree.argtypes=[ct.c_void_p]
    kernel.LocalFree.restype=ct.c_void_p
    adv.OpenProcessToken.argtypes=[wt.HANDLE,wt.DWORD,ct.POINTER(wt.HANDLE)]
    adv.GetTokenInformation.argtypes=[wt.HANDLE,ct.c_int,ct.c_void_p,wt.DWORD,ct.POINTER(wt.DWORD)]
    adv.ConvertSidToStringSidW.argtypes=[ct.c_void_p,ct.POINTER(wt.LPWSTR)]
    token=wt.HANDLE()
    if not adv.OpenProcessToken(kernel.GetCurrentProcess(),0x0008,ct.byref(token)):  # TOKEN_QUERY
        raise ct.WinError(ct.get_last_error())
    try:
        size=wt.DWORD()
        # TokenUser starts with SID_AND_ATTRIBUTES.Sid.
        if adv.GetTokenInformation(token,1,None,0,ct.byref(size)) or ct.get_last_error()!=122:
            raise RuntimeError("无法读取 Windows 用户信息长度")
        data=ct.create_string_buffer(size.value)
        if not adv.GetTokenInformation(token,1,data,size.value,ct.byref(size)):
            raise ct.WinError(ct.get_last_error())
        sid=ct.c_void_p.from_buffer(data)
        text=wt.LPWSTR()
        if not adv.ConvertSidToStringSidW(sid,ct.byref(text)):
            raise ct.WinError(ct.get_last_error())
        try:
            value=text.value
            if not value or not re.fullmatch(r"S-1-\d+(?:-\d+)+",value):
                raise RuntimeError("无法确认 Windows 用户")
            return "win:"+value
        finally:
            kernel.LocalFree(text)
    finally:
        kernel.CloseHandle(token)


def normalize(values):
    data = {k:values[k].strip() for k in FIELDS}
    for k,v in data.items():
        if not v and k not in ("inputs","deps","constraints"):
            raise ValueError("请填写"+FIELDS[k])
        if len(v)>4000 or (k in ("task_id","project","worker") and
                           (len(v)>160 or not v.isprintable())):
            raise ValueError("请检查长度及字符："+FIELDS[k])
    if data["project"]=="未关联" or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}",data["task_id"]):
        raise ValueError("请输入有效项目名和英文数字开头的任务 ID")
    for k in ("inputs","criteria","deps"):
        data[k]=[v.strip() for v in data[k].splitlines() if v.strip()]
        if len(data[k])>200:
            raise ValueError("单个列表最多 200 项")
    if data["constraints"] and (len(data["inputs"])>=200 or len(data["constraints"])>3997):
        raise ValueError("请缩短约束或减少输入项")
    if len(set(data["deps"]))!=len(data["deps"]) or data["task_id"] in data["deps"]:
        raise ValueError("依赖重复或包含自身")
    if type(values.get("local_role",False)) is not bool:
        raise ValueError("请重新选择交付方式")
    if values.get("local_role"):
        if re.match(r"^(?:win:|s-1-\d)",data["worker"],re.I):
            raise ValueError("本机角色仅填写角色名，不能声明 Windows 账户")
        # Covered by the original package digest. Older tasks have no such opt-in.
        data["local_role"]=True
    return data


def save_json(file,data):
    if file.parent.resolve()!=file.parent:
        raise ValueError("保存目录异常")
    with tempfile.TemporaryDirectory(dir=file.parent) as tmp:
        temp=Path(tmp)/"data.json"
        temp.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding="utf-8")
        os.replace(temp,file)


def package_spec(data):
    inputs=data["inputs"]+(["约束："+data["constraints"]] if data["constraints"] else [])
    return dict(goal=data["goal"],inputs=inputs,acceptance=data["criteria"],
                write_bounds=["deliverables"],next_action=data["next"])


def check_worker(actor,worker):
    if actor.casefold()==worker.casefold() or Workflow.same_identity(actor,worker):
        raise ValueError("验收人与负责人必须不同")


def submit(var,values,confirmed_owner,*,confirm_project=None):
    actor=owner()
    if actor!=confirmed_owner:
        raise ValueError("用户已变更，请重新预览")
    data=normalize(values)
    task=data["task_id"]
    check_worker(actor,data["worker"])
    db=var/"workflow.sqlite3"
    if db.resolve()!=db or not db.is_file():
        raise ValueError("本地工作库不可用")
    digest=hashlib.sha256(json.dumps([actor,data],sort_keys=True).encode()).hexdigest()
    folder=var/"evidence"/"packages"/digest
    if folder.resolve()!=folder or (folder/"deliverables").resolve()!=folder/"deliverables":
        raise ValueError("任务目录异常")
    file=folder/"package.json"
    contract=dict(task_id=task,scope_version="v1",worker=data["worker"],acceptor=actor,
                  dependencies=data["deps"],artifact_root=str(folder),package_ref=str(file),
                  package_spec=package_spec(data))
    read=sqlite3.connect(db.as_uri()+"?mode=ro",uri=True)
    try:
        existing=read.execute("SELECT package_ref FROM tasks WHERE task_id=?",(task,)).fetchone()
        if existing and existing[0]!=str(file):
            raise ValueError("ID 已存在且内容不同，请核对现有任务")
        for dep in data["deps"]:
            if not read.execute("SELECT 1 FROM tasks WHERE task_id=?",(dep,)).fetchone():
                raise ValueError("未找到依赖任务："+dep)
        (folder/"deliverables").mkdir(parents=True,exist_ok=True)
        package=dict(owner=actor,fields=data,scope_version="v1",write_bounds=["deliverables"])
        if file.is_symlink():
            raise ValueError("任务包链接异常")
        if file.exists():
            if file.resolve()!=file or json.loads(file.read_bytes())!=package:
                raise ValueError("原任务包已变更，请人工核查")
        else:
            save_json(file,package)
        result=Workflow(db).submit_package(contract,actor)
        row=read.execute("SELECT status,acceptor,scope_version,package_generation FROM tasks WHERE task_id=?",(task,)).fetchone()
        if not row or row[1:]!=(actor,"v1",1):
            raise RuntimeError("提交后版本不一致，请查看任务详情，不自动重试")
        if result["idempotent"]:
            prefix=task+" 已存在，未重复提交 · "+row[0]+"。"
            try:
                current=next((r[3] for r in load_projects(var) if r[:3]==(task,"v1",1)),None)
                if current is not None:
                    return prefix+"已保留当前项目「"+current+"」。"
                if confirm_project and confirm_project(task,data["project"]):
                    assign(var,task,"v1",1,data["project"],previous=None)
                    return prefix+"已关联项目「"+data["project"]+"」。"
            except (ValueError,OSError,sqlite3.Error):
                return prefix+"项目关联无法确认，请在「调整项目」中核对当前记录。"
            return prefix+"当前未关联项目，如需补录请使用「调整项目」。"
        try:
            assign(var,task,"v1",1,data["project"])
        except (ValueError,OSError,sqlite3.Error):
            return task+" 已入库，项目关联失败；请在项目管理中核对。"
        return task+" 已提交 · "+row[0]
    finally:
        read.close()


def build_window(app,var,*,on_locate=None):
    import tkinter as tk
    from tkinter import ttk,messagebox
    app.title("奈主控台 · 新建任务")
    actor=owner()
    draft=var/("draft-"+hashlib.sha256(actor.encode()).hexdigest()[:16]+".json")
    ui=ttk.Frame(app,padding=18)
    ui.pack(fill="both",expand=True)
    ui.columnconfigure(1,weight=1)
    ttk.Label(ui,text="新建工作流任务",font=("Microsoft YaHei UI",15,"bold")).grid(row=0,columnspan=2,sticky="w")
    ttk.Label(ui,text="验收人固定为当前 Windows 用户 · v1 · 写入范围仅交付目录").grid(row=1,columnspan=2,sticky="w",pady=8)
    widgets={}
    multiline=[]
    for i,(k,label) in enumerate(FIELDS.items(),2):
        ttk.Label(ui,text=label).grid(row=i,column=0,sticky="nw",padx=(0,12),pady=4)
        box=tk.Text(ui,width=50,height=1 if k in ("task_id","project","worker") else 2,wrap="word",undo=True)
        box.grid(row=i,column=1,sticky="nsew",pady=3)
        if int(box.cget("height"))>1:
            box.configure(height=1)
            ui.rowconfigure(i,weight=1,minsize=box.winfo_reqheight()+6)
            multiline.append(box)
            scroll=ttk.Scrollbar(ui,command=box.yview)
            ui.columnconfigure(2,minsize=scroll.winfo_reqwidth())
            scroll.place(in_=box,relx=1,rely=0,relheight=1)
            box.configure(yscrollcommand=scroll.set)
        widgets[k]=box
    widgets["task_id"].insert("1.0","NC-"+uuid.uuid4().hex[:12].upper())
    local_role=tk.BooleanVar(master=app)
    ttk.Checkbutton(ui,name="local_role",variable=local_role,
                    text="允许本机角色提交文本（仅限可信设备，角色身份自报）").grid(
                        row=11,columnspan=2,sticky="w",pady=(6,0))
    def values():
        data={k:b.get("1.0","end-1c") for k,b in widgets.items()}
        if local_role.get():data["local_role"]=True
        return data
    baseline=values()
    def save_draft(data):
        nonlocal baseline
        if draft.exists() and not messagebox.askyesno("草稿","替换当前用户的本地草稿？",default="no",parent=app):
            return False
        save_json(draft,data)
        baseline=data
        return True

    def close():
        data=values()
        if data!=baseline:
            choice=messagebox.askyesnocancel("尚未保存","关闭前保存本机草稿？选择否将放弃本次修改。",default="cancel",parent=app)
            if choice is None:
                return
            if choice:
                try:
                    if not save_draft(data):
                        return
                except Exception as exc:
                    messagebox.showerror("草稿保存失败，已保留表单",str(exc),parent=app)
                    return
        app.destroy()
    app.protocol("WM_DELETE_WINDOW",close)

    def act(action):
        nonlocal baseline
        try:
            data=values()
            if action=="保存草稿":
                if save_draft(data):
                    messagebox.showinfo("草稿","已保存到本机，未提交",parent=app)
            elif action=="读取草稿":
                if not draft.exists():
                    raise ValueError("当前用户没有本机草稿")
                if draft.resolve()!=draft or not draft.is_file() or draft.stat().st_nlink!=1:
                    raise ValueError("草稿路径异常")
                saved=json.loads(draft.read_bytes())
                if (not isinstance(saved,dict) or set(saved)-{"local_role"}!=set(FIELDS)
                        or type(saved.get("local_role",False)) is not bool
                        or any(not isinstance(saved[k],str) or chr(0) in saved[k] for k in FIELDS)):
                    raise ValueError("草稿字段不完整或格式异常，原表单已保留")
                for k in FIELDS:saved[k].encode("utf-8")
                if not messagebox.askyesno("读取草稿","用草稿替换表单内容？",default="no",parent=app):return
                for k,b in widgets.items():
                    b.delete("1.0","end"); b.insert("1.0",saved[k])
                local_role.set(saved.get("local_role",False))
                baseline=values()
            else:
                check_worker(actor,normalize(data)["worker"])
                preview=tk.Toplevel(app)
                preview.title("确认提交 · 不授予执行权限")
                text=tk.Text(preview,width=74,height=23,wrap="word")
                preview.columnconfigure(0,weight=1)
                preview.rowconfigure(0,weight=1)
                text.grid(row=0,column=0,columnspan=3,sticky="nsew")
                scroll=ttk.Scrollbar(preview,command=text.yview)
                scroll.grid(row=0,column=3,sticky="ns")
                text.configure(yscrollcommand=scroll.set)
                preview.minsize(440,240)
                mode=("允许本机角色提交文本。角色名由提交者填写，系统不验证其身份。请单独核实来源并验收。"
                      if data.get("local_role") else "本机角色提交已关闭。由已接入的工作流提交交付。")
                text.insert("1.0","验收人 "+actor+"\n范围 v1 · deliverables\n生成待交接记录，不自动派发。\n"+mode+"\n\n"+
                            "\n\n".join(label+"\n"+data[k].strip() for k,label in FIELDS.items()))
                text.configure(state="disabled")
                def confirm():
                    nonlocal baseline
                    preview.destroy()
                    try:
                        def confirm_project(task,project):
                            return messagebox.askyesno("补录项目关联",
                                f"任务 {task} 已存在，当前未关联项目。\n"
                                f"是否关联到原提交的项目「{project}」？\n\n"
                                "如果之前主动解除过关联，请选否。不会重复创建任务。",
                                default="no",parent=app)
                        result=submit(var,data,actor,confirm_project=confirm_project)
                        baseline=data
                    except Exception as exc:
                        messagebox.showerror("请核对任务状态，不自动重试",str(exc),parent=app)
                        return
                    if on_locate is None:
                        messagebox.showinfo("提交回读",result,parent=app)
                    elif messagebox.askyesno("提交回读",result+"\n\n返回管理列表并打开该任务详情？"
                                              "\n将清除原筛选。选择否可留在表单继续编辑。",parent=app):
                        on_locate(data["task_id"].strip())
                        app.destroy()
                ttk.Button(preview,text="确认提交",command=confirm).grid(row=1,column=2,padx=12,pady=12)
                ttk.Button(preview,text="返回修改",command=preview.destroy).grid(row=1,column=1)
                preview.grab_set()
        except Exception as exc:
            messagebox.showerror("无法继续",str(exc))
    bar=ttk.Frame(ui)
    bar.grid(row=12,columnspan=2,sticky="e",pady=10)
    for action in ("读取草稿","保存草稿","预览提交"):
        ttk.Button(bar,text=action,command=lambda a=action:act(a)).pack(side="left",padx=4)
    app.update_idletasks()
    app.minsize(max(520,ui.winfo_reqwidth()-120),ui.winfo_reqheight())
    for box in multiline:
        box.configure(height=2)
    return widgets,act


if __name__=="__main__":
    import tkinter as tk
    app=tk.Tk()
    build_window(app,ROOT/"var")
    app.mainloop()
