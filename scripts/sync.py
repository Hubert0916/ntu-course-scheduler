#!/usr/bin/env python3
"""Auto-discover NTU semesters (>= 115-1), crawl courses, diff changes, and rebuild index.html."""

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
NOL_SEARCH_URL = "https://nol.ntu.edu.tw/nol/coursesearch/search_result.php"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; NTU-Course-Scheduler-Sync/1.0)"}

# Automatically discover and sync all semesters >= MIN_SEMESTER (e.g. 1151, 1152, 1161, 1162...)
MIN_SEMESTER = 1151

GROUPS = [
    ("資料學程", ["946"]),
    ("電機學群", ["901", "921", "941", "942", "943", "945"]),
    ("資訊學群", ["902", "922", "944"]),
    ("數學系及應數所", ["221"]),
]
ALL_PREFIXES = [p for _, ps in GROUPS for p in ps]
PFX_GROUP = {p: g for g, ps in GROUPS for p in ps}
PFX_RANK = {p: i for i, p in enumerate([p for _, ps in GROUPS for p in ps])}
DAY_MAP = {"(一)": 1, "(二)": 2, "(三)": 3, "(四)": 4, "(五)": 5}
DAY_LABEL = {1: "一", 2: "二", 3: "三", 4: "四", 5: "五"}
DAY_ORD_TXT = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7}
PERIOD_ORDER = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "X", "A", "B", "C", "D"]
P_IDX = {p: i for i, p in enumerate(PERIOD_ORDER)}

TZ_TAIPEI = timezone(timedelta(hours=8))


def sem_code_to_label(sem_code: str) -> str:
    return f"{sem_code[:-1]}-{sem_code[-1]}"


def label_to_sem_code(label: str) -> str:
    return label.replace("-", "")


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


def discover_semesters(min_semester: int = MIN_SEMESTER) -> list:
    """Parse available semester codes (>= min_semester) from NTU's SYearDDL select."""
    html = get_text(f"{BASE_URL}/webcr-use-new")
    m = re.search(r'<select[^>]*name="SYearDDL"[^>]*>(.*?)</select>', html, re.S | re.I)
    if not m:
        raise RuntimeError("Could not locate SYearDDL semester dropdown on NTU page.")
    codes = re.findall(r'value="(\d{4})"', m.group(1))
    valid = sorted({c for c in codes if int(c) >= min_semester}, key=int)
    if not valid:
        raise RuntimeError(f"No semesters >= {min_semester} found in SYearDDL (found: {codes}).")
    return valid


def load_local_terms() -> dict:
    """Load all existing courses_XXXX.json files in repo root keyed by label (e.g. '115-2')."""
    result = {}
    for p in sorted(ROOT.glob("courses_*.json")):
        m = re.fullmatch(r"courses_(\d{4})\.json", p.name)
        if not m:
            continue
        sem_code = m.group(1)
        result[sem_code_to_label(sem_code)] = json.loads(p.read_text(encoding="utf-8"))
    return result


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


def discover_nol_semesters(limit: int = 8) -> list:
    """Read available historical semesters from NOL select_sem dropdown (newest first)."""
    try:
        html = get_text(NOL_SEARCH_URL)
        m = re.search(r"<SELECT[^>]*select_sem[^>]*>(.*?)</SELECT>", html, re.S | re.I)
        if m:
            sems = re.findall(r"value='([^']+)'", m.group(1))
            if sems:
                return sems[:limit]
    except Exception as e:
        print(f"[NOL] Failed to discover NOL semesters: {e}", flush=True)
    return ["115-1", "114-2", "114-1", "113-2", "113-1", "112-2", "112-1", "111-2"]


