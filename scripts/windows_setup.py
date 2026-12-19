"""Windows local program installer. The var directory never belongs to the program manifest."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

SOURCE=Path(__file__).resolve().parents[1]
MANIFEST="nai-release.json"
GROUPS={
    "": "NaiConsoles.cmd NewTask.cmd ReviewTask.cmd OpenBoard.cmd",
    "docs": "desktop.md",
    "scripts": "manage_console.py new_task.py review_task.py backup_local.py task_project.py configure_local.py open_console.py install_sidebar.ps1 windows_setup.py",
    "plugins/control-console": "server.py board_readback.py board_sync.py client.py execution_control.py thread_dispatch.py",
    "plugins/nai-sidebar-preview":"desktop.py server.py plugin.json mcp.json ui/icon.svg ui/index.html",
    "tools/workflow-runtime":"workflow_agent_executor.py workflow_application.py workflow_context_packet.py workflow_dispatch.py workflow_native_entry.py workflow_native_runner.py workflow_runtime.py workflow_service.py workflow_supervisor.py",
    "tools/workflow-quality":"read_coordination_delta.py",
    "web-board":"app.js board_runner.py board_task_recovery.py board-state.js console_host.py index.html progress_store.py serve.py styles.css submit_progress.py task_projects.py",
    "web-board/vendor":"jkanban.min.css jkanban.min.js LICENSE-dragula LICENSE-jkanban PROVENANCE.json",
}
LEGACY_FILES=sorted((Path(folder)/name).as_posix() for folder,names in GROUPS.items() for name in names.split())


RETIRED={"plugins/control-console/"+n+".py" for n in ("client","execution_control")}
RETIRED.update({"web-board/board_runner.py","web-board/board_task_recovery.py"})
RETIRED.update("tools/workflow-runtime/workflow_"+n+".py" for n in
               ("agent_executor","application","context_packet","dispatch","native_entry","native_runner","service","supervisor"))
PREVIEW_FILES=sorted(set(LEGACY_FILES)-RETIRED)
FILES=sorted([*PREVIEW_FILES,"plugins/art-review/art_review.py"])


def managed_files(metadata):
    files=metadata.get("files") if isinstance(metadata,dict) else None
    if isinstance(files,dict):
        for allowed in (FILES,PREVIEW_FILES,LEGACY_FILES):
            if sorted(files)==allowed:
                return allowed
    raise ValueError("程序文件清单不受支持")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def describe(root,names=FILES):
    for name in names:
        safe(root,name)
    version=json.loads((root/"plugins/nai-sidebar-preview/plugin.json").read_bytes())["version"]
    result=dict(product="NaiConsoles",version=version,files={name:sha(root/name) for name in names})
    runtime=safe(root,"runtime")
    if runtime.exists():
        files={}
        for item in runtime.rglob("*"):
            rel=item.relative_to(root).as_posix()
            safe(root,rel)
            if item.is_file():
                files[rel]=sha(item)
        if "runtime/python.exe" not in files:
            raise ValueError("运行环境不完整")
        result["runtime"]=files
    return result


def python_for(root):
    return str(root/"runtime/python.exe") if (root/"runtime").exists() else sys.executable


def verify(root):
    metadata=json.loads((root/MANIFEST).read_bytes())
    if metadata!=describe(root,managed_files(metadata)):
        raise ValueError("程序文件校验失败，请保留原目录并核对本地修改")
    return metadata


def release_identity(root):
    """Return a verified desktop version/build label without reading user data."""
    try:
        metadata=verify(root)
        encoded=json.dumps(metadata,ensure_ascii=False,sort_keys=True,separators=(",",":"))
        build=hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:12]
        return f"{metadata['version']}（构建 {build}）",metadata
    except (OSError,ValueError,KeyError,TypeError):
        return "未知（清单或程序文件无法核验）",None


def install_confirmation(root,source):
    """Describe the verified source and installed builds and any retired board entry."""
    if not (root/MANIFEST).exists() and not root.exists():
        installed_label="无受管版本（新目录）"
        installed=None
    else:
        installed_label,installed=release_identity(root)
    target_label,target=release_identity(source)
    message=(f"安装或更新到 {root}\n"
             f"本机桌面版：{installed_label}\n"
             f"目标桌面版：{target_label}\n"
             "请先关闭使用本程序的窗口。保留业务数据和独立插件设置。")
    old_board_entries={"web-board/board_runner.py","web-board/board_task_recovery.py"}
    if installed is not None and target is not None:
        removed=sorted((set(managed_files(installed)) & old_board_entries)-set(managed_files(target)))
        if removed:
            paths="\n".join(f"  {name}" for name in removed)
            message+=("\n\n升级提示：目标版本会移出本机清单中的旧入口：\n"
                      f"{paths}\n"
                      "若登录计划任务指向这些安装目录路径，请先取消并核对计划任务动作。"
                      "安装器不会自动修改系统计划任务。")
    return message


def move_program_file(source,target,*,replace=False,migrating=False):
    """Retry only the individual Windows rename, never the maintenance operation."""
    delays=iter((0.05,0.1,0.2,0.4,0.8))
    while True:
        try:
            if replace:
                os.replace(source,target)
            else:
                source.rename(target)
            return
        except OSError as exc:
            code=getattr(exc,"winerror",None)
            # The verification process just exited. Windows can still hold the
            # staged interpreter open briefly. Never replace a migration target.
            if migrating and (target.exists() or target.is_symlink()):
                raise
            directory_move=(not replace and (migrating or source.name==target.name=="runtime")
                            and source.is_dir() and not target.exists())
            if code not in (32,33) and not (code==5 and (directory_move or (replace and target.is_file()))):
                raise
            delay=next(delays,None)
            if delay is None:
                exc.add_note("请检查文件写入权限和占用情况。" if code==5 else "文件仍被占用，请关闭相关窗口和使用此目录的程序后再试。")
                raise
            time.sleep(delay)


def write(path,value):
    tmp=path.with_name(path.name+"."+uuid.uuid4().hex+".tmp")
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding="utf-8")
    try:
        move_program_file(tmp,path,replace=True)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def safe(root,name):
    path=root/name
    if path.resolve()!=path or path.is_symlink():
        raise ValueError("拒绝链接路径 "+name)
    return path


def user_guide(version,bundled):
    runtime=("已内置 Windows x64 专用 Python 3.14 和 Tcl/Tk，无需另装 Python。"
             if bundled else "需要 Python 3.11+，请包含 Tk 并加入 PATH。")
    sections=[f"奈主控台 {version}  |  Windows 内测候选\n{runtime}",
              "首次安装\n完整解压后双击 Install.cmd，记下所选安装目录。默认目录为 %LOCALAPPDATA%\\NaiConsoles。\n"
              "新目录会使用独立的空数据库。已有工程请先看下方的升级或迁移说明。",
              "日常使用  |  从安装目录打开\n"
              "NaiConsoles.cmd  管理任务、提交文本、验收、管理项目与备份\n"
              "NewTask.cmd      新建任务\nReviewTask.cmd   验收当前用户负责的交付\n"
              "OpenBoard.cmd    在浏览器查看本机概览。独立模式使用动态端口，关闭服务窗口即结束。\n"
              "只在可信本机使用。默认安装不改 Codex 设置，不自动派发任务。",
              "首次交付\n新建任务时勾选「允许本机角色提交文本」，在任务详情点击「提交文本」。\n"
              "角色身份自报。请验收人独立核实来源，再点击「核对交付」。按 F1 可查看完整操作说明。"]
    if bundled:
        sections.append("可选连接  |  从解压目录打开\n接入 Codex 需要本机 Codex CLI。已有协作插件时请选择 ConnectSidebar.cmd，仅连接侧栏。\n"
                        "需要同时注册只读任务查询时可运行 Connect.cmd。选择安装目录并重启客户端。\n"
                        "在本机管理的「插件」中启用美术审核后，从侧栏「插件」进入本机审核台。\n"
                        "已连接的用户在升级、回退或卸载前先运行 Disconnect.cmd 并退出客户端，升级或回退后重新连接。")
    sections.append("维护  |  从解压目录打开\n先在本机管理中备份数据，再关闭相关窗口。\n"
                    "升级用新版 Install.cmd 选择原安装目录。Rollback.cmd 回退程序版本，不恢复旧数据。\n"
                    "Uninstall.cmd 移出主程序，保留 var、历史副本和自有文件。请勿将这些目录或备份随安装包转发。")
    if bundled:
        sections.append("迁移到新目录\n运行 Migrate.cmd，选择同一 Windows 用户创建的加密备份，再选新目录的上级目录。\n"
                        "原安装和连接保持不变。后续连接或维护时请选择迁移后的目录。")
    sections.append("维护中断\n从同一解压包重新运行原命令，选择原安装目录。即使启动文件暂时缺失，也请勿删除 .nai-history 或 var。\n"
                    "若提示本次操作未执行，请先核对恢复结果。遇到本地改动提示请保留现场。")
    if bundled:
        sections.append("第三方声明  |  安装前可直接阅读\n"
                        "runtime/LICENSE.txt 包含 Windows 构建附加条件。\n"
                        "web-board/vendor 目录内有 LICENSE-jkanban 和 LICENSE-dragula。\n"
                        "安装后按 F1 在章节中选择「第三方声明」相关条目。本包仅供内部测试，请勿转发。")
    return "\n\n".join(sections)+"\n"


def package(source,output,bundled=False):
    if output.exists():
        raise FileExistsError(output)
    output.mkdir(parents=True)
    for name in FILES:
        target=output/name
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(safe(source,name),target)
    if bundled:
        from private_runtime import bundle
        bundle(output/"runtime")
        for name in FILES:
            if name.endswith(".cmd"):
                cmd=output/name
                cmd.write_text(cmd.read_text(encoding="ascii").replace("python -X",r'"%~dp0runtime\python.exe" -X'),encoding="ascii")
    manifest=describe(output)
    write(output/MANIFEST,manifest)
    verify(output)
    (output/"使用说明.txt").write_text(user_guide(manifest["version"],bundled),encoding="utf-8-sig")
    for cmd,action in (("Install","install"),("Uninstall","uninstall"),("Rollback","rollback")):
        (output/(cmd+".cmd")).write_text('@echo off\ncd /d "%~dp0"\npython -X utf8 -B scripts/windows_setup.py '+action+' --confirm\nset "nai_exit=%errorlevel%"\npause\nexit /b %nai_exit%\n',encoding="ascii")


    if bundled:
        (output/"Migrate.cmd").write_text('@echo off\ncd /d "%~dp0"\n"%~dp0runtime\\python.exe" -X utf8 -B scripts/windows_setup.py migrate\npause\n',encoding="ascii")
        shutil.copyfile(source/"scripts/desktop_link.py",output/"scripts/desktop_link.py")
        for name in ("Connect","Disconnect","ConnectSidebar"):
            action="connect --sidebar-only" if name=="ConnectSidebar" else name.lower()
            (output/(name+".cmd")).write_text('@echo off\ncd /d "%~dp0"\n"%~dp0runtime\\python.exe" -X utf8 -B scripts/desktop_link.py '+action+' --confirm\nset "nai_exit=%errorlevel%"\npause\nexit /b %nai_exit%\n',encoding="ascii")
        for cmd in ("Install","Uninstall","Rollback"):
            path=output/(cmd+".cmd")
            path.write_text(path.read_text(encoding="ascii").replace("python -X",r'"%~dp0runtime\python.exe" -X'),encoding="ascii")



def check_program(root):
    subprocess.run([python_for(root),"-B","-X","utf8","-c",
        "import tkinter,sys; sys.path.insert(0,'scripts'); import manage_console,review_task,backup_local; "
        "sys.path.insert(0,'plugins/nai-sidebar-preview'); import desktop"],
        cwd=root,check=True,timeout=30)


def configure(root):
    cmd=[python_for(root),"-B","-X","utf8",str(root/"scripts/configure_local.py"),"--root",str(root)]
    subprocess.run(cmd,cwd=root,check=True,stdout=subprocess.PIPE,timeout=30)
    subprocess.run(cmd+["--check"],cwd=root,check=True,stdout=subprocess.PIPE,timeout=30)
    if not (root/"var/workflow.sqlite3").is_file():
        raise RuntimeError("数据库未初始化")


@contextmanager
def maintenance_lock(root):
    # The OS releases the lock on process exit. Never unlink a shared lock file.
    with safe(root,".nai-maintenance.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name=="nt":
                import msvcrt
                msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except (PermissionError,BlockingIOError) as exc:
            raise RuntimeError("无法独占安装目录，请等待其他维护操作结束后重试。") from exc
        yield


def deploy(source,root,action):
    root=root.absolute()
    if root.resolve()!=root or root==root.parent or source.resolve()==root:
        raise ValueError("安装路径无效")
    if action not in ("install","rollback","uninstall"):
        raise ValueError("不支持的维护操作")
    root.mkdir(parents=True,exist_ok=True)
    with maintenance_lock(root):
        return deploy_locked(source,root,action)


def matches_program(base,name,metadata):
    item=safe(base,name)
    if name=="runtime":
        if not item.is_dir():
            return False
        actual={}
        for entry in item.rglob("*"):
            rel=entry.relative_to(base).as_posix()
            if safe(base,rel).is_file():
                actual[rel]=sha(entry)
        return actual==metadata.get("runtime")
    if name==MANIFEST:
        return item.is_file() and json.loads(item.read_bytes())==metadata
    return item.is_file() and sha(item)==metadata["files"].get(name)


class RecoveredSwitch(str):
    """Maintenance stopped after recovery. The requested action did not run."""


def recover_switch(root,journal,pointer):
    state=json.loads(journal.read_bytes())
    ident=str(uuid.UUID(state["id"]))
    backup=safe(root,".nai-history/"+ident)
    old,new=state["old"],state["new"]
    incoming=managed_files(new) if new is not None else []
    if old is None:
        if not incoming:
            raise ValueError("安装记录不完整")
        marker=root/"var/desktop-release.json"
        if (sha(pointer) if pointer.exists() else None)!=state["pointer"]:
            raise ValueError("回退记录发生变化，请保留现场")
        if marker.exists() and marker.read_bytes().hex()!=state["marker"]:
            if json.loads(marker.read_bytes())!=state["next_marker"] or verify(root)!=new:
                raise ValueError("安装标记或文件发生变化，请保留现场")
            journal.unlink()
            return RecoveredSwitch("安装已完成并通过校验，本次操作未执行")
        if not marker.exists() and state["marker"] is not None:
            raise ValueError("原版本标记丢失，请保留现场")
        pending=[]
        for name in incoming+[MANIFEST,"runtime"]:
            live=safe(root,name)
            if live.exists():
                if not matches_program(root,name,new):
                    raise ValueError("检测到本地改动，停止恢复 "+name)
                pending.append(name)
        discard=journal.parent/str(uuid.uuid4())
        discard.mkdir()
        for name in pending:
            (discard/name).parent.mkdir(parents=True,exist_ok=True)
            move_program_file(root/name,discard/name)
        journal.unlink()
        return RecoveredSwitch("安装中断，已移出未完成的程序并保留数据，请重新安装")
    if pointer.exists() and json.loads(pointer.read_bytes())["id"]==ident:
        # Publishing the history pointer commits the switch.
        if verify(backup)!=old or (new and verify(root)!=new):
            raise ValueError("中断后的版本校验失败，请保留原目录")
        journal.unlink()
        return RecoveredSwitch("上次维护已提交并完成校验，本次操作未执行，请确认版本后再操作")
    if (sha(pointer) if pointer.exists() else None)!=state["pointer"]:
        raise ValueError("回退记录发生变化，请保留现场")
    pending=[]
    for name in sorted(set(managed_files(old)) | set(incoming))+[MANIFEST,"runtime"]:
        saved=safe(backup,name)
        live=safe(root,name)
        expected=name==MANIFEST or name in old["files"] or (name=="runtime" and "runtime" in old)
        if expected and not matches_program(backup if saved.exists() else root,name,old):
            raise ValueError("原版本不完整，保留现场 "+name)
        if saved.exists() and not expected:
            raise ValueError("回退目录异常")
        if saved.exists() or not expected:
            if live.exists() and (not new or not matches_program(root,name,new)):
                raise ValueError("检测到本地改动，停止恢复 "+name)
            pending.append((live,saved,name))
    marker=root/"var/desktop-release.json"
    before=bytes.fromhex(state["marker"]) if state["marker"] is not None else None
    changed=(marker.read_bytes() if marker.exists() else None)!=before
    if changed and (not marker.exists() or json.loads(marker.read_bytes())!=state["next_marker"]):
        raise ValueError("版本标记已被修改，请保留现场")
    discard=journal.parent/str(uuid.uuid4())
    discard.mkdir()
    for live,saved,name in pending:
        if live.exists():
            (discard/name).parent.mkdir(parents=True,exist_ok=True)
            move_program_file(live,discard/name)
        if saved.exists():
            move_program_file(saved,live)
    if verify(root)!=old:
        raise ValueError("恢复校验失败")
    if changed:
        if before is None:
            marker.unlink()
        else:
            tmp=discard/"marker.tmp"
            tmp.write_bytes(before)
            move_program_file(tmp,marker,replace=True)
    journal.unlink()
    return RecoveredSwitch("上次维护中断，已恢复并校验原版本。本次操作未执行，请重新确认后再试")


def deploy_locked(source,root,action):
    for name in FILES+[MANIFEST,"var","var/config","var/board","var/workflow.sqlite3","var/desktop-release.json"]:
        safe(root,name)
    if safe(root,"var/desktop-link.json").exists():
        raise UserNotice("请先运行 Disconnect.cmd 并退出桌面客户端，再维护程序。")
    journal=safe(root,".nai-history/pending.json")
    pointer=safe(root,".nai-history/previous.json")
    if journal.exists():
        return recover_switch(root,journal,pointer)
    previous=(root/MANIFEST).exists()
    if previous:
        old=verify(root)
        if pointer.exists():
            uuid.UUID(json.loads(pointer.read_bytes())["id"])
    else:
        if action!="install" or (root/"runtime").exists() or any((root/name).exists() for name in FILES):
            raise ValueError("未找到受管理安装或目标包含同名文件")
    history=safe(root,".nai-history")
    if action=="rollback":
        ident=str(uuid.UUID(json.loads(pointer.read_bytes())["id"]))
        source=safe(root,".nai-history/"+ident)
    if action!="uninstall":
        new=verify(source)
        if previous and old==new:
            return "已是相同版本，未改动"
    history.mkdir(exist_ok=True)
    ident=str(uuid.uuid4())
    backup=history/ident
    moved=[]
    installed=[]
    names=managed_files(new)+[MANIFEST] if action!="uninstall" else []
    old_names=managed_files(old)+[MANIFEST]+(["runtime"] if "runtime" in old else []) if previous else []
    new_names=names+(["runtime"] if action!="uninstall" and "runtime" in new else [])
    for name in set(new_names)-set(old_names):
        if safe(root,name).exists():
            raise ValueError("目标包含同名文件 "+name)
    with tempfile.TemporaryDirectory(dir=history) as tmp:
        staging=Path(tmp)
        marker=root/"var/desktop-release.json"
        saved=staging/"previous-release.json"
        marker_changed=False
        if previous and action!="uninstall" and marker.exists():
            shutil.copyfile(marker,saved)
        if action!="uninstall":
            for name in names:
                (staging/name).parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(safe(source,name),staging/name)
            if "runtime" in new:
                shutil.copytree(source/"runtime",staging/"runtime")
            verify(staging)
            check_program(staging)
        next_marker=None if action=="uninstall" else dict(version=new["version"],release=str(uuid.uuid4()))
        write(journal,dict(id=ident,old=old if previous else None,new=None if action=="uninstall" else new,
                               pointer=sha(pointer) if pointer.exists() else None,
                               marker=marker.read_bytes().hex() if marker.exists() else None,
                               next_marker=next_marker))
        try:
            if previous:
                for name in old_names:
                    (backup/name).parent.mkdir(parents=True,exist_ok=True)
                    move_program_file(root/name,backup/name)
                    moved.append(name)
                verify(backup)
            if action!="uninstall":
                for name in new_names:
                    (root/name).parent.mkdir(parents=True,exist_ok=True)
                    move_program_file(staging/name,root/name)
                    installed.append(name)
                verify(root)
                if not previous:
                    configure(root)
                check_program(root)
                write(marker,next_marker)
                marker_changed=True
            if previous:
                write(pointer,dict(id=ident))
        except BaseException:
            if previous and pointer.exists() and json.loads(pointer.read_bytes()).get("id")==ident:
                raise
            for name in reversed(installed):
                move_program_file(root/name,staging/name)
            for name in reversed(moved):
                move_program_file(backup/name,root/name)
            if marker_changed:
                if saved.exists():
                    move_program_file(saved,marker,replace=True)
                else:
                    marker.unlink()
            journal.unlink()
            raise
        journal.unlink()
    if action=="uninstall":
        return "主程序已移出，保留 var 和本机回退副本"
    return "安装校验通过 "+new["version"]


def migrate(source,bundle,target,fingerprint):
    """Publish a new, independent installation. Never switch an existing user's connection."""
    import backup_local
    import configure_local
    from task_projects import load_projects
    from progress_store import load_roles
    target=target.absolute()
    bundle=bundle.resolve(strict=True)
    if (target.exists() or target.is_symlink() or target.resolve()!=target or not target.parent.is_dir()
            or target.is_relative_to(source) or target.is_relative_to(bundle)
            or any((p/MANIFEST).exists() or (p/"workflow.sqlite3").exists() for p in target.parents)):
        raise ValueError("请在安装和工作库目录以外选择全新的目标路径")
    if "runtime" not in verify(source):
        raise ValueError("迁移需要完整的离线安装包")
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        work=Path(temp)
        app=work/"app"
        var=app/"var"
        info=backup_local.verify(bundle,work/"data",expected_manifest=fingerprint,final_var=target/"var")
        deploy(source,app,"install")
        defaults=work/"defaults"
        var.rename(defaults)
        (work/"data").rename(var)
        config=var/"config"
        # Only project labels travel with the working data. Start all
        # executable configuration and publishing grants from clean defaults.
        restored=work/"restored-config"
        if config.exists():
            config.rename(restored)
        (defaults/"config").rename(config)
        projects=restored/"task-projects.json"
        if projects.is_file():
            shutil.copyfile(projects,config/projects.name)
        write(config/"control-console.mcp.json",configure_local.desktop_config(target,target/"runtime/python.exe"))
        shutil.copyfile(defaults/"desktop-release.json",var/"desktop-release.json")
        (var/"evidence").mkdir(exist_ok=True)
        load_projects(var)
        load_roles(var/"board/roles.json")
        if not configure_local.check(app)["ok"]:
            raise RuntimeError("迁移配置校验失败")
        verify(app)
        probe="""import console_host as host, sys
data=host.overview()
if data["health"]!="ok" or data["total"]!=int(sys.argv[1]):
    raise RuntimeError("Migrated database is unavailable")
"""
        subprocess.run([python_for(app),"-B","-X","utf8","-c",probe,str(info["tasks"])],
                       cwd=app,check=True,timeout=30)
        move_program_file(app,target,migrating=True)
    return info


