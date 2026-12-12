#!/usr/bin/env python3
"""Crawl NTU classroom timetables (115-1 & 115-2), diff changes, and rebuild index.html."""

import argparse
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
BASE_URL = "https://gra206.aca.ntu.edu.tw/classrm/index.php/acarm"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; NTU-Course-Scheduler-Sync/1.0)"}

TERMS = [
    ("115-1", "1151", ROOT / "courses_1151.json"),
    ("115-2", "1152", ROOT / "courses_1152.json"),
]

GROUPS = [
    ("資料學程", ["946"]),
    ("電機學群", ["901", "921", "941", "942", "943", "945"]),
    ("資訊學群", ["902", "922", "944"]),
    ("數學系及應數所", ["221"]),
]
PFX_GROUP = {p: g for g, ps in GROUPS for p in ps}
PFX_RANK = {p: i for i, p in enumerate([p for _, ps in GROUPS for p in ps])}
DAY_MAP = {"(一)": 1, "(二)": 2, "(三)": 3, "(四)": 4, "(五)": 5}
DAY_LABEL = {1: "一", 2: "二", 3: "三", 4: "四", 5: "五"}
DAY_ORD_TXT = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7}
PERIOD_ORDER = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "X", "A", "B", "C", "D"]
P_IDX = {p: i for i, p in enumerate(PERIOD_ORDER)}

TZ_TAIPEI = timezone(timedelta(hours=8))


def get_text(url: str, retries: int = 4) -> str:
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=25) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except Exception as e:
            last_err = e
            time.sleep(0.6 * (2 ** attempt))
    raise last_err


def clean_text(s: str) -> str:
    return unicodedata.normalize("NFC", (s or "").strip())


def clean_teacher(s: str) -> str:
    s = clean_text(s)
    s = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", s)
    return re.sub(r"\s+", " ", s)


def time_sort_key(t: str):
    m = re.search(r"\((.)\)\s*(\d+):(\d+)", t)
    if m:
        return (DAY_ORD_TXT.get(m.group(1), 9), int(m.group(2)), int(m.group(3)), t)
    return (9, 99, 99, t)


def fetch_room(sem_code: str, room: str):
    q = urllib.parse.urlencode({
        "SYearDDL": sem_code,
        "BuildingDDL": "%",
        "RoomDDL": room,
        "SelectButton": "查詢",
    })
    html = get_text(f"{BASE_URL}/webcr-use-new?{q}")
    m = re.search(r"var timeDT = (.*?);\r?\n", html, re.S)
    if not m:
        return room, None, "no_timeDT"
    try:
        dt = json.loads(m.group(1))
    except Exception as e:
        return room, None, f"json_err:{e}"
    entries = []
    for day_obj in dt:
        day_label = day_obj.get("Item", "")
        for k, v in day_obj.items():
            if k.startswith("Info") and isinstance(v, list):
                period = k[4:]
                for item in v:
                    if isinstance(item, dict):
                        entry = dict(item)
                        entry["_day"] = day_label
                        entry["_period"] = period
                        entries.append(entry)
    return room, entries, None


