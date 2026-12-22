from unittest.mock import Mock
import hashlib
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path, PurePosixPath
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import check_runtime_sources as check
import private_runtime as runtime


class RuntimeSources(unittest.TestCase):
    def test_msi_mode_never_falls_back_to_installed_python(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, NAICONSOLES_RUNTIME_MSI=tmp), \
                patch.object(sys, "platform", "win32"):
            target = Path(tmp) / "runtime"
            with self.assertRaises(FileNotFoundError):
                runtime.bundle(target)
            (Path(tmp) / "exe.msi").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "installer digest"):
                runtime.bundle(target)
            self.assertFalse(target.exists())

    def test_msi_inventory_and_reproducible_stdlib(self):
        def extract(source, dest):
            (dest / "Lib_abc.py").write_bytes(b"stdlib")
            (dest / "LICENSE.txt").write_bytes(b"license")

        files = [("Lib_abc.py", PurePosixPath("Lib/abc.py")),
                 ("other", PurePosixPath("Lib/tests/test_abc.py")),
                 ("LICENSE.txt", PurePosixPath("LICENSE.txt"))]
        names = ["Lib/abc.py", "runtime/LICENSE.txt", "runtime/python314._pth", "runtime/python314.zip"]
        inventory = hashlib.sha256("\n".join(names).encode()).hexdigest()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, NAICONSOLES_RUNTIME_MSI=tmp), \
                patch.object(sys, "platform", "win32"), patch.object(check, "PINS", {"lib": ""}), \
                patch.object(check, "extract", extract), patch.object(runtime, "_msi_files", return_value=files):
            base = Path(tmp)
            (base / "lib.msi").write_bytes(b"fixture")
            with self.assertRaisesRegex(ValueError, "inventory"):
                runtime.bundle(base / "bad")
            self.assertFalse((base / "bad").exists())
            with patch.object(check, "RESOURCE_NAMES", inventory):
                runtime.bundle(base / "one")
                runtime.bundle(base / "two")
            archive = base / "one/python314.zip"
            self.assertEqual(archive.read_bytes(), (base / "two/python314.zip").read_bytes())
            self.assertEqual((base / "one/python314._pth").read_bytes(), check.SEARCH_PATH)
            self.assertEqual((base / "one/LICENSE.txt").read_bytes(), b"license")
            with zipfile.ZipFile(archive) as std:
                self.assertEqual(std.namelist(), ["abc.py"])
                self.assertEqual(std.read("abc.py"), b"stdlib")
                self.assertEqual(std.getinfo("abc.py").date_time, (1980, 1, 1, 0, 0, 0))

    def test_vc_signature_rejects_changed_second_library(self):
        good=dict(status="Valid",type="Authenticode",signer="CN=Publisher, O=Microsoft Corporation",
                  version="14.42.34438.0")
        files={"runtime/vcruntime140.dll":b"one","runtime/vcruntime140_1.dll":b"two"}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(check.os.environ,SystemRoot=tmp), patch("builtins.print"):
            for change in (dict(status="NotSigned"),dict(type="Catalog"),dict(signer=None),
                           dict(signer="O=Microsoft Corporation Example"),dict(version="0")):
                replies=[check.json.dumps(record).encode() for record in (good,{**good,**change})]
                with patch.object(check.subprocess,"check_output",side_effect=replies), self.assertRaisesRegex(ValueError,"140_1"):
                    check.verify_vc_signatures(Mock(read=files.__getitem__),Path(tmp))

    def test_missing_duplicate_and_renamed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp)
            names=sorted(check.EXPECTED)
            for entries in (names[:-1],names+names[:1],names[:-1]+["runtime/other.dll"]):
                with zipfile.ZipFile(base/"sample.zip","w") as z:
                    for name in entries:
                        if name in z.namelist():
                            with self.assertWarns(UserWarning):
                                z.writestr(name,b"x")
                        else:
                            z.writestr(name,b"x")
                with self.assertRaisesRegex(ValueError,"missing runtime"):
                    check.verify(base/"sample.zip",base)

    def test_swapped_files(self):
        a,b="runtime/python.exe","runtime/pythonw.exe"
        def fixture(source,dest):
            (dest/"python.exe").write_bytes(b"A")
            (dest/"pythonw.exe").write_bytes(b"B")
        with tempfile.TemporaryDirectory() as tmp, patch.object(check,"EXPECTED",{a,b}), patch.object(check,"PINS",{"exe":""}), patch.object(check,"extract",fixture):
            base=Path(tmp)
            with zipfile.ZipFile(base/"sample.zip","w") as z:
                z.writestr(a,b"B")
                z.writestr(b,b"A")
            with self.assertRaisesRegex(ValueError,"Unmatched binaries"):
                check.verify(base/"sample.zip",base)

    def test_installer_digest_before_extraction(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp)
            (base/"core.msi").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError,"installer digest"):
                check.extract(base/"core.msi",base)

    def test_resource_names_and_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp)
            (base/"tcltk").mkdir()
            (base/"tcltk/tz_GMT_P1").write_bytes(b"east")
            (base/"tcltk/tz_GMT_1").write_bytes(b"west")
            check.compare_resource(base,"tcltk","tz/GMT+1",b"east")
            check.compare_resource(base,"tcltk","tz/GMT-1",b"west")
            for path in ("tz/GMT+1","tz/GMT+2"):
                with self.assertRaisesRegex(ValueError,"resource mismatch"):
                    check.compare_resource(base,"tcltk",path,b"west")

    def test_search_path_and_missing_library(self):
        import io
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp)
            (base/"exe").mkdir()
            (base/"exe/LICENSE.txt").write_bytes(b"license")
            inner=io.BytesIO()
            with zipfile.ZipFile(inner,"w") as lib:
                lib.writestr("abc.py",b"")
            for paths,issue in [(check.SEARCH_PATH+b"../outside","search path"),(check.SEARCH_PATH,"inventory")]:
                with zipfile.ZipFile(io.BytesIO(),"w") as z:
                    z.writestr("runtime/python314._pth",paths)
                    z.writestr("runtime/LICENSE.txt",b"license")
                    z.writestr("runtime/python314.zip",inner.getvalue())
                    with self.assertRaisesRegex(ValueError,issue):
                        check.verify_resources(z,base)
