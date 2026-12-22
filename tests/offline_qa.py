"""Private kit entry point. Only use trusted QA archives."""
import runpy
import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid
import zipfile

root=Path(__file__).resolve().parent
report=root/("QA-"+uuid.uuid4().hex[:10]+".json")
data=dict(utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),passed=[],status="incomplete",
          pending=["clean OS attestation","second account","browser","Codex client"])


def save():
    temp=report.with_suffix(".tmp")
    temp.write_text(json.dumps(data,indent=2),encoding="utf8")
    temp.replace(report)


def account(phase):
    print("Enter the absolute local path of the disposable shared QA case:")
    folder=Path(input().strip().strip('"'))
    if not folder.is_absolute() or len(folder.drive)!=2 or folder.resolve()!=folder or not folder.parent.is_dir():
        raise ValueError("Use an absolute local folder under an existing test directory")
    if folder.is_relative_to(root) or root.is_relative_to(folder):
        raise ValueError("Keep the shared case outside the private kit")
    data["stage"]="account_"+phase
    save()
    def fingerprint():
        marker=folder/"fixture.json"
        if not marker.is_file() or marker.resolve()!=marker:
            raise ValueError("Missing synthetic test fixture")
        return hashlib.sha256(marker.read_bytes()).hexdigest()
    if phase!="prepare":
        data["case_hash"]=fingerprint()
        save()
    with tempfile.TemporaryDirectory() as folder_name:
        package=Path(folder_name).resolve()/"candidate"
        with zipfile.ZipFile(root/"candidate.zip") as archive:
            archive.extractall(package)
        subprocess.run([package/"runtime/python.exe","-B","-X","utf8",
                        root/"tests/installed_account_smoke.py",phase,folder],
                       cwd=package,check=True,timeout=90)
    actual=fingerprint()
    if actual!=data.get("case_hash",actual):
        raise ValueError("Fixture changed")
    data["case_hash"]=actual
    data["passed"].append(data["stage"])


def run():
    if not __debug__ or sys.platform!="win32" or Path(sys.executable).resolve()!=root/"runtime/python.exe":
        raise RuntimeError("Bundled Windows interpreter required")
    data["windows_build"]=sys.getwindowsversion().build
    data["python"]=sys.version.split()[0]
    data["stage"]="integrity"
    save()
    checks=json.loads((root/"checks.json").read_bytes())
    for name,digest in checks.items():
        if hashlib.sha256((root/name).read_bytes()).hexdigest()!=digest:
            raise RuntimeError("QA input mismatch: "+name)
    data["archives"]={name:checks[name] for name in ("old.zip","candidate.zip")}
    data["passed"].append("integrity")
    mode,=sys.argv[1:] or ["base"]
    data["mode"]=mode
    if mode!="base":
        data["pending"].append("base suite")
        if mode=="browser":
            data["stage"]="headless_browser"
            save()
            sys.path.insert(0,str(root/"tests"))
            browser_test=runpy.run_path(str(root/"tests/standalone_browser_smoke.py"))
            # Single exclusive probe. tempfile may silently fall back to cwd.
            configured=os.environ.get("TEMP")
            if configured and Path(configured).is_absolute():
                probe=Path(configured)/("nai-"+uuid.uuid4().hex+".tmp")
                try:
                    with probe.open("xb"):
                        pass
                except OSError:
                    data["temp_writable"]=False
                else:
                    probe.unlink()
                    data["temp_writable"]=True
            data["temp_fallback_to_kit"]=Path(tempfile.gettempdir()).resolve()==root
            save()
            try:
                data["browser"]=browser_test["exercise"](root/"candidate.zip")
            except (subprocess.CalledProcessError,subprocess.TimeoutExpired) as exc:
                browser=Path(exc.cmd[0])
                if browser.name.lower() not in ("chrome.exe","msedge.exe"):
                    raise
                data["browser_exit_code"]=getattr(exc,"returncode",None)
                state,code=browser_test["blank_control"](browser)
                data.update(blank_control=state,blank_exit_code=code)
                if state=="exit":
                    data["stage"]="browser_startup"
                    message="浏览器打开空白页也失败。请核对临时目录写入权限和浏览器运行环境。"
                elif state=="ok":
                    message="浏览器能打开空白页。请检查本机看板访问和启动日志。"
                else:
                    message="浏览器测试失败，空白页对照未能确认原因。"
                print(message,flush=True)
                raise RuntimeError("Browser check failed: "+state) from None
            data["passed"].append("headless_browser")
            data["pending"].remove("browser")
            data["pending"].append("default browser handoff")
        elif mode in ("prepare","other","owner"):
            account(mode)
        else:
            raise ValueError("Unknown check")
        data.update(stage="finished",status="passed")
        return
    data["stage"]="fresh_install"
    save()
    with tempfile.TemporaryDirectory() as folder:
        package=Path(folder).resolve()/"candidate"
        with zipfile.ZipFile(root/"candidate.zip") as archive:
            archive.extractall(package)
        home=package.parent/"fresh"
        def run_at(base,*args):
            subprocess.run([base/"runtime/python.exe","-B","-X","utf8",*args],cwd=base,timeout=120,check=True)
        run_at(package,"scripts/windows_setup.py","install","--root",home)
        run_at(home,"-c","import windows_setup as s,console_host as h; assert s.verify(s.SOURCE)['version']==h.HOST_VERSION and h.overview()['total']==0")
        run_at(home,root/"tests/installed_account_smoke.py","selftest")
        data["stage"]="standalone_board"
        save()
        runpy.run_path(str(root/"tests/standalone_board.py"))["check"](home,os.environ.copy())
        data["passed"].append("standalone_board")
        data["stage"]="uninstall"
        save()
        run_at(package,"scripts/windows_setup.py","uninstall","--root",home)
        assert (home/"var/workflow.sqlite3").is_file() and not (home/"NaiConsoles.cmd").exists()
    data["passed"].append("fresh_install")
    data["stage"]="upgrade_and_recovery"
    save()
    subprocess.run([sys.executable,"-B","-X","utf8",root/"tests/windows_upgrade_smoke.py",
                    root/"old.zip",root/"candidate.zip","--check-review","--check-native","--check-interrupt"],
                   cwd=root,check=True,timeout=600)
    data["passed"].append("upgrade_and_recovery")
    data.update(stage="finished",status="passed")


if __name__=="__main__":
    try:
        run()
    except Exception as exc:
        data.update(status="failed",error=type(exc).__name__)
        raise
    finally:
        save()
        print(data["status"],report.name)
