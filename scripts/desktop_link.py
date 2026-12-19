"""Optional offline installer action. Only manage an explicitly linked Codex home."""
import argparse
import json
import os
import re
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import tomllib
import uuid

import windows_setup as setup

MARKET = "nai-desktop-local"
PLUGIN = "nai-sidebar-preview"
KEY = PLUGIN + "@" + MARKET
SERVER = "control_console"


def create_market(root, market, python, sidebar_only=False):
    market.mkdir()
    plugin = market/"plugins"/PLUGIN
    installed=root/"plugins"/PLUGIN
    # Codex reads .codex-plugin/plugin.json. Run the installed copy so cwd
    # and the entry point do not depend on placeholder expansion by the host.
    (plugin/".codex-plugin").mkdir(parents=True)
    (plugin/"ui").mkdir()
    shutil.copyfile(installed/"ui/icon.svg",plugin/"ui/icon.svg")
    info=json.loads((installed/"plugin.json").read_bytes())
    manifest=dict(name=PLUGIN,version=info["version"],description=info["description"],
                  interface=info["extensions"]["com.openai"]["interface"],mcpServers="./mcp.json")
    (plugin/".codex-plugin/plugin.json").write_text(json.dumps(manifest),encoding="utf-8")
    data=json.loads((installed/"mcp.json").read_bytes())
    server=data["mcpServers"]["nai_sidebar_preview"]
    server.update(command=python,cwd=str(installed),
                  args=[arg.replace("${PLUGIN_ROOT}",installed.as_posix()) for arg in server["args"]])
    if sidebar_only:
        # A stale sidebar process must not fall back to another control_console.
        server["args"].append("--sidebar-only")
    (plugin/"mcp.json").write_text(json.dumps(data),encoding="utf-8")
    index = market/".agents/plugins/marketplace.json"
    index.parent.mkdir(parents=True)
    index.write_text(json.dumps(dict(name=MARKET, interface=dict(displayName="奈主控台 本机版"),
        plugins=[dict(name=PLUGIN, source=dict(source="local", path="./plugins/"+PLUGIN),
                      policy=dict(installation="AVAILABLE", authentication="ON_INSTALL"),
                      category="Productivity")])), encoding="utf-8")


def check_files(root, home, market, server, repair=False):
    python = str(root/"runtime/python.exe")
    if ((server is not None and server["command"] != python) or market.parent != root/"var" or
            not market.name.startswith("desktop-market-")):
        raise setup.UserNotice("安装位置已变化，请断开后重新连接。")
    missing = []
    with tempfile.TemporaryDirectory() as tmp:
        expected = Path(tmp)/"market"
        create_market(root, expected, python, sidebar_only=server is None)
        plugin = expected/"plugins"/PLUGIN
        version = json.loads((plugin/".codex-plugin/plugin.json").read_bytes())["version"]
        cache = home/"plugins/cache"/MARKET/PLUGIN/version
        for src, dest in [(expected, market), (plugin, cache)]:
            for file in src.rglob("*"):
                if not file.is_file():
                    continue
                target = setup.safe(dest, file.relative_to(src))
                if not target.exists():
                    missing.append((file, target))
                elif target.read_bytes() != file.read_bytes():
                    raise setup.UserNotice(f"连接文件已被修改，保留原文件，请检查 {target}")
        if missing and not repair:
            raise setup.UserNotice("侧栏注册文件缺失，请检查 Codex 插件缓存。")
        for file, target in missing:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as out:
                out.write(file.read_bytes())
    return len(missing)