def crawl_semester(sem_code: str, rooms: list) -> list:
    t0 = time.time()
    all_entries = []
    errors = []

    with ThreadPoolExecutor(max_workers=16) as ex:
        futures = {ex.submit(fetch_room, sem_code, rm): rm for rm in rooms}
        for fut in as_completed(futures):
            rm = futures[fut]
            try:
                room, entries, err = fut.result()
                if err:
                    errors.append((room, err))
                elif entries:
                    all_entries.extend(entries)
            except Exception as e:
                errors.append((rm, str(e)))

    print(
        f"[{sem_code}] Crawled {len(rooms)} rooms in {time.time() - t0:.1f}s "
        f"(entries={len(all_entries)}, errors={len(errors)})",
        flush=True,
    )
    if len(errors) > 5:
        raise RuntimeError(f"[{sem_code}] Too many room fetch errors ({len(errors)}): {errors[:5]}")

    by_course = defaultdict(lambda: {
        "name": "",
        "teacher": "",
        "times": set(),
        "rooms": set(),
        "slots": set(),
        "day_rooms": defaultdict(set),
    })

    for e in all_entries:
        cono = clean_text(e.get("cr_cono", ""))
        pfx = cono.split()[0] if cono else ""
        if pfx not in PFX_GROUP:
            continue
        clas = clean_text(e.get("cr_clas", ""))
        key = (PFX_GROUP[pfx], pfx, cono, clas)
        rec = by_course[key]
        rec["name"] = clean_text(e.get("cr_cnam", ""))
        rec["teacher"] = clean_teacher(e.get("cr_tenam", ""))
        t = clean_text(e.get("cr_time", "")).replace("~", "–")
        rm = clean_text(e.get("cr_no", ""))
        if t:
            rec["times"].add(t)
        if rm:
            rec["rooms"].add(rm)
        d = DAY_MAP.get(e.get("_day", ""))
        p = e.get("_period", "")
        if d and p in P_IDX:
            rec["slots"].add((d, p))
            if rm:
                rec["day_rooms"][d].add(rm)

    courses = []
    for (g, pfx, cono, clas), rec in by_course.items():
        slots_sorted = sorted(rec["slots"], key=lambda x: (x[0], P_IDX[x[1]]))
        blocks = []
        for d, p in slots_sorted:
            idx = P_IDX[p]
            if blocks and blocks[-1]["day"] == d and blocks[-1]["end"] + 1 == idx:
                blocks[-1]["end"] = idx
                blocks[-1]["periods"].append(p)
            else:
                blocks.append({"day": d, "start": idx, "end": idx, "periods": [p]})
        if len(rec["rooms"]) > 1 and len(rec["day_rooms"]) > 1:
            parts = []
            for d in sorted(rec["day_rooms"]):
                rm_join = "、".join(sorted(rec["day_rooms"][d]))
                parts.append(f"{rm_join} ({DAY_LABEL[d]})")
            room_str = "、".join(parts)
        else:
            room_str = "、".join(sorted(rec["rooms"]))
        cid = f"{cono}_{clas}" if clas else cono
        courses.append({
            "id": cid,
            "code": cono,
            "cls": clas,
            "prefix": pfx,
            "group": g,
            "name": rec["name"],
            "teacher": rec["teacher"],
            "time": "、".join(sorted(rec["times"], key=time_sort_key)),
            "room": room_str,
            "days": sorted({d for d, _ in slots_sorted}),
            "slots": [[d, P_IDX[p]] for d, p in slots_sorted],
            "blocks": blocks,
        })

    courses.sort(key=lambda c: (PFX_RANK[c["prefix"]], c["code"], c["cls"]))
    return courses


def diff_courses(old_list: list, new_list: list) -> dict:
    old_map = {c["id"]: c for c in old_list}
    new_map = {c["id"]: c for c in new_list}

    added = [new_map[k] for k in sorted(new_map.keys() - old_map.keys())]
    removed = [old_map[k] for k in sorted(old_map.keys() - new_map.keys())]

    watch_fields = [
        ("name", "課名"),
        ("teacher", "授課老師"),
        ("time", "時間"),
        ("room", "教室"),
    ]
    modified = []
    for k in sorted(old_map.keys() & new_map.keys()):
        o, n = old_map[k], new_map[k]
        changes = []
        for field, label in watch_fields:
            if o.get(field) != n.get(field):
                changes.append((label, o.get(field, ""), n.get(field, "")))
        if not changes and (o.get("slots") != n.get("slots")):
            changes.append(("節次", str(o.get("slots")), str(n.get("slots"))))
        if changes:
            modified.append((n, changes))

    return {"added": added, "removed": removed, "modified": modified}


def format_course_label(c: dict) -> str:
    cls_str = f"（班次 {c['cls']}）" if c.get("cls") else ""
    return f"`{c['code']}`{cls_str} **{c['name']}**（{c.get('group', '')}）"


