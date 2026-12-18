"""Test trusted local Windows package with the installed Codex app-server, without a thread."""
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile


def probe(exe, env, home, linked):
    with subprocess.Popen([exe,"app-server","--stdio"],cwd=home,env=env,
                          stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL) as proc:
        messages=queue.Queue()
        def reader():
            for line in proc.stdout:
                messages.put(json.loads(line))
            messages.put(None)
        threading.Thread(target=reader,daemon=True).start()
        def request(i,method,**params):
            msg=dict(jsonrpc="2.0",method=method,params=params)
            if i is not None:
                msg["id"]=i
            proc.stdin.write(json.dumps(msg).encode()+b"\n")
            proc.stdin.flush()
            if i is None:
                return
            deadline=time.monotonic()+45
            while True:
                remaining=deadline-time.monotonic()
                if remaining<=0:
                    raise TimeoutError(method)
                try:
                    message=messages.get(timeout=remaining)
                except queue.Empty:
                    raise TimeoutError(method) from None
                if message is None:
                    raise RuntimeError("Host closed during "+method)
                if message.get("id")==i and "method" not in message:
                    if "error" in message:
                        raise RuntimeError(method+" "+str(message["error"])[:260])
                    return message["result"]
        try:
            request(1,"initialize",clientInfo=dict(name="nai_local_test",version="1.0"),
                    capabilities=dict(experimentalApi=True))
            request(None,"initialized")
            plugins=request(2,"plugin/list",marketplaceKinds=["local"],cwds=[str(home)])
            markets=[m for m in plugins["marketplaces"] if m["name"]=="nai-desktop-local"]
            result=request(3,"mcpServerStatus/list")
            servers={s["name"]:s for s in result["data"]}
            if not linked:
                if markets or {"control_console","nai_sidebar_preview"} & servers.keys():
                    raise RuntimeError("Registration survived disconnect")
                print("PASS: disconnected host has no NaiConsoles registration")
                return
            market,=markets
            plugin,=market["plugins"]
            if plugin["name"]!="nai-sidebar-preview" or not plugin["installed"] or not plugin["enabled"]:
                raise RuntimeError("Sidebar not enabled")
            detail=request(5,"plugin/read",marketplacePath=market["path"],pluginName=plugin["name"])
            if detail["plugin"]["mcpServers"]!=["nai_sidebar_preview"]:
                raise RuntimeError("Host failed to discover sidebar MCP")
            if set(servers["control_console"]["tools"])!={"workflow_list","workflow_status"}:
                raise RuntimeError("Unexpected console tools")
            side=servers["nai_sidebar_preview"]
            if set(side["tools"])!={"open_nai_console_preview"}:
                raise RuntimeError("Unexpected sidebar tools")
            uri="ui://nai-sidebar-preview/home"
            resource=request(4,"mcpServer/resource/read",server=side["name"],uri=uri)
            page,=resource["contents"]
            if (page["uri"]!=uri or page["mimeType"]!="text/html;profile=mcp-app" or
                page["text"]!=(home/"plugins/nai-sidebar-preview/ui/index.html").read_text("utf8")):
                raise RuntimeError("Host returned unexpected UI")
            print("PASS: Codex discovered plugin, read-only tools and exact installed UI")
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise


def run(archive, previous=None):
    exe=shutil.which("codex.exe")
    print(subprocess.check_output([exe,"--version"],text=True).strip())
    scratch=Path(__file__).resolve().parents[1]/".scratch"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        base=Path(tmp).resolve()
        home=base/"奈 测试"
        source=base/"archive"
        profile=base/"isolated"
        profile.mkdir()
        env={k:v for k,v in os.environ.items() if k.upper() in
             ("SYSTEMROOT","COMSPEC","TEMP","TMP","USERPROFILE","LOCALAPPDATA","APPDATA","PATHEXT","WINDIR")}
        env.update(CODEX_HOME=str(profile),PATH=str(Path(exe).parent)+os.pathsep+str(Path(os.environ["SystemRoot"])/"System32"))
        with zipfile.ZipFile(archive) as z:
            z.extractall(source)
        def call(script,action):
            subprocess.run([source/"runtime/python.exe","-B","-X","utf8",source/"scripts"/script,
                            action,"--root",home],cwd=source,env=env,check=True,timeout=60,stdout=subprocess.DEVNULL)
        def version(root):
            return json.loads((root/"nai-release.json").read_bytes())["version"]
        candidate=source
        if previous:
            source=base/"previous"
            with zipfile.ZipFile(previous) as z:
                z.extractall(source)
            old=version(source)
            if old==version(candidate):
                raise ValueError("Expected distinct builds")
            call("windows_setup.py","install")
            call("desktop_link.py","connect")
            call("desktop_link.py","disconnect")
            source=candidate
        def cycle(action,expected):
            if action:
                call("windows_setup.py",action)
            if version(home)!=expected:
                raise RuntimeError("Version switch failed")
            print("Probing",action or "relocated",expected,flush=True)
            call("desktop_link.py","connect")
            if tuple(map(int,version(candidate).split("."))) >= (0,4,36):
                entry=profile/"plugins/cache/nai-desktop-local/nai-sidebar-preview"/expected/"mcp.json"
                entry.unlink()
                call("desktop_link.py","connect")
                if not entry.is_file():
                    raise RuntimeError("Missing cache not recovered")
            probe(exe,env,home,True)
            call("desktop_link.py","disconnect")
        cycle("install",version(candidate))
        if previous:
            cycle("rollback",old)
            cycle("install",version(candidate))
            moved=base/"移动 后"
            home.rename(moved)
            home=moved
            cycle(None,version(candidate))
        probe(exe,env,home,False)


if __name__=="__main__":
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive",type=Path)
    parser.add_argument("--previous",type=Path)
    args=parser.parse_args()
    run(args.archive,args.previous)
