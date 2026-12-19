"""Build a private offline QA kit from two trusted, independently verified Windows archives."""
import hashlib
import json
from pathlib import Path
import sys
import zipfile

TESTS=("standalone_browser_smoke", "standalone_board", "windows_upgrade_smoke", "installed_account_smoke", "installed_commit_smoke",
       "installed_backup_interrupt", "installed_review_flow", "native_layout_smoke", "test_new_task")
ROOT=Path(__file__).resolve().parents[1]


def build(old,new,out):
    checks={}
    with zipfile.ZipFile(out,"x",compression=zipfile.ZIP_DEFLATED) as kit:
        def add(name,data):
            checks[name]=hashlib.sha256(data).hexdigest()
            kit.writestr(name,data)
        for name,path in (("old.zip",old),("candidate.zip",new)):
            add(name,path.read_bytes())
        with zipfile.ZipFile(new) as package:
            for name in package.namelist():
                if name.endswith("/"):
                    continue
                if name.startswith("runtime/") or name=="scripts/windows_setup.py":
                    add(name,package.read(name))
        for test in TESTS:
            name="tests/"+test+".py"
            add(name,(ROOT/name).read_bytes())
        add("check.py",(ROOT/"tests/offline_qa.py").read_bytes())
        add("README.txt",("奈主控台 Windows x64 离线验收包 · 仅内部测试\n"
            "先核对外层压缩包 SHA256，在当前用户可写的短路径完整解压，双击 Check.cmd。请保留两个内层 ZIP。\n"
            "无需安装 Python、Codex 或浏览器。请在测试机普通用户桌面运行，期间会出现测试窗口，请勿操作。\n"
            "仅操作临时合成数据，验证全新安装、原账户检查、升级回退、验收、故障中断及卸载。\n"
            "每次运行生成独立的 QA-*.json。只看本次结果。失败时请在本机查看窗口提示，不要转发含路径的屏幕内容。\n"
            "通过仅代表所列用例成功。是否为全新系统须由测试人员确认。双账户、浏览器与真实宿主需另验。\n"
            "可选 CheckBrowser.cmd 使用标准安装位置的 Chrome 或 Edge，验证首次打开、重复启动、重启和断线恢复。默认浏览器弹出仍需人工验证。\n"
            "双账户检查仅限受控测试机。A 和 B 各自核验并解压到各自私有目录。双方仅共享同一可读写的临时数据父目录，勿共享可执行文件。\n"
            "依次由 A 运行 AccountPrepare.cmd、B 运行 AccountOther.cmd、A 运行 AccountOwner.cmd。每次输入相同的本地绝对路径，例如 D:\\QAData\\case01，首次运行前 case01 不得存在。\n"
            "三份报告须分别为 prepare、other、owner，均通过且 case_hash 和两份内包摘要分别一致。单份报告只表示该步骤通过。不得用同一账户代替 B。\n"
            "测试目录含账户标识、路径和加密备份，结束后由管理员清理。仅汇总 QA-*.json，不转发目录和屏幕内容。\n"
            "如需正式安装请另取正式发行包。本目录不用于日常工作。").encode("utf-8-sig"))
        launcher=b'@echo off\r\nsetlocal\r\ncd /d "%~dp0" || exit /b 1\r\nset "PATH=%SystemRoot%\\System32"\r\n"runtime\\python.exe" -B -X utf8 check.py\r\nset "result=%errorlevel%"\r\npause\r\nexit /b %result%\r\n'
        for name,mode in (("Check","base"),("CheckBrowser","browser"),("AccountPrepare","prepare"),
                          ("AccountOther","other"),("AccountOwner","owner")):
            add(name+".cmd",launcher.replace(b"check.py",b"check.py "+mode.encode()))
        kit.writestr("checks.json",json.dumps(checks,sort_keys=True))
    print(out,hashlib.sha256(out.read_bytes()).hexdigest())


if __name__=="__main__":
    build(*map(Path,sys.argv[1:]))