def build_diff_markdown(diffs_by_term: dict, counts_by_term: dict, now_str: str) -> str:
    lines = [
        f"偵測到臺大教室課表系統資料更新（檢查時間：`{now_str}` 台灣時間）。",
        "",
        "線上排課網頁將在約 1 分鐘內自動同步更新：https://hubert0916.github.io/ntu-course-scheduler/",
        "",
    ]
    for term_label, d in diffs_by_term.items():
        if not (d["added"] or d["removed"] or d["modified"]):
            continue
        old_n, new_n = counts_by_term[term_label]
        lines.append(
            f"## {term_label} 學期（{old_n} → {new_n} 門：新增 {len(d['added'])}、移除 {len(d['removed'])}、異動 {len(d['modified'])}）"
        )
        lines.append("")
        if d["added"]:
            lines.append("### ➕ 新增課程")
            for c in d["added"]:
                lines.append(f"- {format_course_label(c)}｜{c['teacher']}｜{c['time']}｜{c['room']}")
            lines.append("")
        if d["removed"]:
            lines.append("### ➖ 移除課程")
            for c in d["removed"]:
                lines.append(f"- {format_course_label(c)}｜{c['teacher']}｜{c['time']}｜{c['room']}")
            lines.append("")
        if d["modified"]:
            lines.append("### ✏️ 課程異動")
            for c, changes in d["modified"]:
                detail = "；".join(f"{lbl}：`{old}` → `{new}`" for lbl, old, new in changes)
                lines.append(f"- {format_course_label(c)}：{detail}")
            lines.append("")
    return "\n".join(lines).strip() + "\n"


def rebuild_index_html(courses_by_term: dict, updated_at: str):
    tpl = (SCRIPTS_DIR / "template.html").read_text(encoding="utf-8")
    data_js = json.dumps(courses_by_term, ensure_ascii=False).replace("</", "<\\/")
    html = tpl.replace("__COURSES_DATA__", data_js).replace("__UPDATED_AT__", updated_at)
    (ROOT / "index.html").write_text(html, encoding="utf-8")


def write_step_summary(msg: str):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(msg + "\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rebuild-only", action="store_true", help="Rebuild index.html from local JSONs without crawling")
    parser.add_argument("--check-only", action="store_true", help="Crawl and print diff without modifying files")
    args = parser.parse_args()

    now_str = datetime.now(TZ_TAIPEI).strftime("%Y-%m-%d %H:%M")

    if args.rebuild_only:
        courses_by_term = {}
        for term_label, _, path in TERMS:
            courses_by_term[term_label] = json.loads(path.read_text(encoding="utf-8"))
        rebuild_index_html(courses_by_term, now_str)
        print(f"Rebuilt index.html (updated_at={now_str})")
        return

    raw_rooms = json.loads(get_text(f"{BASE_URL}/get-classroom-by-building?building=%25"))
    rooms = [item["cr_no"] for item in raw_rooms.get("room_ls", [])]
    if len(rooms) < 500:
        raise RuntimeError(f"Unexpected room list length: {len(rooms)}; aborting to prevent data corruption.")
    print(f"Fetched {len(rooms)} rooms from NTU.", flush=True)

    new_by_term = {}
    diffs_by_term = {}
    counts_by_term = {}
    any_change = False

    for term_label, sem_code, path in TERMS:
        old_list = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        new_list = crawl_semester(sem_code, rooms)
        if old_list and len(new_list) < len(old_list) * 0.5:
            raise RuntimeError(
                f"[{term_label}] Course count dropped abnormally ({len(old_list)} -> {len(new_list)}); aborting."
            )
        d = diff_courses(old_list, new_list)
        new_by_term[term_label] = new_list
        diffs_by_term[term_label] = d
        counts_by_term[term_label] = (len(old_list), len(new_list))
        if d["added"] or d["removed"] or d["modified"]:
            any_change = True

    diff_file = ROOT / "diff_summary.md"
    if diff_file.exists():
        diff_file.unlink()

    if not any_change:
        msg = f"No course changes detected at {now_str} (115-1: {counts_by_term['115-1'][1]}, 115-2: {counts_by_term['115-2'][1]})."
        print(msg)
        write_step_summary(f"### ✅ NTU 課程同步檢查完成\n\n{msg}")
        return

    md = build_diff_markdown(diffs_by_term, counts_by_term, now_str)
    print("\n" + md)
    write_step_summary(md)

    if args.check_only:
        return

    for term_label, _, path in TERMS:
        path.write_text(json.dumps(new_by_term[term_label], ensure_ascii=False, indent=2), encoding="utf-8")
    rebuild_index_html(new_by_term, now_str)
    diff_file.write_text(md, encoding="utf-8")
    print("Updated JSON files, index.html, and diff_summary.md.")


if __name__ == "__main__":
    main()
