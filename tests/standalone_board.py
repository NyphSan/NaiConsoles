"""Check standalone board ownership with actual processes, intercept only browser navigation."""
import json
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.request import ProxyHandler,build_opener

PROBE="""import runpy,sys,webbrowser
from pathlib import Path
log=Path(sys.argv[1])
def open_url(url):
    with log.open("a",encoding="utf8") as stream:
        print(url,file=stream)
    return True
webbrowser.open=open_url
sys.argv=["scripts/open_console.py","--standalone"]
runpy.run_path(sys.argv[0],run_name="__main__")
"""


def check(home,env,*,render=None):
    http=build_opener(ProxyHandler({}))
    with tempfile.TemporaryDirectory() as folder:
        log=Path(folder)/"opened.txt"
        cmd=[home/"runtime/python.exe","-B","-X","utf8","-c",PROBE,log]
        def opened(count,child):
            end=time.monotonic()+10
            while time.monotonic()<end and child.poll() is None:
                if log.exists():
                    urls=log.read_text(encoding="utf8").splitlines()
                    if len(urls)==count and urls[-1].endswith("/"):
                        return urls[-1]
                time.sleep(.05)
            raise RuntimeError("Standalone board failed to open")
        def instance(url):
            assert url.startswith("http://127.0.0.1:")
            with http.open(url+"api/identity",timeout=5) as response:
                return json.load(response)["instance"]
        for count in (1,3):
            with subprocess.Popen(cmd,cwd=home,env=env,stdout=subprocess.DEVNULL) as child:
                try:
                    url=opened(count,child)
                    current=instance(url)
                    if render:
                        render(count,url)
                    if count==1:
                        original=current
                        subprocess.run(cmd[:-1]+[log.with_name("second.txt")],
                                       cwd=home,env=env,check=True,timeout=8)
                        second=opened(2,child)
                        assert second==url and instance(url)==original
                        if render:
                            render(2,second)
                    else:
                        assert current!=original
                finally:
                    if child.poll() is None:
                        child.terminate()
                    child.wait(timeout=10)
            try:
                instance(url)
            except OSError:
                pass
            else:
                raise AssertionError("Listener retained after owner exit")
    print("PASS: standalone repeat opens same instance, crash releases listener and restart succeeds")