def migrate_dialog():
    import backup_local
    from tkinter import filedialog,messagebox
    selected=filedialog.askdirectory(title="选择含 manifest 的加密备份目录",mustexist=True)
    if not selected:return
    bundle=Path(selected)
    info=backup_local.verify(bundle)
    parent=filedialog.askdirectory(title="选择新安装的上级目录（仅当前用户可访问）",mustexist=True)
    if not parent:return
    target=Path(parent).resolve()/("NaiConsoles-"+info["manifest_hash"][:10])
    text=(f'备份时间 {info["created"]}\n任务 {info["tasks"]} · 报告 {info["reports"]} · 证据 {info["artifacts"]}（含历史 {info["historical_artifacts"]}）\n'
          f'来源 {bundle}\n新安装目录 {target}\n保留原安装、任务、项目、岗位与报告。新安装重建本机连接配置，重置岗位发布绑定、执行服务、派发与控制器设置。不会连接 Codex。')
    if messagebox.askyesno("确认迁移到新目录",text,default="no"):
        migrate(SOURCE,bundle,target,info["manifest_hash"])
        messagebox.showinfo("迁移成功",f"请打开 {target / 'NaiConsoles.cmd'} 核对数据。原工作库仍保留。")


def choose_installation(default,action):
    from tkinter import filedialog,messagebox
    def managed(path):
        return (path/MANIFEST).is_file() or (path/".nai-history/pending.json").is_file()
    if action=="install" or managed(default):
        choice=messagebox.askyesnocancel("选择安装位置",
            f"使用默认目录？\n{default}\n选择「否」可指定迁移后的安装目录。",default="cancel")
        if choice is None:return None
        if choice:return default
    selected=filedialog.askdirectory(title="选择已安装或维护中断的主控台目录",mustexist=True)
    if not selected:return None
    root=Path(selected).resolve()
    if not managed(root) or root==SOURCE or (root/"Install.cmd").exists():
        raise ValueError("请选择已安装的主控台目录，不要选择解压包")
    return root


