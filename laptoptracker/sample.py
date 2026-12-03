"""Write a synthetic sample database and tool list. All data is invented."""
import hashlib
import json
from datetime import date, timedelta
from pathlib import Path

from .core import CHAIN, DataError, Tracker

SAMPLE_TODAY = "2026-03-01"
TOOLS = {"tools": [{"name": "ExampleWipeTool", "min_version": "1.0",
                    "methods": ["overwrite", "firmware-erase"]}], "two_person": True}


def _final_state(i):
    if i <= 8:
        return "HANDED_OUT"
    for last, state in ((14, "READY"), (18, "TESTED"), (23, "IMAGED"), (27, "WIPED"),
                        (32, "WIPE_PENDING"), (36, "TRIAGE"), (38, "INTAKE"), (39, "RECYCLE")):
        if i <= last:
            return state
    return "WIPE_PENDING"  # laptop 40


def _updated(i):
    if i <= 8:
        return date(2026, 2, 20) + timedelta(days=i % 8)
    if i == 32:
        return date(2026, 2, 20)  # planted: WIPE_PENDING for 9 days
    if i == 36:
        return date(2026, 1, 15)  # planted: TRIAGE for 45 days
    if i == 40:
        return date(2026, 2, 27)  # planted: three failed wipe records
    if 28 <= i <= 31:
        return date(2026, 2, 25) + timedelta(days=(i - 28) % 4)
    return date(2026, 2, 22) + timedelta(days=i % 7)


def build_sample(out_dir):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    db_path = out / "refurb.db"
    if db_path.exists():
        raise DataError(f"file exists: {db_path}")
    t = Tracker.create(db_path, SAMPLE_TODAY)
    sql = t.db.execute
    for i in range(1, 41):
        tag = f"LT-{i:04d}"
        storage = "none" if i in (13, 26) else ("ssd", "hdd", "emmc")[i % 3]
        final = _final_state(i)
        path = ["INTAKE", "TRIAGE", "RECYCLE"] if final == "RECYCLE" else CHAIN[:CHAIN.index(final) + 1]
        end = _updated(i)
        day = lambda j: (end - timedelta(days=len(path) - 1 - j)).isoformat()
        op, ver = f"V-{i % 5 + 1:02d}", f"V-{(i + 1) % 5 + 6:02d}"
        sql("INSERT INTO laptop VALUES(?,?,?,?,?,?,?,?,?)",
            (tag, f"SN-DEMO-{i:04d}", ("ModelA 14", "ModelB 15")[i % 2], f"D-{i:04d}", storage,
             final, day(0), end.isoformat(), 1 if i == 12 else 0))
        sql("INSERT INTO event(tag,at,action,from_state,to_state,operator,note) VALUES(?,?,?,?,?,?,?)",
            (tag, day(0), "intake", None, "INTAKE", "", ""))
        for j in range(1, len(path)):
            at, to = day(j), path[j]
            note = "drive removed" if to == "WIPED" and storage == "none" else ""
            sql("INSERT INTO event(tag,at,action,from_state,to_state,operator,note) VALUES(?,?,?,?,?,?,?)",
                (tag, at, "move", path[j - 1], to, op, note))
            if to == "WIPED" and storage != "none" and i not in (21, 22):
                sql("INSERT INTO wipe(tag,at,tool,version,method,result,operator,verifier,report_name,"
                    "report_sha256,tool_note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (tag, at, "ExampleWipeTool", "1.2", "overwrite", "pass", op, ver,
                     f"report-{tag}.txt", hashlib.sha256(tag.encode()).hexdigest(), ""))
            elif to == "IMAGED":
                sql("INSERT INTO image(tag,at,image,version,operator) VALUES(?,?,?,?,?)",
                    (tag, at, "ExampleImage", "3.1", op))
            elif to == "TESTED":
                sql("INSERT INTO test(tag,at,result,operator,items_json) VALUES(?,?,?,?,?)",
                    (tag, at, "pass", op, '{"battery": "ok", "keyboard": "ok"}'))
            elif to == "HANDED_OUT":
                sql("INSERT INTO handout(tag,at,recipient_ref,operator) VALUES(?,?,?,?)",
                    (tag, at, f"R-{i:04d}", op))
    # Planted problems.
    img_at = sql("SELECT at FROM image WHERE tag='LT-0023'").fetchone()["at"]
    later = (date.fromisoformat(img_at) + timedelta(days=2)).isoformat()
    sql("UPDATE wipe SET at=? WHERE tag='LT-0023'", (later,))  # LAP010
    for k in range(3):  # LAP012
        sql("INSERT INTO wipe(tag,at,tool,version,method,result,operator,verifier,report_name,"
            "report_sha256,tool_note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("LT-0040", f"2026-02-{25 + k}", "ExampleWipeTool", "1.2", "overwrite", "fail",
             "V-01", "V-07", "", "", "tool reported fail"))
    t.db.commit()
    t.close()
    (out / "tools.json").write_text(json.dumps(TOOLS, indent=2) + "\n", encoding="utf-8")
    return db_path, out / "tools.json"
