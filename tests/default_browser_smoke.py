"""Opt-in interactive Windows test. Opens two localhost tabs in the default browser."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.request import build_opener, ProxyHandler
import zipfile


def check(archive):
    http = build_opener(ProxyHandler({}))
    env = {k:v for k,v in os.environ.items() if not k.upper().startswith(("PYTHON","TCL_","TK_","BROWSER"))}
    with tempfile.TemporaryDirectory() as tmp:
        base=Path(tmp).resolve()
        package=base/"source"
        home=base/"临时 看板"
        with zipfile.ZipFile(archive) as z:
            z.extractall(package)
        subprocess.run([package/"runtime/python.exe","-B","-X","utf8","scripts/windows_setup.py",
                        "install","--root",home],cwd=package,env=env,check=True,timeout=60,stdout=subprocess.DEVNULL)
        log=base/"requests.txt"
        def wait_for(predicate):
            deadline=time.monotonic()+40
            while child.poll() is None and time.monotonic()<deadline:
                value=predicate(log.read_bytes())
                if value:
                    return value
                time.sleep(.1)
            raise RuntimeError("No browser response or board exited")
        def identity():
            with http.open(url+"api/identity",timeout=5) as response:
                return json.load(response)["instance"]
        def requests(raw):
            return raw.count(b"HTTP GET 200")
        # Own the first interpreter directly so cleanup cannot terminate any browser.
        with log.open("wb") as stream, subprocess.Popen(
                [home/"runtime/python.exe","-X","utf8","-B","scripts/open_console.py","--standalone"],
                cwd=home,env=env,stdout=stream,stderr=stream,stdin=subprocess.DEVNULL) as child:
            try:
                url=wait_for(lambda raw: re.search(rb"http://127\.0\.0\.1:\d+/",raw))[0].decode()
                print("Local test",url,flush=True)
                wait_for(lambda raw: requests(raw)>=2)
                original=identity()
                time.sleep(1)
                count=requests(log.read_bytes())
                result=subprocess.run([env["COMSPEC"] if "COMSPEC" in env else os.environ["ComSpec"],
                                       "/d","/c","OpenBoard.cmd"],cwd=home,env=env,
                                      stdin=subprocess.DEVNULL,capture_output=True,check=True,timeout=15)
                if "本机看板已运行" not in result.stdout.decode("utf8"):
                    raise AssertionError("Second launch did not reuse the board")
                wait_for(lambda raw: requests(raw)>=count+2)
                if identity()!=original:
                    raise AssertionError("Owner changed")
                print("PASS: default browser requested board twice, same instance",flush=True)
            finally:
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=10)
        try:
            identity()
        except ConnectionRefusedError:
            pass
        except OSError as exc:
            if not isinstance(getattr(exc,"reason",None),ConnectionRefusedError):
                raise
        else:
            raise AssertionError("Listener retained")
        print("PASS: test listener released")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive",type=Path)
    parser.add_argument("--open-default-browser",action="store_true",required=True)
    check(parser.parse_args().archive)
