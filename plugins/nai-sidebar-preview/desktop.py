"""Share a single loopback listener across desktop MCP processes."""
import hashlib
import os
import sys
import subprocess
import threading
import time
import tomllib
from pathlib import Path
from urllib.parse import urlsplit, urlencode
from http.client import HTTPConnection, HTTPException
import re
import json


PLUGIN_VERSION=json.loads(Path(__file__).with_name("plugin.json").read_bytes())["version"]


class VersionMismatch(ValueError):
    pass


def check_version(root):
    manifest=root/"nai-release.json"
    if manifest.exists():
        if manifest.resolve()!=manifest or not manifest.is_file():
            raise ValueError("Invalid installation manifest")
        release=json.loads(manifest.read_bytes())
        if not isinstance(release,dict) or release.get("product")!="NaiConsoles":
            raise ValueError("Invalid installation manifest")
        if release.get("version")!=PLUGIN_VERSION:
            raise VersionMismatch("侧栏缓存与安装版本不同，请退出桌面端，在对应安装包中断开后重新连接")


def sidebar_settings():
    """Get only a port from this installation. Never execute receipt data."""
    source = Path(__file__).absolute()
    root = source.parents[2]
    receipt = root/"var/desktop-link.json"
    if (source != root/"plugins/nai-sidebar-preview/desktop.py" or source.resolve(strict=True) != source
            or receipt.resolve(strict=True) != receipt or not receipt.is_file() or receipt.stat().st_nlink != 1):
        raise ValueError("Invalid sidebar installation")
    data = json.loads(receipt.read_bytes())
    if (not isinstance(data,dict) or set(data) != {"home","market","sidebar_only","port"}
            or data["sidebar_only"] is not True or type(data["port"]) is not int
            or not 0 < data["port"] < 65536):
        raise ValueError("Invalid sidebar receipt")
    market = Path(data["market"])
    if (market.parent != root/"var" or not re.fullmatch(r"desktop-market-[a-f0-9]{32}",market.name)
            or market.resolve(strict=True) != market or not market.is_dir()):
        raise ValueError("Invalid sidebar marketplace")
    state = root/"var/workflow.sqlite3"
    if not state.is_file():
        raise ValueError("Missing installation database")
    port = data["port"]
    return root, state, f"http://127.0.0.1:{port}/api/progress"


def control_settings():
    home = Path(os.getenv("CODEX_HOME") or Path.home()/".codex")
    with (home/"config.toml").open("rb") as file:
        config = tomllib.load(file)["mcp_servers"]["control_console"]
    args = config["args"]
    if (not isinstance(args,list) or not all(isinstance(a,str) for a in args)
            or any(a.startswith(("--state=","--project-root=")) for a in args)
            or args[-1:] in (["--project-root"],["--state"])):
        raise ValueError("Invalid configuration arguments")
    if args.count("--project-root") != 1 or args.count("--state") != 1:
        raise ValueError("Missing or duplicate root/state")
    root = Path(args[args.index("--project-root")+1])
    if not root.is_absolute():
        raise ValueError("Expected absolute root")
    root = root.resolve(strict=True)
    state = Path(args[args.index("--state")+1])
    if not state.is_absolute():
        if Path(config.get("cwd","")).resolve()!=root or not config.get("cwd"):
            raise ValueError("Ambiguous relative database")
        state = root/state
    return root, state, config["env"]["NAICONSOLES_BOARD_URL"]


def settings():
    root, state, endpoint = sidebar_settings() if "--sidebar-only" in sys.argv[1:] else control_settings()
    expected = root/"var/workflow.sqlite3"
    if state.resolve()!=expected or expected.resolve()!=expected:
        raise ValueError("Database does not belong to this installation")
    if expected.exists() and (not expected.is_file() or expected.stat().st_nlink!=1):
        raise ValueError("Invalid database file")
    host=root/"web-board/console_host.py"
    if host.resolve()!=host or not host.is_file():
        raise ValueError("Missing desktop host")
    url = urlsplit(endpoint)
    if not url.port or url.geturl()!=f"http://127.0.0.1:{url.port}/api/progress":
        raise ValueError("Invalid local endpoint")
    check_version(root)
    return root, url.port


