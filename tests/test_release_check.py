from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import release_check as rc


class ReleaseTests(unittest.TestCase):
    def test_svg_namespace_is_not_a_general_url_exception(self):
        page="plugins/nai-sidebar-preview/ui/index.html"
        declaration=b"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' "
        rc.check_public_text(page,declaration)
        for name,content in [
            (page,b"http://www.w3.org/2000/svg"),
            (page,declaration+b"<image href='https://example.invalid/asset'>"),
            (page,declaration.replace(b"www.w3.org",b"example.invalid")),
            ("web-board/index.html",declaration),
        ]:
            with self.assertRaisesRegex(ValueError,"unreviewed-url"):
                rc.check_public_text(name,content)

    def test_board_archive_notices(self):
        import check_board_sources as board
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/"board.zip"
            for mode in ("removed","changed","extra","clean"):
                with self.subTest(mode=mode):
                    with zipfile.ZipFile(path,"w") as archive:
                        for name in rc.setup.FILES:
                            if not name.startswith("web-board/vendor/"):
                                continue
                            raw=(ROOT/name).read_bytes()
                            if name.endswith("LICENSE-dragula"):
                                if mode=="removed":
                                    continue
                                if mode=="changed":
                                    raw=raw[:-10]
                            archive.writestr(name,raw)
                        if mode=="extra":
                            archive.writestr("web-board/vendor/extra.js",b"")
                    if mode=="clean":
                        board.check_archive(path)
                    else:
                        with self.assertRaises(ValueError):
                            board.check_archive(path)

    def test_external_vendor_pin(self):
        raw=(ROOT/"web-board/vendor/PROVENANCE.json").read_bytes()
        record=rc.json.loads(raw)
        self.assertEqual(rc.check_vendor_record(raw),record["sha256"])
        record["sha256"]["LICENSE-dragula"]=rc.digest(b"replacement")
        with self.assertRaisesRegex(ValueError,"provenance"):
            rc.check_vendor_record(rc.json.dumps(record).encode())

    def test_windows_sections(self):
        sections={"example":(2,3,rc.digest(b"first\nlast\n"))}
        with patch.object(rc,"WINDOWS_SECTIONS",sections):
            found=rc.check_windows_sections(lambda _:b"title\r\nfirst\r\nlast\r\n")
            self.assertEqual(found["example"]["lines"],[2,3])
            for raw in (b"title\nfirst",b"title\nchanged\nlast"):
                with self.assertRaisesRegex(ValueError,"example"):
                    rc.check_windows_sections(lambda _:raw)

    def test_openssl_pair(self):
        docs={"runtime/LICENSE.txt":b"\r\nterms\r\n","crypto":b"a","ssl":b"b"}
        pins={k:rc.digest(docs[k]) for k in ("crypto","ssl")}
        with patch.object(rc,"OPENSSL_DLLS",pins),patch.object(rc,"WINDOWS_SECTIONS",
                {"openssl":(1,2,rc.digest(b"\nterms\n"))}):
            notice=rc.check_windows_sections(docs.__getitem__)["openssl"]
            self.assertEqual(notice["libraries"],pins)
            self.assertIn(notice["version"],notice["upstream"])
            for path in docs:
                with self.assertRaises(ValueError):
                    rc.check_windows_sections({**docs,path:b"changed"}.__getitem__)

    def test_versions(self):
        files = {n: (ROOT / n).read_bytes() for n in rc.VERSIONS}
        version = rc.json.loads((ROOT / "plugins/nai-sidebar-preview/plugin.json").read_bytes())["version"]
        rc.check_versions(files.get, version)
        for name in files:
            with self.subTest(name=name), self.assertRaises(ValueError):
                rc.check_versions({**files, name: files[name].replace(version.encode(), b"9.9.9")}.get, version)

    def test_entries(self):
        for entries in ([], ["app", "app"], ["app", "APP"], ["app", "var/workflow.sqlite3"], ["app", "../secret"]):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                rc.check_names(entries, {"app"})

    def test_private_text(self):
        samples=[r"F:\private\worker","/home/example/work","S-1-5-21-111-222-333-1001",
                 "12345678-1111-4444-8888-ffffffffffff","-----BEGIN RSA PRIVATE KEY-----",
                 "sk-"+"x"*32,"Bearer "+"x"*40,"worker@example.invalid"]
        for sample in samples:
            with self.assertRaises(ValueError) as error:
                rc.check_public_text("app.py",sample.encode())
            self.assertNotIn(sample,str(error.exception))
        for data in (b"\xfe",b"a\0b"):
            with self.assertRaises(ValueError):
                rc.check_public_text("app.py",data)
        rc.check_public_text("docs.md",b"http://127.0.0.1:8768/ui/")

    def test_private_literals(self):
        for sample in (rb'{"api\u005fkey":"synthetic-value"}', rb'{"api_key":"synthetic-value"}', rb'{"a":"\u0043:\\Users\\sample\\tmp"}',
                       rb'{"a":"https\u003a//example.invalid","a":"safe"}',
                       rb'{"claim_token":"synthetic-value"}'):
            with self.assertRaises(ValueError) as err:
                rc.check_public_text("demo.json",sample)
            self.assertNotIn("synthetic-value",str(err.exception))
        rc.check_public_text("demo.json",b'{"access_token":null}')

    def test_reviewed_urls(self):
        schema = b"https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
        rc.check_public_text("plugins/nai-sidebar-preview/mcp.json", schema)
        for value in (schema, rb"\\fileserver\project\work", b"https://internal.invalid/team",
                      rb"https:\/\/internal.invalid", b"http://127.0.0.1:8768@internal.invalid/",
                      b"http://127.0.0.1:8768/?token=secret", b"wss://10.1.2.3", b"file://host/private"):
            with self.assertRaises(ValueError) as error:
                rc.check_public_text("app.py", value)
            self.assertNotIn(value.decode(), str(error.exception))

    def test_encoded_private_text(self):
        cases = [
            ("page.html", b"worker&#64;example.invalid"),
            ("icon.svg", b"https&#58;&#47;&#47;internal.invalid"),
            ("page.html", b"worker%26%2364%3Bexample.invalid"),
            ("readme.txt", b"C%3A%5CUsers%5CExample%5Csample"),
            ("page.js", rb"worker\x40example.invalid"),
            ("page.html", rb"worker\u0040example.invalid"),
            ("app.py", rb"worker\U00000040example.invalid"),
            ("config.json", rb'{"mail":"worker\u002540example.invalid"}'),
        ]
        for name, sample in cases:
            with self.subTest(name=name,sample=sample):
                with self.assertRaisesRegex(ValueError,"Privacy check failed") as error:
                    rc.check_public_text(name,sample)
                self.assertNotIn("example.invalid",str(error.exception))
        rc.check_public_text("page.html",b"100% &amp; 0.5% &#123;example&#125;")

    def test_private_runtime_and_metadata(self):
        for mode in ("comment","entry","nested","path","clean"):
            inner=rc.io.BytesIO()
            with zipfile.ZipFile(inner,"w") as lib:
                if mode=="nested":
                    lib.comment=b"private"
                lib.writestr("module.py",str(Path.home()).encode("utf-16le") if mode=="path" else b"pass")
            with zipfile.ZipFile(rc.io.BytesIO(),"w") as z:
                if mode=="comment":
                    z.comment=b"private"
                for name in set(rc.setup.FILES)|rc.EXTRAS|{rc.setup.MANIFEST}:
                    z.writestr(name,"pass")
                entry=zipfile.ZipInfo("runtime/python314.zip")
                if mode=="entry":
                    entry.comment=b"private"
                z.writestr(entry,inner.getvalue())
                if mode=="clean":
                    self.assertEqual(rc.privacy_check(z)["runtime_files"],1)
                else:
                    with self.assertRaises(ValueError):
                        rc.privacy_check(z)

    def test_legacy_install_is_not_release_input(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            name="web-board/board_runner.py"
            manifest=dict(files={name:rc.digest(b"old")},runtime={})
            (root/rc.setup.MANIFEST).write_bytes(b"fixture")
            with zipfile.ZipFile(root/"legacy.zip","w") as z:
                z.writestr("web-board/",b"")
                z.writestr(name,b"old")
                z.writestr(rc.setup.MANIFEST,b"fixture")
            with patch.object(rc,"EXTRAS",set()),patch.object(rc.setup,"verify",return_value=manifest),patch.object(rc.setup,"FILES",[]):
                with self.assertRaisesRegex(ValueError,"Unexpected, missing or duplicate"):
                    rc.inspect_archive(root/"legacy.zip",root)

    def test_zip_boundaries(self):
        for mode in ("clean","prefix","suffix","gap","directory","local-extra"):
            with self.subTest(mode=mode):
                stream=rc.io.BytesIO()
                with zipfile.ZipFile(stream,"w") as z:
                    z.writestr("folder/",b"hidden" if mode=="directory" else b"")
                    if mode=="gap":
                        stream.write(b"hidden")
                        z.start_dir=stream.tell()
                    z.writestr("folder/test.txt",b"clean")
                data=stream.getvalue()
                if mode=="prefix":data=b"hidden"+data
                if mode=="suffix":data+=b"hidden"
                if mode=="local-extra":data=data[:28]+b"\x01"+data[29:]
                with zipfile.ZipFile(rc.io.BytesIO(data)) as z:
                    if mode=="clean":
                        rc.check_layout(z)
                        self.assertEqual(z.read("folder/test.txt"),b"clean")
                    else:
                        with self.assertRaises(ValueError):
                            rc.check_layout(z)

    def test_manual_notices(self):
        name="docs/desktop.md"
        text=(rc.setup.SOURCE/name).read_text(encoding="utf-8-sig")
        notices=rc.manual_notices(text)
        self.assertEqual(len(notices),4)
        rc.check_public_text(name,text.replace("\n","\r\n").encode())
        for raw in notices.values():
            with self.assertRaises(ValueError):
                rc.manual_notices(text.replace(raw,"changed\n"))
        with self.assertRaisesRegex(ValueError,"mailbox"):
            rc.check_public_text(name,("worker@example.invalid\n"+text).encode())
        with self.assertRaises(ValueError):
            rc.check_public_text(name,text.replace("jloup@","changed@").encode())

    def test_embedded_notices(self):
        lines=[b""]*675
        lines[594]=b"sample tcl"
        lines[635]=b"sample tk"
        with patch.object(rc,"TCL_TK",{"tcl":(595,595,rc.digest(b"sample tcl\n")),
                                        "tk":(636,636,rc.digest(b"sample tk\n"))}):
            docs={"runtime/LICENSE.txt":b"\r\n".join(lines),
                  "runtime/tcl/tk8.6/license.terms":b"sample tk\n"}
            self.assertEqual(set(rc.check_embedded_notices(docs.__getitem__)),{"tcl","tk"})
            for path,original in docs.items():
                with self.assertRaises(ValueError):
                    rc.check_embedded_notices({**docs,path:original.replace(b"sample",b"changed")}.__getitem__)
            with self.assertRaises(ValueError):
                rc.check_embedded_notices({**docs,"runtime/LICENSE.txt":b""}.__getitem__)

    def test_tamper(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / rc.setup.MANIFEST).write_bytes(b"original")
            with zipfile.ZipFile(root / "sample.zip", "w") as z:
                z.writestr(rc.setup.MANIFEST, b"changed")
            with patch.object(rc, "EXTRAS", set()), patch.object(rc.setup, "verify", return_value=dict(files={},runtime={})):
                with self.assertRaisesRegex(ValueError, "Content mismatch"):
                    rc.inspect_archive(root / "sample.zip", root)