def retire_market(root, market, sidebar_only=False):
    """Remove only the recorded, unmodified local registration tree."""
    if market.parent!=root/"var" or not re.fullmatch(r"desktop-market-[a-f0-9]{32}",market.name):
        return False
    try:
        setup.safe(root,market.relative_to(root))
        if not market.exists():
            return True
        with tempfile.TemporaryDirectory() as tmp:
            reference=Path(tmp)/"market"
            create_market(root,reference,str(root/"runtime/python.exe"),sidebar_only)
            files=[]
            folders=[]
            expected={p.relative_to(reference) for p in reference.rglob("*")}
            # Enumerate only known directories. Never descend into extra folders.
            for relative in sorted(expected,key=lambda p:len(p.parts)):
                target=setup.safe(market,relative)
                source=reference/relative
                if source.is_dir():
                    if not target.is_dir():
                        return False
                    folders.append(target)
                elif not target.is_file() or target.stat().st_nlink!=1 or target.read_bytes()!=source.read_bytes():
                    return False
                else:
                    files.append(target)
            if {p.relative_to(market) for d in [market,*folders] for p in d.iterdir()}!=expected:
                return False
            for target in files:
                target.unlink()
            for folder in reversed(folders):
                folder.rmdir()
            market.rmdir()
            return True
    except (OSError,ValueError,RuntimeError):
        return False