def fetch_nol_prefix(sem_label: str, pfx: str) -> dict:
    """Fetch official credits for a prefix in one NOL semester (handles 150/page pagination & E-taught codes)."""
    out = {}
    start = 0
    page_cnt = 150
    total = None
    while True:
        q = urllib.parse.urlencode({
            "current_sem": sem_label,
            "cstype": "5",
            "csname": pfx,
            "alltime": "yes",
            "allmr": "yes",
            "startrec": str(start),
            "page_cnt": str(page_cnt),
        })
        html = get_text(f"{NOL_SEARCH_URL}?{q}")
        if total is None:
            tm = re.search(r"共查詢到.*?<b>\s*(\d+)\s*</b>", html, re.S)
            total = int(tm.group(1)) if tm else 0
        if total == 0:
            break
        rows = re.findall(r'<tr[^>]*align="center"[^>]*>(.*?)</tr>', html, re.S | re.I)
        found = 0
        for row in rows:
            lm = re.search(r"print_table\.php\?course_id=([^&\"']+)&class=([^&\"']*)", row, re.I)
            if not lm:
                continue
            code = re.sub(r"\s+", " ", urllib.parse.unquote(lm.group(1)).strip())
            cls = urllib.parse.unquote(lm.group(2)).strip()
            tds = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S | re.I)
            cells = [re.sub(r"<[^>]+>", "", td).replace("&nbsp;", " ").strip() for td in tds]
            credit = None
            for idx, val in enumerate(cells):
                if re.fullmatch(r"[0-9A-Z]{3}[\sA-Z][0-9A-Z]{5}", val) and idx >= 1:
                    cstr = cells[idx - 1]
                    if re.fullmatch(r"\d+(?:\.\d+)?", cstr):
                        credit = float(cstr)
                        if credit.is_integer():
                            credit = int(credit)
                        break
            if credit is not None:
                out[(code, cls)] = credit
                out.setdefault((code, None), credit)
                found += 1
        start += page_cnt
        if start >= total or found == 0:
            break
    return out


def fetch_nol_credits_for_semesters(sem_labels: list) -> dict:
    """Fetch NOL credit maps for multiple semesters in parallel."""
    t0 = time.time()
    nol_data = {s: {} for s in sem_labels}
    with ThreadPoolExecutor(max_workers=12) as ex:
        futures = {
            ex.submit(fetch_nol_prefix, s, p): (s, p)
            for s in sem_labels
            for p in ALL_PREFIXES
        }
        for fut in as_completed(futures):
            s, p = futures[fut]
            try:
                nol_data[s].update(fut.result())
            except Exception as e:
                print(f"[NOL] Warning: failed {s}/{p}: {e}", flush=True)
    print(f"[NOL] Fetched credits for {len(sem_labels)} semester(s) in {time.time() - t0:.1f}s", flush=True)
    return nol_data


def attach_credits(courses: list, term_label: str, nol_data: dict, fallback_order: list, old_list: list = None):
    """Attach official NOL credits (exact semester -> historical NOL -> previous local value -> None)."""
    old_credits = {c["id"]: c.get("credits") for c in (old_list or []) if c.get("credits") is not None}
    exact_cnt = 0
    hist_cnt = 0
    miss_cnt = 0
    term_map = nol_data.get(term_label, {})
    for c in courses:
        code, cls = c["code"], c["cls"]
        cr = term_map.get((code, cls))
        if cr is None:
            cr = term_map.get((code, None))
        if cr is not None:
            c["credits"] = cr
            exact_cnt += 1
            continue
        for hs in fallback_order:
            hmap = nol_data.get(hs, {})
            cr = hmap.get((code, cls))
            if cr is None:
                cr = hmap.get((code, None))
            if cr is not None:
                c["credits"] = cr
                hist_cnt += 1
                break
        if cr is None:
            if c["id"] in old_credits:
                c["credits"] = old_credits[c["id"]]
                hist_cnt += 1
            else:
                c["credits"] = None
                miss_cnt += 1
    print(f"[{term_label}] Credits attached: exact={exact_cnt}, historical={hist_cnt}, tbd={miss_cnt}", flush=True)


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
        ("credits", "學分"),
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


