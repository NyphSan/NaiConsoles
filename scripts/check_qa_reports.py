"""Cross-check trusted offline reports. Does not authenticate operators or attest a clean OS."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

PHASES=("prepare","other","owner")
STEPS={"base":["standalone_board","fresh_install","upgrade_and_recovery"],
       "browser":["headless_browser"],**{m:["account_"+m] for m in PHASES}}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def summarize(archives, reports):
    seen={}
    times={}
    for report in reports:
        mode=report.get("mode")
        require(mode in STEPS and mode not in seen,"Unknown or duplicate mode")
        require(report.get("archives")==archives,"Archive mismatch")
        require(report.get("stage")=="finished" and report.get("status")=="passed" and
                report.get("passed")==["integrity",*STEPS[mode]],"Incomplete or failed report")
        stamp=datetime.fromisoformat(report["utc"])
        require(stamp.tzinfo==timezone.utc,"UTC required")
        times[mode]=stamp
        if mode=="browser":
            require(report.get("browser") in ("chrome.exe","msedge.exe"),"Unknown browser")
        seen[mode]=report
    require("base" in seen,"Base report required")
    if any(m in seen for m in PHASES):
        require(all(m in seen for m in PHASES),"Missing account phase")
        case=seen["prepare"].get("case_hash","")
        require(re.fullmatch("[0-9a-f]{64}",case) and
                all(seen[m].get("case_hash")==case for m in PHASES),"Mixed account cases")
        require(times["prepare"]<times["other"]<times["owner"],"Check account order")
        require(len({seen[m]["windows_build"] for m in PHASES})==1,"Mixed account builds")
    return dict(archives=archives,consistent_reports=sorted(seen),
                missing_reports=sorted(set(STEPS)-set(seen)),
                manual_review=["clean OS","account identity","default browser","signed-in client",
                               "visual review","distribution rights"])


def unique(items):
    result=dict(items)
    require(len(result)==len(items),"Duplicate JSON key")
    return result


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old",type=Path)
    parser.add_argument("candidate",type=Path)
    parser.add_argument("reports",type=Path,nargs="+")
    args=parser.parse_args()
    hashes={name:hashlib.sha256(path.read_bytes()).hexdigest()
            for name,path in (("old.zip",args.old),("candidate.zip",args.candidate))}
    print(json.dumps(summarize(hashes,[json.loads(p.read_bytes(),object_pairs_hook=unique)
                                      for p in args.reports]),indent=2))
