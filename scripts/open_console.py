"""Manual fallback for users without an active desktop session."""
from pathlib import Path
import sys
import webbrowser
import os
import threading
import hashlib

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"plugins/nai-sidebar-preview"))
import desktop

def board_event(root, browse):
    """The first Windows process owns the event until process exit, including crashes."""
    import ctypes as ct
    from ctypes import wintypes as wt
    api=ct.WinDLL("kernel32",use_last_error=True)
    api.CreateEventW.argtypes=[ct.c_void_p,wt.BOOL,wt.BOOL,wt.LPCWSTR]
    api.CreateEventW.restype=wt.HANDLE
    api.SetEvent.argtypes=[wt.HANDLE]
    api.WaitForSingleObject.argtypes=[wt.HANDLE,wt.DWORD]
    api.WaitForSingleObject.restype=wt.DWORD
    key=hashlib.sha256(os.path.normcase(str(root)).encode()).hexdigest()
    ct.set_last_error(0)
    handle=api.CreateEventW(None,False,False,"Local\\NaiConsoles.Board."+key)
    error=ct.get_last_error()
    if not handle:
        raise ct.WinError(error)
    if error==183:  # ERROR_ALREADY_EXISTS
        if browse and not api.SetEvent(handle):
            raise ct.WinError(ct.get_last_error())
        print("本机看板已运行，请保留原服务窗口。")
        raise SystemExit(0)

    def listen(url):
        while api.WaitForSingleObject(handle,0xffffffff)==0:
            if browse:
                webbrowser.open(url)
    return listen


if __name__ == "__main__":
    if "--standalone" in sys.argv:
        root,port=Path(__file__).resolve().parents[1],0
    else:
        root, port = desktop.settings()
    if root != Path(__file__).resolve().parents[1]:
        raise SystemExit("当前目录与主控台配置不一致")
    browse="--no-browser" not in sys.argv
    listener=board_event(root,browse) if os.name=="nt" and port==0 else None
    sys.path.insert(0,str(root/"web-board"))
    from console_host import Console, LocalServer
    url=f"http://127.0.0.1:{port}/"
    try:
        server=LocalServer(("127.0.0.1",port),Console)
    except OSError:
        if desktop.read().get("product")!="NaiConsoles":
            raise SystemExit("端口不可用或数据异常，请检查主控台配置")
        if "--no-browser" not in sys.argv:
            webbrowser.open(url)
    else:
        url=f"http://127.0.0.1:{server.server_port}/"
        print(url, "按 Ctrl+C 停止手动启动的服务",flush=True)
        with server:
            if listener and browse:
                threading.Thread(target=listener,args=(url,),daemon=True).start()
            if browse:
                webbrowser.open(url)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
