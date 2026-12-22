"""Regression tests for embedded VC signatures, including on catalog-signed hosts."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_runtime_sources as check


@unittest.skipUnless(sys.platform == "win32", "Windows Authenticode is required")
class RuntimeSignatures(unittest.TestCase):
    def test_unsigned_data_is_not_trusted(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, r"vcruntime140\.dll.*WinVerifyTrust: 0x"):
                check.verify_vc_signatures(Mock(read=lambda _: b"unsigned"), Path(tmp))

    @unittest.skipUnless(os.environ.get("NAICONSOLES_RUNTIME_MSI"), "Supply the pinned PSF installers")
    def test_pinned_embedded_signers_and_modified_image(self):
        # Each embedded leaf differs from the shared Windows catalog signer.
        expected = {
            "vcruntime140.dll": "6C6D5882B6227B929967D1E389201A7BB5EBBD35",
            "vcruntime140_1.dll": "1865C35307C0B7C8C5FE1EE98DF4CF6A0C081C30",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = root / "original"
            original.mkdir()
            check.extract(Path(os.environ["NAICONSOLES_RUNTIME_MSI"]) / "exe.msi", original)
            data = {"runtime/" + name: (original / name).read_bytes() for name in expected}
            archive = Mock(read=data.__getitem__)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                check.verify_vc_signatures(archive, root)
            actual = {}
            for line in output.getvalue().splitlines():
                name, _, record = line.split(" ", 2)
                info = json.loads(record)
                self.assertEqual(info["status"], "Valid")
                self.assertEqual(info["type"], "Authenticode")
                self.assertIn("O=Microsoft Corporation", info["signer"].split(", "))
                self.assertEqual(info["version"], "14.42.34438.0")
                actual[name] = info["thumbprint"]
            self.assertEqual(actual, expected)

            # Alter a signed byte only in the disposable copy. Never load the image.
            image = bytearray(data["runtime/vcruntime140.dll"])
            image[4096] ^= 1
            data["runtime/vcruntime140.dll"] = bytes(image)
            with self.assertRaisesRegex(ValueError, r"vcruntime140\.dll.*0x80096010"):  # TRUST_E_BAD_DIGEST
                check.verify_vc_signatures(archive, root)

