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


def atomic_json(path: Path, payload) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    temp.replace(path)


import re


class Pause(Exception): pass
BASE = "https://es.nccu.edu.tw/course/zh-TW/"

import socket
import ssl
import requests
import argparse

SESSION = requests.Session()
SESSION.headers.update({"Origin":"https://qrysub.nccu.edu.tw",
                        "Referer":"https://qrysub.nccu.edu.tw/",
                        "Accept":"application/json","User-Agent":"NCCUCourseData/12"})

def transport(route, url):
    if route == "requests":
        with SESSION.get(url, timeout=(12,20),allow_redirects=False) as r:
            return r.status_code, r.content
    req = urllib.request.Request(url,headers={"Accept":"application/json","User-Agent":"NCCUCourseData/12"})
    try:
        with urllib.request.urlopen(req,timeout=15) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read(1024)

def query(route, term, code):
    safe = ":=" if route=="requests" else ""
    url = BASE + urllib.parse.quote(f":sem={term} :dp3={code} ",safe=safe) + "/"
    status, body = transport(route,url)
    if status in (401,403,429):
        raise Pause(f"HTTP {status}，停止所有請求")
    if status != 200:
        raise ValueError(f"HTTP {status}")
    try:
        data = json.loads(body.decode("utf-8-sig"))
    except ValueError as e:
        raise ValueError("HTTP 200，但不是有效 JSON") from e
    if not isinstance(data,list):
        raise ValueError("格式非課程陣列")
    for c in data:
        if not isinstance(c,dict) or not all(str(c.get(k) or '').strip() for k in ('subNum','subNam')):
            raise ValueError("課程缺少課號或名稱")
        marker = re.search(r'/teaschm/(\d{4})/',str(c.get('subSetUrl','')))
        if not (c.get("semester") or marker or (c.get("y") and c.get("s"))):
            raise ValueError("缺少學期識別")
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

PROBES = ('961','601','703')

def stages():
    # Single independent transport probe; do not attribute its timings to another request.
    host = urllib.parse.urlsplit(BASE).hostname
    summary("### 獨立連線檢查（直連，非下方各次查詢的計時）")
    if urllib.request.getproxies().get("https") or urllib.request.getproxies().get("all"):
        summary("- 偵測到代理設定，實際查詢可能由代理解析網域，請以課程回應為準。")
    stage = "DNS"
    try:
        t = time.monotonic()
        socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)
        summary(f"- DNS 成功：{time.monotonic()-t:.3f} 秒")
        stage = "TCP（含重新解析）"
        t = time.monotonic()
        with socket.create_connection((host,443),timeout=10) as sock:
            summary(f"- {stage} 成功：{time.monotonic()-t:.3f} 秒")
            stage = "TLS"
            t = time.monotonic()
            with ssl.create_default_context().wrap_socket(sock,server_hostname=host) as channel:
                summary(f"- TLS 成功：{channel.version()}，{time.monotonic()-t:.3f} 秒")
    except OSError as e:
        summary(f"- {stage} 失敗：{type(e).__name__} {e}，後續階段未測試")

def reason(e):
    cause = getattr(e,"reason",e)
    if isinstance(cause, (ssl.SSLError,requests.exceptions.SSLError)):
        return "TLS 驗證或協商失敗"
    if isinstance(cause, socket.gaierror):
        return "DNS 解析失敗"
    if isinstance(e,requests.ConnectTimeout):
        return "建立連線逾時"
    if isinstance(e,requests.ReadTimeout):
        return "等待回應逾時"
    return f"{type(cause).__name__}: {str(cause)[:140]}".replace("|","/").replace("\n"," ")

def preflight():
    stages()
    results = {"urllib":{}, "requests":{}}
    summary("\n|單位|連線方式|秒數|HTTP 與資料驗證|\n|---|---|---:|---|")
    for code in PROBES:
        for route, cache in results.items():
            time.sleep(1)
            t=time.monotonic()
            try:
                data=query(route,SEMESTER,code)
                if not 0<len(data)<500:
                    raise ValueError(f'HTTP 200，門數異常：{len(data)}')
                cache[code]=data
                result=f'HTTP 200，{len(data)} 門'
            except (OSError,ValueError,Pause) as e:
                result=reason(e)
                if isinstance(e,Pause):
                    summary(f"|{code}|{route}|{time.monotonic()-t:.1f}|{result}|")
                    raise
            summary(f"|{code}|{route}|{time.monotonic()-t:.1f}|{result}|")
    routes=sorted((r for r in results if results[r]),key=lambda r:-len(results[r]))
    if not routes:
        raise Pause("兩種方式都未取得有效課程")
    summary("\n優先順序："+" → ".join(routes))
    cache={}
    for route in reversed(routes):
        cache.update(results[route])
    return routes,cache