_stop = threading.Event()
_thread = None


def run():
    """A private pipe ties the board child's lifetime to this MCP session."""
    try:
        root, port = settings()
    except VersionMismatch as exc:
        print(str(exc),file=sys.stderr)
        return
    except (KeyError, ValueError, IndexError, OSError, TypeError):
        print("主控台配置无效，请检查本机连接",file=sys.stderr)
        return
    failures = []
    while not _stop.is_set():
        try:
            with subprocess.Popen(
                [sys.executable, "-B", "-X", "utf8", str(root/"web-board/console_host.py"),
                 "--port", str(port), "--managed"],
                cwd=root, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),
            ) as child:
                while child.poll() is None:
                    if _stop.wait(0.1):
                        child.stdin.close()
                        child.wait()
                        return
                code = child.returncode
        except OSError:
            code = 1
        if code == 75:  # A validated deployment changed. Re-read the interpreter modules.
            try:
                check_version(root)
            except VersionMismatch as exc:
                print(str(exc),file=sys.stderr)
                return
            except (OSError,ValueError):
                print("升级后无法读取版本清单，请检查安装完整性后重启桌面端",file=sys.stderr)
                return
            continue
        now = time.monotonic()
        failures = [at for at in failures if now-at<60]
        failures.append(now)
        if len(failures)>3:
            print("Board stopped after repeated failures", file=sys.stderr)
            return
        _stop.wait(0.4 * 2**(len(failures)-1))


def start():
    global _thread
    _thread = threading.Thread(target=run, daemon=True)
    _thread.start()


def shutdown():
    _stop.set()
    if _thread:
        _thread.join(timeout=10)


def matches(data,root):
    return (isinstance(data,dict) and data.get("product")=="NaiConsoles"
            and type(data.get("schema_version")) is int and data["schema_version"]==1
            and data.get("host_version")==PLUGIN_VERSION
            and isinstance(data.get("instance"),str) and re.fullmatch("[a-f0-9]{32}",data["instance"])
            and data.get("installation")==hashlib.sha256(os.path.normcase(str(root)).encode()).hexdigest())


def read(filters=None):
    try:
        root, port = settings()
        query = urlencode(filters or {})
        mismatch={"error":"端口上的服务或版本与当前安装不符，请关闭旧版主控台或重新连接"}
        for attempt in range(5):
            conn=HTTPConnection("127.0.0.1",port,timeout=1)
            try:
                # Windows may time out the first connect while the managed child is starting.
                try:
                    conn.connect()
                except TimeoutError:
                    if attempt<3:
                        continue
                    raise
                conn.request("GET","/api/identity")
                response=conn.getresponse()
                if response.status!=200 or response.will_close or response.length is None or response.length>2048:
                    return mismatch
                try:
                    info=json.loads(response.read())
                except ValueError:
                    return mismatch
                if not matches(info,root) or conn.sock is None:
                    return mismatch
                # Never reconnect for the filtered request after checking the listener.
                conn.auto_open=0
                conn.sock.settimeout(2)
                conn.request("GET","/api/console?"+query,headers={"Connection":"close"})
                res=conn.getresponse()
                if res.status==503:
                    return {"error":"数据读取失败，请检查数据库和岗位配置"}
                if res.status!=200:
                    return {"error":"主控台查询失败，请核对筛选条件"}
                data=json.loads(res.read())
                if not matches(data,root) or data["instance"]!=info["instance"]:
                    return mismatch
                data["url"]=f"http://127.0.0.1:{port}/"
                return data
            except TimeoutError:
                return {"error":"主控台响应超时，请检查端口占用后刷新"}
            except (OSError,HTTPException):
                time.sleep(.15)
            finally:
                conn.close()
    except VersionMismatch as exc:
        return {"error":str(exc)}
    except (KeyError, ValueError, IndexError, OSError, TypeError):
        return {"error":"请检查主控台 MCP 配置与本机路径"}
    return {"error":"主控台未连接，请检查服务或端口占用后刷新"}
