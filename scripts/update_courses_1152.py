#!/usr/bin/env python3
"""彙整政大各開課單位課程，安全更新 GitHub 內的 CSV 與單位快照。"""

from __future__ import annotations

import csv
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
CSV_FILE = DATA_DIR / "nccu_courses_1152.csv"
UNITS_FILE = DATA_DIR / "units.json"
METADATA_FILE = DATA_DIR / "metadata_1152.json"

SEMESTER = "1152"
FIELDNAMES = [
    "semester", "collegeCode", "collegeName", "departmentCode",
    "departmentName", "departmentLevel", "subNum", "subNam", "teaNam",
    "subPoint", "subTime", "subClassroom", "subKind", "subGde", "langTpe",
    "note", "teaSchmUrl", "subRemainUrl", "rawJson", "fetchedAtUtc",
]


def clean_unit_text(value) -> str:
    return str(value or "").split("/", 1)[0].strip()


def parse_units(tree) -> list[dict]:
    if not isinstance(tree, list):
        raise ValueError("/units 回傳格式不是陣列")

    special_names = {
        "01": "整開／通識課程／校級選修",
        "02": "輔系／學分學程",
        "03": "體育／全民國防課程",
    }
    units: dict[str, dict] = {}

    for l1 in tree:
        college_code = str(l1.get("utCodL1") or "").strip()
        if not college_code or college_code == "0":
            continue
        college_name = special_names.get(college_code) or clean_unit_text(
            l1.get("utL1Text") or l1.get("utText") or l1.get("name")
        )
        for l2 in l1.get("utL2") or []:
            level = clean_unit_text(l2.get("utL2Text"))
            for l3 in l2.get("utL3") or []:
                code = str(l3.get("utCodL3") or "").strip().upper()
                name = clean_unit_text(l3.get("utL3Text"))
                if not code or code == "0" or not name:
                    continue
                if code not in units:
                    units[code] = {
                        "code": code,
                        "name": name,
                        "level": level,
                        "collegeCode": college_code,
                        "collegeName": college_name,
                    }
                elif level:
                    levels = set(filter(None, str(units[code]["level"]).split("/")))
                    levels.add(level)
                    units[code]["level"] = "/".join(sorted(levels))

    return sorted(
        units.values(),
        key=lambda item: (item["collegeCode"], item["name"], item["code"]),
    )


def flatten_course(course: dict, unit: dict, fetched_at: str) -> dict:
    def value(name: str):
        raw = course.get(name, "")
        if raw is None:
            return ""
        if isinstance(raw, (dict, list)):
            return json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
        return str(raw)

    return {
        "semester": SEMESTER,
        "collegeCode": unit["collegeCode"],
        "collegeName": unit["collegeName"],
        "departmentCode": unit["code"],
        "departmentName": unit["name"],
        "departmentLevel": unit["level"],
        "subNum": value("subNum"),
        "subNam": value("subNam"),
        "teaNam": value("teaNam"),
        "subPoint": value("subPoint"),
        "subTime": value("subTime"),
        "subClassroom": value("subClassroom"),
        "subKind": value("subKind"),
        "subGde": value("subGde"),
        "langTpe": value("langTpe"),
        "note": value("note"),
        "teaSchmUrl": value("teaSchmUrl"),
        "subRemainUrl": value("subRemainUrl"),
        "rawJson": json.dumps(course, ensure_ascii=False, separators=(",", ":")),
        "fetchedAtUtc": fetched_at,
    }


def deduplicate(rows: list[dict]) -> list[dict]:
    unique: dict[str, dict] = {}
    for row in rows:
        key = row.get("subNum") or "|".join(
            str(row.get(name, ""))
            for name in ("departmentCode", "subNam", "teaNam", "subTime")
        )
        unique[key] = row
    return sorted(
        unique.values(),
        key=lambda row: (
            row.get("collegeCode", ""), row.get("departmentCode", ""),
            row.get("subNum", ""),
        ),
    )


def atomic_json(path: Path, payload) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    temp.replace(path)


import re

import subprocess
class Pause(Exception): pass
BASE = "https://es.nccu.edu.tw/course/zh-TW/"

def query(route, term, code):
    url = (BASE + urllib.parse.quote(f":sem={term} :dp3={code} ", safe="") + "/"
          )
    req = urllib.request.Request(url, headers={"Accept":"application/json","User-Agent":"NCCUCourseData/9"})
    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            data = json.loads(res.read().decode("utf-8-sig"))
    except urllib.error.HTTPError as e:
        body=e.read(1024)
        upstream=re.search(rb'"status"\s*:\s*(\d{3})',body)
        msg=f"HTTP {e.code}, upstream={upstream[1].decode() if upstream else '-'}, Ray={e.headers.get('CF-Ray','-')}"
        if e.code in (401,403,429) or (upstream and upstream[1] in (b'401',b'403',b'429')):
            raise Pause(msg)
        raise ValueError(msg) from e
    if not isinstance(data,list):
        raise ValueError("格式非課程陣列")
    for c in data:
        if not isinstance(c,dict) or not all(str(c.get(k) or '').strip() for k in ('subNum','subNam')):
            raise ValueError("課程缺少課號或名稱")
        marker = re.search(r'/teaschm/(\d{4})/',str(c.get('subSetUrl','')))
        if (str(c.get('y') or term[:3])!=term[:3] or str(c.get('semester') or term)!=term or str(c.get('s') or term[-1])!=term[-1]
                or (marker and marker[1]!=term)):
            raise ValueError("學期不符")
    return data

def summary(line):
    print(line)
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'],'a',encoding='utf8') as f:
            print(line,file=f)

