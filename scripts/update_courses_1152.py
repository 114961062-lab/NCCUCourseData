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
PROXY_URL = os.getenv(
    "NCCU_PROXY_URL",
    "https://nccu-course-proxy.114961062.workers.dev",
).rstrip("/")
MAX_WORKERS = max(1, min(int(os.getenv("NCCU_MAX_WORKERS", "3")), 5))
RETRIES = max(1, int(os.getenv("NCCU_RETRIES", "2")))
TIMEOUT_SECONDS = max(10, int(os.getenv("NCCU_TIMEOUT_SECONDS", "60")))
MIN_COURSES = max(1, int(os.getenv("NCCU_MIN_COURSES", "500")))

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


def write_outputs(rows: list[dict], unit_tree, metadata: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    csv_temp = CSV_FILE.with_suffix(".csv.tmp")
    with csv_temp.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDNAMES, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    csv_temp.replace(CSV_FILE)
    if metadata["unitsSource"] == "online":
        atomic_json(UNITS_FILE, unit_tree)
    atomic_json(METADATA_FILE, metadata)


import hashlib
import re

STATE = ROOT / ".nccu1152-v6.json"
BASE = "https://es.nccu.edu.tw/course/zh-TW/"

def query(route, term, code):
    url = (BASE + urllib.parse.quote(f":sem={term} :dp3={code} ", safe="") + "/"
           if route == "direct" else PROXY_URL + "/courses?" +
           urllib.parse.urlencode({"semester":term,"dp3":code}))
    req = urllib.request.Request(url, headers={"Accept":"application/json","User-Agent":"NCCUCourseData/6"})
    try:
        with urllib.request.urlopen(req, timeout=40) as res:
            data = json.loads(res.read().decode("utf-8-sig"))
    except urllib.error.HTTPError as e:
        body=e.read(1024)
        upstream=re.search(rb'"status"\s*:\s*(\d{3})',body)
        msg=f"HTTP {e.code}, upstream={upstream[1].decode() if upstream else '-'}, Ray={e.headers.get('CF-Ray','-')}"
        if e.code in (401,403,429) or (upstream and upstream[1] in (b'401',b'403',b'429')):
            raise SystemExit(msg)
        raise ValueError(msg) from e
    if not isinstance(data,list):
        raise ValueError("格式非課程陣列")
    for c in data:
        if not isinstance(c,dict) or not all(str(c.get(k) or '').strip() for k in ('subNum','subNam')):
            raise ValueError("課程缺少課號或名稱")
        marker = re.search(r'/teaschm/(\d{4})/',str(c.get('subSetUrl','')))
        if (str(c.get('semester') or term)!=term or str(c.get('s') or term[-1])!=term[-1]
                or (marker and marker[1]!=term)):
            raise ValueError("學期不符")
    return data

def summary(line):
    print(line)
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'],'a',encoding='utf8') as f:
            print(line,file=f)

def diagnose():
    summary('|學期|單位|路徑|秒數|結果|')
    summary('|---|---|---|---:|---|')
    hits=0
    for code in ('961','137'):
        for term in ('1152','1151'):
            for route in ('direct','worker'):
                start=time.monotonic()
                try:
                    data=query(route,term,code)
                    result=f'{len(data)} 門' if data else '空陣列'
                    hits+=int(bool(data) and term=='1152')
                except Exception as e:
                    result=str(e)[:150].replace('|','/').replace('\n',' ')
                summary(f'|{term}|{code}|{route}|{time.monotonic()-start:.1f}|{result}|')
                time.sleep(2)
    return 0 if hits else 1

def update():
    units=parse_units(json.loads(UNITS_FILE.read_text(encoding='utf-8-sig')))
    if len(units)<200:
        raise ValueError('單位清單不足，請檢查 data/units.json')
    fingerprint=hashlib.sha256(UNITS_FILE.read_bytes()).hexdigest()
    done={}
    if STATE.exists() and os.getenv('RESET')!='true':
        saved=json.loads(STATE.read_text())
        if saved.get('units')==fingerprint:
            done={k:v for k,v in saved['done'].items() if 0<=time.time()-v['ts']<86400}
    def save():
        atomic_json(STATE,dict(units=fingerprint,done=done))
    save()
    route=os.getenv('ROUTE','auto')
    routes=['direct','worker'] if route=='auto' else [route]
    pending=sorted([u for u in units if u['code'] not in done],key=lambda u:u['code']!='961')
    deadline=time.monotonic()+1800
    streak=0
    print(f'V6 | {route} | 已完成 {len(done)}/{len(units)}')
    for i,u in enumerate(pending):
        if streak>=3 or time.monotonic()>=deadline:
            print('連續三單位失敗' if streak>=3 else '達30分鐘上限')
            break
        if i%20==0:
            print(f'第 {i//20+1} 批')
            if i: time.sleep(8)
        code=u['code']
        for source in routes[:]:
            time.sleep(1.5)
            try:
                data=query(source,SEMESTER,code)
                if not data and code in ('961','137'):
                    raise ValueError('指標單位回傳空資料')
            except Exception as e:
                print(f'[WARN] {source} {code}: {e}')
                continue
            now=datetime.now(timezone.utc).isoformat(timespec='seconds')
            done[code]=dict(ts=time.time(),source=source,rows=[flatten_course(c,u,now) for c in data])
            save()
            print(f'[OK] {source} {code}：{len(data)} 門')
            routes.remove(source)
            routes.insert(0,source)
            streak=0
            break
        else:
            streak+=1
    missing=[u['code'] for u in units if u['code'] not in done]
    summary(f"1152：完成 {len(units)-len(missing)}/{len(units)} 個單位。")
    if missing:
        summary('未發布，尚缺：'+', '.join(missing[:20])+' 等。')
        return 1
    rows=deduplicate([r for u in units for r in done[u['code']]['rows']])
    previous=0
    if CSV_FILE.exists():
        with CSV_FILE.open(encoding='utf-8-sig',newline='') as f:
            previous=sum(1 for _ in csv.DictReader(f))
    if (len(rows)<max(500,previous*.85) or len({r['subNum'].strip() for r in rows})!=len(rows)
            or any(r['semester']!='1152' or not r['subNum'].strip() or not r['subNam'].strip() for r in rows)):
        done.clear()
        save()
        raise ValueError('資料量、學期或課號異常，停止更新，下次重抓')
    meta=dict(status='ok',semester=SEMESTER,updatedAtUtc=datetime.now(timezone.utc).isoformat(timespec='seconds'),
              courseCount=len(rows),unitCount=len(units),unitsSource='cached',failedUnits={},
              source=sorted({v['source'] for v in done.values()}))
    write_outputs(rows,None,meta)
    summary(f"驗證通過：{len(rows)} 門，待 Git 提交。")
    return 0

if __name__=='__main__':
    if '--clear' in sys.argv:
        atomic_json(STATE,dict(done={}))
    else:
        raise SystemExit(diagnose() if '--diagnose' in sys.argv else update())