def fetch(code,routes):
    for route in routes:
        time.sleep(1)
        try:
            return query(route,SEMESTER,code)
        except (OSError,ValueError) as e:
            print(f"[WARN] {route} {code}: {reason(e)}")
    raise ValueError('可用連線方式均失敗')

def run(diagnose=False):
    routes,cache=preflight()
    if diagnose:
        summary("僅診斷，未寫入資料。")
        return
    old = read(CSV_FILE)
    if len(old) < 2815:
        raise ValueError("基準檔不足 2815 門，請檢查")
    units = {u['code']:u for u in parse_units(json.loads(UNITS_FILE.read_text(encoding='utf-8-sig')))}
    if len(units)<279 or not set(PROBES)<=units.keys():
        raise ValueError('開課單位清單不完整')
    for code in ('703','753','971'):
        if code in units:
            units[code].update(collegeCode='ZA0',collegeName='資訊學院')
    start = time.monotonic()
    found = {}
    counts = {}
    failures = []
    streak = 0
    stamp = now()
    for code in sorted(units):
        if time.monotonic()-start>1800:
            raise Pause('已達 30 分鐘')
        try:
            data = cache[code] if code in cache else fetch(code,routes)
            if not data and code in (*PROBES,'651','652'):
                raise ValueError('核心單位回傳空白')
            if len(data)>=500:
                raise ValueError('疑似達筆數上限，需確認分頁')
            counts[code]=len(data)
            for item in data:
                key=str(item['subNum']).strip()
                found.setdefault(key,{})[code]=flatten_course(item,units[code],stamp)
            streak=0
            print(f'{code}: {len(data)}')
        except (OSError,ValueError) as e:
            print(f'[WARN] {code}: {e}')
            failures.append(code)
            streak+=1
            if streak>=3:
                raise Pause('連續三個單位失敗')
    if failures:
        raise Pause(f'未完成單位：{failures}')
    # 原檔部分課號只出現在全校查詢，逐系查詢未見者先保留。
    missing=old.keys()-found.keys()
    if len(missing)>len(old)*0.02:
        raise Pause(f'未比對到 {len(missing)} 門，超過 2%')
    rows=old.copy()
    extras=[]
    changed=0
    for key, choices in found.items():
        prev=old.get(key)
        preferred=prev['departmentCode'] if prev else key[:3]
        code=preferred if preferred in choices else next(iter(choices))
        row=choices[code]
        extras.extend(v for k,v in choices.items() if k!=code)
        if prev and preferred==code and (code not in ('703','753','971') or prev['collegeCode']=='ZA0') and json.loads(prev['rawJson'])==json.loads(row['rawJson']):
            continue
        rows[key]=row
        changed+=1
    summary(f'查詢完成 {len(counts)} 個單位；新增或變更 {changed} 門；保留未比對課程 {len(missing)} 門；共 {len(rows)} 門。')
    if not changed:
        return
    tmp=CSV_FILE.with_suffix('.tmp')
    with tmp.open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(rows.values())
    if read(tmp)!=rows:
        raise ValueError('回讀驗證失敗')
    atomic_json(METADATA_FILE,dict(version=12,semester=SEMESTER,status='review' if missing else 'ok',
        updatedAtUtc=now(),courseCount=len(rows),unitCount=len(counts),successfulUnits=list(counts),
        failedUnits={},unitCounts=counts,retainedCourseNumbers=sorted(missing),crossListings=extras))
    tmp.replace(CSV_FILE)

if __name__=='__main__':
    try:
        parser=argparse.ArgumentParser()
        parser.add_argument("--diagnose",action="store_true")
        run(parser.parse_args().diagnose)
    except Pause as e:
        summary(f'::warning::暫停更新：{e}。保留原檔，等待下次執行。')