def link(root, connect, sidebar_only=False):
    root = root.resolve(strict=True)
    setup.verify(root)
    home = Path(os.environ.get("CODEX_HOME") or Path.home()/".codex").resolve(strict=True)
    config = home/"config.toml"
    receipt = setup.safe(root, "var/desktop-link.json")
    exe = shutil.which("codex.exe")
    if not exe:
        folder = Path(os.environ["LOCALAPPDATA"])/"OpenAI/Codex/bin"
        exe = max(folder.glob("*/codex.exe"), key=lambda p:p.stat().st_mtime, default=None)
    if not exe:
        raise setup.UserNotice("未找到 Codex CLI，请先安装并打开 Codex。")

    def run(*args):
        subprocess.run([exe,*args], env=dict(os.environ, CODEX_HOME=str(home)),
                       check=True, timeout=45, cwd=home)

    def read():
        cfg = tomllib.loads(config.read_text(encoding="utf-8-sig")) if config.exists() else {}
        plugins = cfg.get("plugins", {})
        servers = cfg.get("mcp_servers", {})
        return (None if sidebar_only else servers.get(SERVER),
                cfg.get("marketplaces", {}).get(MARKET), plugins.get(KEY),
                any(k.startswith(PLUGIN+"@") and k != KEY for k in plugins)
                or (sidebar_only and "nai_sidebar_preview" in servers))

    existing = receipt.exists()
    if existing:
        if not receipt.is_file() or receipt.stat().st_nlink != 1:
            raise setup.UserNotice("连接记录无效，已保留原配置。")
        state = json.loads(receipt.read_bytes())
        if not isinstance(state,dict):
            raise setup.UserNotice("连接记录无效，已保留原配置。")
        saved_mode = state.get("sidebar_only") is True
        if saved_mode:
            if (set(state)!={"home","market","sidebar_only","port"} or
                    type(state["port"]) is not int or not 0 < state["port"] < 65536):
                raise setup.UserNotice("侧栏连接记录无效，已保留原配置。")
        elif set(state)!={"home","market","server"} or not isinstance(state["server"],dict):
            raise setup.UserNotice("连接记录无效，已保留原配置。")
        if connect and saved_mode != sidebar_only:
            raise setup.UserNotice("已使用其他方式连接，请先断开原连接。")
        sidebar_only = saved_mode
        if Path(state["home"]) != home:
            raise setup.UserNotice("请使用最初连接时的 Codex 配置目录。")
        market = Path(state["market"])
        if market.parent != root/"var" or not re.fullmatch(r"desktop-market-[a-f0-9]{32}",market.name):
            raise setup.UserNotice("连接目录与本次安装不符，已保留原配置。")
        setup.safe(root,market.relative_to(root))
    elif not connect:
        return "本安装没有连接记录，保留所有配置。"
    else:
        if read() != (None,None,None,False):
            raise setup.UserNotice("已有同名服务、市场或侧栏，已保留原连接。")
        python = str(root/"runtime/python.exe")
        if not Path(python).is_file() or not (root/"var/workflow.sqlite3").is_file():
            raise setup.UserNotice("请先完成离线安装。")
        market = root/"var"/("desktop-market-"+uuid.uuid4().hex)
        create_market(root, market, python, sidebar_only)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port = sock.getsockname()[1]
        state = dict(home=str(home),market=str(market))
        if sidebar_only:
            state.update(sidebar_only=True,port=port)
        else:
            args = ["-X","utf8","-B",str(root/"plugins/control-console/server.py"),"--desktop-read-only"]
            for flag,path in [("project-root","."),("state","var/workflow.sqlite3"),
                              ("board-bindings","var/config/board-bindings.json"),
                              ("board-roles","var/board/roles.json"),("board-cli","web-board/submit_progress.py"),
                              ("dispatch-bindings","var/config/dispatch-bindings.json")]:
                args.extend(["--"+flag,str(root/path)])
            state["server"] = dict(command=python,args=args,
                                  env=dict(NAICONSOLES_BOARD_URL=f"http://127.0.0.1:{port}/api/progress"))
        with receipt.open("x",encoding="utf-8") as out:
            json.dump(state,out)

    market = Path(state["market"])
    server = state.get("server")
    complete = (not sidebar_only, True, True)
    def status():
        srv, store, plugin, conflict = read()
        if (srv not in (None,server) or plugin not in (None,{"enabled":True}) or
            (store is not None and (store.get("source_type")!="local" or
             Path(store["source"].removeprefix(chr(92)*2+"?"+chr(92))).resolve()!=market.resolve())) or (connect and conflict)):
            raise setup.UserNotice("连接配置与安装记录不符，已停止。请检查 Codex 配置。")
        return (srv is not None, store is not None, plugin is not None)

    def remove():
        commands = [(2,("plugin","remove",KEY)),(1,("plugin","marketplace","remove",MARKET))]
        if not sidebar_only:
            commands.append((0,("mcp","remove",SERVER)))
        for i,cmd in commands:
            if status()[i]:
                run(*cmd)
        if any(status()):
            raise setup.UserNotice("未能完整断开，请重试。")
        receipt.unlink()
        return retire_market(root,market,sidebar_only)

    if not connect:
        cleaned=remove()
        return "已断开，重启桌面客户端后生效。"+("" if cleaned else "本地注册目录无法安全清理，请核对 "+str(market))
    if status() == complete:
        count = check_files(root, home, market, server, repair=True)
        if count:
            check_files(root, home, market, server)
            return f"已补齐 {count} 个侧栏文件，请重启桌面客户端。"
        return "已连接。"
    if existing:
        raise setup.UserNotice("连接不完整，请先运行 Disconnect.cmd 再重新连接。")
    try:
        if not sidebar_only and not status()[0]:
            run("mcp","add",SERVER,"--env","NAICONSOLES_BOARD_URL="+server["env"]["NAICONSOLES_BOARD_URL"],
                "--",server["command"],*server["args"])
        if not status()[1]:
            run("plugin","marketplace","add",str(market))
        if not status()[2]:
            run("plugin","add",KEY)
        if status() != complete:
            raise setup.UserNotice("注册不完整")
        check_files(root, home, market, server)
    except Exception:
        remove()
        raise
    return "连接成功，请重启桌面客户端。"


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("action",choices=["connect","disconnect"])
    parser.add_argument("--root",type=Path)
    parser.add_argument("--sidebar-only",action="store_true",
                        help="仅连接侧栏，保留现有主控服务。断开时自动识别原连接方式。")
    parser.add_argument("--confirm",action="store_true")
    opts=parser.parse_args()
    if opts.sidebar_only and opts.action!="connect":
        parser.error("--sidebar-only 仅用于 connect，disconnect 自动识别原连接方式。")
    if not opts.root:
        default=Path(os.environ["LOCALAPPDATA"])/"NaiConsoles"
        opts.root=setup.choose_installation(default,opts.action) if opts.confirm else default
        if opts.root is None:raise SystemExit()
    if opts.confirm:
        from tkinter import messagebox
        action=("仅连接本机侧栏到" if opts.sidebar_only else "连接本机任务服务和侧栏到") if opts.action=="connect" else "断开本次安装与"
        if not messagebox.askyesno("奈主控台",f"{action} Codex 的关联？\n{opts.root}\n将修改当前用户的 Codex 配置。",default="no"):
            raise SystemExit()
    title="奈主控台 · 连接未完成" if opts.action=="connect" else "奈主控台 · 断开未完成"
    print(setup.run_action(opts.confirm,title,opts.root,link,opts.root,opts.action=="connect",opts.sidebar_only))