def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")

def read(path):
    with path.open(encoding="utf-8-sig",newline="") as f:
        reader=csv.DictReader(f)
        if reader.fieldnames!=FIELDNAMES:
            raise ValueError(f"{path} 欄位不符，停止寫入")
        result={}
        for r in reader:
            key=r["subNum"].strip()
            if not key or key in result or r["semester"]!="1152" or not r["departmentCode"] or not r["subNam"].strip():
                raise ValueError("既有資料異常，停止寫入")
            result[key]=r
        if not result:
            raise ValueError("空白 CSV")
        return result

def push():
    def git(*args):
        subprocess.run(["git",*args],check=True,cwd=ROOT)
    git("add","--","data/metadata_1152.json","data/nccu_courses_1152.csv")
    git("commit","-m","115-2 V9 保存課程與單位進度")
    git("push","origin","HEAD:main")

def run():
    units={u["code"]:u for u in parse_units(json.loads(UNITS_FILE.read_text(encoding="utf-8-sig")))}
    if len(units)<200:
        raise ValueError("單位清單不足")
    old=json.loads(METADATA_FILE.read_text(encoding="utf-8-sig")) if METADATA_FILE.exists() else {}
    records=old.get("units",{}) if old.get("version")==9 and CSV_FILE.exists() else {}
    rows=read(CSV_FILE) if CSV_FILE.exists() else {}
    original=rows.copy()
    originalCount=len(rows)
    seed=Path(__file__).with_name("seed_1152.csv")
    if seed.exists() and not old.get("seedImported") and len(rows)<500:
        for key,r in read(seed).items():
            rows.setdefault(key,r)
    added=len(rows)>originalCount
    if added and originalCount:
        rows=original
    groups={}
    for r in list(rows.values())+old.get("crossListings",[]):
        groups.setdefault(r["departmentCode"],{})[r["subNum"].strip()]=r
    for c in units:
        records.setdefault(c,{})
    queue=sorted(units,key=lambda c:(bool(records[c].get("success")),records[c].get("attempt",""),c))
    deadline=time.monotonic()+1800
    hits=tries=0
    stop=False
    limit=int(os.getenv("BATCHES") or "28")
    for pos in range(0,min(len(queue),10*limit),10):
        if time.monotonic()>=deadline:
            break
        for code in queue[pos:pos+10]:
            if time.monotonic()>=deadline:
                break
            rec=records[code]
            rec["attempt"]=now()
            tries+=1
            try:
                data=query("direct",SEMESTER,code)
                stamp=now()
                fresh={str(a["subNum"]).strip():flatten_course(a,units[code],stamp) for a in data}
                n=len(groups.get(code,{}))
                if len(fresh)<n*.85 or (not fresh and code in ("601","651","652","961")):
                    raise ValueError(f"門數異常 {n} → {len(fresh)}")
                if not fresh and not rec.get("emptySeen"):
                    rec["emptySeen"]=stamp
                    raise ValueError("首次空清單，待下次確認")
                groups[code]=fresh
                rec.update(success=stamp,count=len(fresh))
                rec.pop("error",None)
                if fresh:
                    rec.pop("emptySeen",None)
                hits+=1
                print(f"[OK] {code}: {len(fresh)}")
            except (OSError,ValueError,Pause) as e:
                rec["error"]=f"{type(e).__name__}: {e!s}"[:180]
                print(f"[WARN] {code}: {rec['error']}")
                if isinstance(e,Pause):
                    stop=True
                    break
            time.sleep(1.5)
        if added and hits and originalCount:
            for key,r in read(seed).items():
                c=r["departmentCode"]
                if key not in original and not records.get(c,{}).get("success"):
                    groups.setdefault(c,{}).setdefault(key,r)
        indexed={}
        extras=[]
        for c in sorted(groups,key=lambda c:(c not in ("601","651","652","961"),c)):
            for key,r in groups[c].items():
                if key in indexed:
                    extras.append(r)
                else:
                    indexed[key]=r
        if not indexed:
            raise ValueError("沒有可發布的課程，請上傳 seed_1152.csv")
        ok=[c for c in units if records[c].get("success")]
        errors={c:records[c]["error"] for c in units if "error" in records[c]}
        if hits or (added and not originalCount):
            tmp=CSV_FILE.with_suffix(".tmp")
            with tmp.open("w",encoding="utf-8-sig",newline="") as f:
                writer=csv.DictWriter(f,fieldnames=FIELDNAMES)
                writer.writeheader()
                writer.writerows(deduplicate(list(indexed.values())))
            assert len(read(tmp))==len(indexed)
            tmp.replace(CSV_FILE)
            rows=indexed
        meta=dict(version=9,semester=SEMESTER,seedImported=bool(old.get("seedImported") or (seed.exists() and (hits or not originalCount or originalCount>=187))),
                  status="ok" if len(ok)==len(units) and not errors else "partial",
                  updatedAtUtc=now() if hits or (added and not originalCount) else old.get("updatedAtUtc"),checkedAtUtc=now(),
                  unitCount=len(units),courseCount=len(rows),successfulUnits=ok,failedUnits=errors,
                  coveragePercent=round(100*len(ok)/len(units),2),units=records,crossListings=extras)
        atomic_json(METADATA_FILE,meta)
        summary(f"第 {pos//10+1} 批：本次成功 {hits}/{tries}，累計驗證 {len(ok)}/{len(units)}，CSV {len(rows)} 門。")
        if "--publish" in sys.argv:
            push()
        if stop:
            break
    return 0 if hits and not stop else 1

if __name__=="__main__":
    raise SystemExit(run())