def build_diff_markdown(diffs_by_term: dict, counts_by_term: dict, new_terms: list, now_str: str) -> str:
    lines = [
        f"偵測到臺大教室課表系統資料更新（檢查時間：`{now_str}` 台灣時間）。",
        "",
        "線上排課網頁將在約 1 分鐘內自動同步更新：https://hubert0916.github.io/ntu-course-scheduler/",
        "",
    ]

    if new_terms:
        lines.append(f"## 🆕 自動擴展新學期：{', '.join(new_terms)}")
        lines.append("")
        for t in new_terms:
            _, new_n = counts_by_term[t]
            d = diffs_by_term[t]
            by_g = defaultdict(int)
            for c in d["added"]:
                by_g[c["group"]] += 1
            breakdown = "、".join(f"{g} {by_g[g]}" for g, _ in GROUPS if by_g[g])
            lines.append(f"- **{t} 學期**：已自動建立 `courses_{label_to_sem_code(t)}.json` 並加入網頁學期選單，共收錄 **{new_n} 門**課程（{breakdown}）。")
        lines.append("")

    for term_label, d in diffs_by_term.items():
        if term_label in new_terms:
            continue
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
    ordered = dict(sorted(courses_by_term.items(), key=lambda kv: int(label_to_sem_code(kv[0]))))
    data_js = json.dumps(ordered, ensure_ascii=False).replace("</", "<\\/")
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
    parser.add_argument("--enrich-credits-only", action="store_true", help="Fetch NOL credits for local JSONs and rebuild index.html")
    parser.add_argument("--check-only", action="store_true", help="Crawl and print diff without modifying files")
    args = parser.parse_args()

    now_str = datetime.now(TZ_TAIPEI).strftime("%Y-%m-%d %H:%M")
    local_terms = load_local_terms()

    if args.rebuild_only:
        rebuild_index_html(local_terms, now_str)
        print(f"Rebuilt index.html with terms {sorted(local_terms.keys())} (updated_at={now_str})")
        return

    if args.enrich_credits_only:
        nol_sems = discover_nol_semesters(limit=8)
        all_sems = list(dict.fromkeys(sorted(local_terms.keys(), reverse=True) + nol_sems))
        nol_data = fetch_nol_credits_for_semesters(all_sems)
        for term_label, courses in local_terms.items():
            attach_credits(courses, term_label, nol_data, nol_sems, courses)
            sem_code = label_to_sem_code(term_label)
            (ROOT / f"courses_{sem_code}.json").write_text(
                json.dumps(courses, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        rebuild_index_html(local_terms, now_str)
        print(f"Enriched credits and rebuilt index.html (updated_at={now_str})")
        return

    discovered_codes = discover_semesters(MIN_SEMESTER)
    print(f"Discovered NTU semesters (>= {MIN_SEMESTER}): {discovered_codes}", flush=True)

    raw_rooms = json.loads(get_text(f"{BASE_URL}/get-classroom-by-building?building=%25"))
    rooms = [item["cr_no"] for item in raw_rooms.get("room_ls", [])]
    if len(rooms) < 500:
        raise RuntimeError(f"Unexpected room list length: {len(rooms)}; aborting to prevent data corruption.")
    print(f"Fetched {len(rooms)} rooms from NTU.", flush=True)

    discovered_labels = [sem_code_to_label(c) for c in discovered_codes]
    nol_hist_sems = discover_nol_semesters(limit=8)
    nol_query_sems = list(dict.fromkeys(list(reversed(discovered_labels)) + nol_hist_sems))
    nol_data = fetch_nol_credits_for_semesters(nol_query_sems)

    merged_terms = dict(local_terms)
    changed_files = {}
    diffs_by_term = {}
    counts_by_term = {}
    new_terms = []
    any_change = False

    for sem_code in discovered_codes:
        term_label = sem_code_to_label(sem_code)
        path = ROOT / f"courses_{sem_code}.json"
        is_new_term = term_label not in local_terms
        old_list = local_terms.get(term_label, [])
        new_list = crawl_semester(sem_code, rooms)

        if is_new_term:
            if not new_list:
                print(f"[{term_label}] New semester listed on NTU, but 0 matching courses published yet; skipping.", flush=True)
                continue
            new_terms.append(term_label)
        elif old_list and len(new_list) < len(old_list) * 0.5:
            raise RuntimeError(
                f"[{term_label}] Course count dropped abnormally ({len(old_list)} -> {len(new_list)}); aborting."
            )

        attach_credits(new_list, term_label, nol_data, nol_hist_sems, old_list)

        d = diff_courses(old_list, new_list)
        diffs_by_term[term_label] = d
        counts_by_term[term_label] = (len(old_list), len(new_list))

        if is_new_term or d["added"] or d["removed"] or d["modified"]:
            any_change = True
            merged_terms[term_label] = new_list
            changed_files[path] = new_list

    diff_file = ROOT / "diff_summary.md"
    if diff_file.exists():
        diff_file.unlink()
    new_terms_flag = ROOT / "new_terms.txt"
    if new_terms_flag.exists():
        new_terms_flag.unlink()

    if not any_change:
        summary_counts = ", ".join(f"{t}: {counts_by_term[t][1]}" for t in counts_by_term)
        msg = f"No course changes detected at {now_str} ({summary_counts})."
        print(msg)
        write_step_summary(f"### ✅ NTU 課程同步檢查完成\n\n{msg}")
        return

    md = build_diff_markdown(diffs_by_term, counts_by_term, new_terms, now_str)
    print("\n" + md)
    write_step_summary(md)

    if args.check_only:
        return

    for path, course_list in changed_files.items():
        path.write_text(json.dumps(course_list, ensure_ascii=False, indent=2), encoding="utf-8")
    rebuild_index_html(merged_terms, now_str)
    diff_file.write_text(md, encoding="utf-8")
    if new_terms:
        new_terms_flag.write_text(", ".join(new_terms), encoding="utf-8")
    print(f"Updated {len(changed_files)} JSON file(s), index.html, and diff_summary.md.")


if __name__ == "__main__":
    main()
