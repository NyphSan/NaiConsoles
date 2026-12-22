"""Render actual standalone navigation targets in disposable Chromium profiles."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

from standalone_board import check


def recovery(home, base, render):
    # Import only from the disposable trusted installation, after the untouched launches.
    import threading
    sys.path[:0] = [str(home/"web-board"), str(home/"scripts")]
    import console_host as host

    class Fault(host.Console):
        def do_GET(self):
            if self.path.startswith("/api/console?"):
                self.server.reads += 1
                if self.server.reads == 2:
                    return self.send_error(503)
                if self.server.reads == 3:
                    self.close_connection = True
                    return
            super().do_GET()

    script = """<script>
    (async () => {
      const status = el('status');
      if (!status.textContent.includes('上次读取成功')){
        await new Promise(resolve => {
          const observer = new MutationObserver(() => {
            if(status.textContent.includes('上次读取成功')){observer.disconnect();resolve()}
          });
          observer.observe(status,{childList:true});
        });
      }
      for(const message of ['503','连接失败','上次读取成功']){
        await refresh();
        if(!status.textContent.includes(message))return;
        if(message!=='上次读取成功' && (!status.textContent.includes('显示旧数据') ||
          !el('diagnostics').textContent.includes('恢复步骤') ||
          el('heroTitle').textContent!=='BROWSER-001'))return;
      }
      document.body.dataset.recovered='yes';
    })();
    </script>"""
    original = host.PAGE
    host.PAGE = base/"probe.html"
    host.PAGE.write_text(original.read_text(encoding="utf8").replace("</html>",script+"</html>"), encoding="utf8")
    with host.LocalServer(("127.0.0.1",0),Fault) as server:
        server.reads = 0
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            render(4, "http://127.0.0.1:%d/" % server.server_port)
            assert server.reads == 4
        finally:
            server.shutdown()
            thread.join()
            host.PAGE = original


def launch(browser, profile, url, *, check):
    return subprocess.run([
        browser, "--headless", "--no-first-run", "--disable-background-networking",
        "--disable-gpu", "--no-proxy-server", "--user-data-dir="+str(profile),
        "--virtual-time-budget=3000", "--dump-dom", url
    ], capture_output=True, timeout=30, check=check)


def blank_control(browser):
    """Test the same browser independently without contacting the board."""
    try:
        with tempfile.TemporaryDirectory() as folder:
            result=launch(browser,Path(folder)/"1","about:blank",check=False)
            if result.returncode:
                return "exit",result.returncode
            return ("ok" if b"<body" in result.stdout.lower() else "no_dom"),0
    except subprocess.TimeoutExpired:
        return "timeout",None
    except OSError:
        return "unavailable",None


def exercise(archive):
    browser = next(p for p in (
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
    ) if p.is_file())
    env = {k:v for k,v in os.environ.items() if not k.upper().startswith(("PYTHON","TCL_","TK_"))}
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder).resolve()
        package = base / "package"
        home = base / "测试 安装"
        with zipfile.ZipFile(archive) as source:
            source.extractall(package)

        def run(root, *args):
            subprocess.run([root/"runtime/python.exe", "-B", "-X", "utf8", *args],
                           cwd=root, env=env, check=True, timeout=60)

        run(package, "scripts/windows_setup.py", "install", "--root", home)

        def render(count, url):
            if not re.fullmatch(r"http://127\.0\.0\.1:\d+/", url):
                raise ValueError("Unexpected navigation")
            result = launch(browser, base/str(count), url, check=True)
            dom = result.stdout.decode("utf8")
            def field(name):
                match = re.search(r'id="'+name+r'"[^>]*>([^<]*)<', dom)
                if not match:
                    raise AssertionError("Missing "+name)
                return match.group(1)
            status, title = field("status"), field("heroTitle")
            expected = "暂无任务" if count == 1 else "BROWSER-001"
            if "上次读取成功" not in status or title != expected:
                raise AssertionError((count,status,title))
            if count == 4 and 'data-recovered="yes"' not in dom:
                raise AssertionError("Missing recovery marker")
            print(browser.name, count, status, title)
            if count == 1:
                run(home, "-c", """from pathlib import Path
import new_task as nt
nt.submit(Path.cwd()/"var",dict(task_id="BROWSER-001",project="浏览器验证",worker="test",
goal="验证重开",criteria="OK",deps="",next="检查",constraints="",inputs=""),nt.owner())""")

        check(home, env, render=render)
        recovery(home, base, render)
    return browser.name


if __name__ == "__main__":
    exercise(sys.argv[1])
