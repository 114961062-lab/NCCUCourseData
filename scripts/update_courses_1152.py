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


def request_json(url: str, request_name: str):
    last_error: Exception | None = None
    for attempt in range(1, RETRIES + 1):
        try:
            request = urllib.request.Request(
                url,
                headers={
                    "Accept": "application/json",
                    "User-Agent": "NCCUCourseData-GitHubActions/1.0",
                },
            )
            started = time.monotonic()
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                text = response.read().decode("utf-8-sig")
            print(f"[HTTP] {request_name} {response.status} {time.monotonic()-started:.1f}s")
            if "<!doctype html" in text.lower() or "<html" in text.lower():
                raise ValueError("回傳 HTML，不是 JSON")
            return json.loads(text)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError,
                UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            print(f"[WARN] {request_name} {attempt}/{RETRIES}: {exc}")
            if isinstance(exc, urllib.error.HTTPError):
                print("CF-Ray:", exc.headers.get("CF-Ray","-"), "Server:", exc.headers.get("Server","-"))
                print("回應摘要:", repr(exc.read(200).decode("utf8","replace")))
                if exc.code in (401,403,429):
                    raise SystemExit("請先確認存取權限或等待限流解除")
            last_error = exc
            if attempt < RETRIES:
                time.sleep(4 * attempt)
    raise RuntimeError(f"{request_name}抓取失敗：{last_error}")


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


DIRECT = os.getenv("NCCU_ROUTE","direct") == "direct"
BASE = "https://es.nccu.edu.tw/course/zh-TW/"
def course_url(code):
    if DIRECT:
        return BASE + urllib.parse.quote(f":sem={SEMESTER} :dp3={code} ",safe="") + "/"
    return PROXY_URL + "/courses?" + urllib.parse.urlencode({"semester":SEMESTER,"dp3":code})

def fetch_unit_courses(unit: dict) -> tuple[str, list[dict]]:
    payload = request_json(
        course_url(unit["code"]),
        f"{unit['code']} {unit['name']}",
    )
    if not isinstance(payload, list):
        raise ValueError(f"{unit['code']} 課程回傳格式不是陣列")
    if any(not isinstance(c,dict) or not c.get("subNum") or not c.get("subNam") or str(c.get("s") or "2")!="2" or str(c.get("semester") or SEMESTER)!=SEMESTER for c in payload):
        raise ValueError("課程欄位或學期不符")
    return unit["code"], payload


def read_existing_rows() -> dict[str, list[dict]]:
    if not CSV_FILE.exists():
        return {}
    grouped: dict[str, list[dict]] = {}
    with CSV_FILE.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            if row.get("semester") != SEMESTER: continue
            grouped.setdefault(row.get("departmentCode", "").upper(), []).append(row)
    return grouped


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


def main() -> int:
    print(f"V4｜讀取逾時 {TIMEOUT_SECONDS} 秒，最多 {RETRIES} 次")
    if "--probe" in sys.argv or os.getenv("NCCU_MODE")=="probe":
        passed = True
        for code in ["961","137"]:
            print(f"測試 {course_url(code)}")
            try:
                _, courses = fetch_unit_courses({"code":code,"name":"連線測試"})
                if not courses or not all(isinstance(c,dict) and c.get("subNum") and c.get("subNam") for c in courses):
                    raise ValueError("未取得有效課程")
                print(f"[OK] {code}：{len(courses)} 門，第一門：{courses[0]['subNam']}")
            except Exception as exc:
                print(f"[ERROR] {exc}")
                passed=False
            time.sleep(2)
        return 0 if passed else 1
    print(f"開始抓取政大 {SEMESTER} 學期課程")
    for origin in (("cached",) if DIRECT or "--local" in sys.argv else ("online","cached")):
        try:
            unit_tree = (request_json(f"{PROXY_URL}/units", "政大開課單位")
                         if origin == "online" else json.loads(UNITS_FILE.read_text(encoding="utf-8-sig")))
            units = parse_units(unit_tree)
            if len(units) < 200:
                raise ValueError(f"僅取得 {len(units)} 個單位，請核對清單")
            print(f"單位清單 {origin}: {len(units)}")
            break
        except Exception as exc:
            print(f"::warning::開課單位 {origin} 讀取失敗：{exc}")
    else:
        print("無可用開課單位，保留原檔")
        return 1

    state = ROOT / ".progress1152-v4.json"
    done = {}
    if state.exists():
        saved = json.loads(state.read_text(encoding="utf8"))
        if saved.get("semester") == SEMESTER:
            done = {k:v for k,v in saved["done"].items() if 0 <= time.time()-v["time"] < 86400}
    pending = sorted((u for u in units if u["code"] not in done),
                     key=lambda u: u["code"] != "961")
    print(f"本次待查 {len(pending)}/{len(units)}，優先測試尚未取得的 961")
    deadline = time.monotonic()+1800
    streak = 0
    for unit in pending:
        if time.monotonic() >= deadline or streak >= 3:
            print("::warning::連續失敗或已達30分鐘，暫停查詢")
            break
        time.sleep(1.5)
        try:
            code, courses = fetch_unit_courses(unit)
            if any(not isinstance(c,dict) or not c.get("subNum") or not c.get("subNam")
                   or str(c.get("semester") or SEMESTER)!=SEMESTER for c in courses):
                raise ValueError("課號、名稱或學期不符")
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            done[code] = dict(time=time.time(), rows=[flatten_course(c,unit,now) for c in courses])
            print(f"[OK] {code} {unit['name']}：{len(courses)}門")
            streak = 0
        except Exception as exc:
            print(f"[ERROR] {exc}")
            streak += 1
            if streak == 2:
                time.sleep(12)
        atomic_json(state,dict(semester=SEMESTER,done=done))
    missing = [u["code"] for u in units if u["code"] not in done]
    if missing:
        atomic_json(state,dict(semester=SEMESTER,done=done))
        print(f"尚缺 {len(missing)} 個單位，保留正式檔，下次接續。前10個：{missing[:10]}")
        return 1
    rows = deduplicate([row for u in units for row in done[u["code"]]["rows"]])
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    failures = {}

    if len(rows) < MIN_COURSES:
        print(f"課程總數異常（僅{len(rows)}門），停止更新。", file=sys.stderr)
        return 1

    metadata = {
        "status": "ok" if not failures else "partial_with_fallback",
        "semester": SEMESTER,
        "updatedAtUtc": fetched_at,
        "courseCount": len(rows),
        "unitCount": len(units),
        "unitsSource": origin,
        "failedUnits": failures,
        "source": BASE if DIRECT else PROXY_URL,
    }
    if not all(row["subNum"].strip() and row["semester"]==SEMESTER for row in rows):
        return 1
    write_outputs(rows, unit_tree, metadata)
    atomic_json(state,dict(semester=SEMESTER,done={}))
    print(f"完成：{len(units)}個單位、{len(rows)}門課程")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
