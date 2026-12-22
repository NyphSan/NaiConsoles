"""Check the optional offline kit entries with a single Windows user and synthetic data."""
from pathlib import Path
import sys, json, tempfile, subprocess,zipfile
with tempfile.TemporaryDirectory() as tmp:
    base=Path(tmp).resolve()
    home=base/"私有 程序"
    folder=base/"合成 数据"
    with zipfile.ZipFile(sys.argv[1]) as z:
        z.extractall(home)
    hashes=set()
    for cmd,mode,status in [("AccountPrepare","prepare","passed"),("AccountOther","other","failed"),("AccountOwner","owner","passed"),("CheckBrowser","browser","passed")]:
        reports=set(home.glob("QA-*.json"))
        result=subprocess.run(["cmd.exe","/d","/c",cmd+".cmd"],input=(str(folder)+"\r\n\r\n").encode(),cwd=home,capture_output=True,timeout=100)
        new,=set(home.glob("QA-*.json"))-reports
        raw=new.read_bytes()
        data=json.loads(raw)
        print(cmd,result.returncode,data["status"],data["stage"],data.get("browser"),flush=True)
        if data["status"]!=status or (status=="failed" and b"Wrong test account" not in result.stderr):
            print(result.stderr.decode(errors="replace")[-850:])
            raise AssertionError(mode)
        assert data["mode"]==mode and (result.returncode==0)==(status=="passed")
        assert b"Users" not in raw and b"S-1-" not in raw and b"ACCOUNT-TEST" not in raw
        if mode!="browser":
            hashes.add(data["case_hash"])
    assert len(hashes)==1
    print("PASS: case hashes match and same-account impersonation rejected")