class UserNotice(RuntimeError):
    """Actionable message suitable for a desktop dialog."""


def run_action(confirm, title, root, action, *args):
    try:
        return action(*args)
    except UserNotice as error:
        if not confirm:
            raise
        from tkinter import messagebox
        print(error, file=sys.stderr)
        messagebox.showerror(title, f"{error}\n\n{root}")
        raise SystemExit(1) from None


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("action",choices=["install","rollback","uninstall","package","migrate"])
    parser.add_argument("--root",type=Path)
    parser.add_argument("--confirm",action="store_true")
    args=parser.parse_args()
    if args.action=="migrate":
        return migrate_dialog()
    if args.action=="package":
        if not args.root:parser.error("--root required")
        package(SOURCE,args.root.absolute())
        return
    if sys.version_info<(3,11):
        raise RuntimeError("需要 Python 3.11 或更新版本")
    root=args.root or Path(os.environ["LOCALAPPDATA"])/"NaiConsoles"
    if args.confirm:
        from tkinter import messagebox
        if args.root is None:
            root=choose_installation(root,args.action)
            if root is None:return
        labels={"install":"安装或更新","rollback":"回退程序","uninstall":"卸载主程序"}
        if args.action=="install":
            confirmation=install_confirmation(root,SOURCE)
        else:
            confirmation=(f"{labels[args.action]}到 {root}\n"
                         "请先关闭使用本程序的窗口。保留业务数据和独立插件设置。")
        if not messagebox.askyesno("奈主控台",confirmation,default="no"):
            return
    result=run_action(args.confirm,"奈主控台 · 维护未完成",root,deploy,SOURCE,root,args.action)
    print(result)
    print(root)
    if isinstance(result,RecoveredSwitch):
        if args.confirm:
            messagebox.showinfo("奈主控台",result)
        raise SystemExit(2)


if __name__=="__main__":
    main()
