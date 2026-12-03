"""Core of the laptop tracker: schema, rules, queries.

The tracker only records what people report. It never touches a disk or device.
"""
import hashlib
import json
import re
import sqlite3
from datetime import date
from pathlib import Path

STATES = ["INTAKE", "TRIAGE", "WIPE_PENDING", "WIPED", "IMAGED", "TESTED",
          "READY", "HANDED_OUT", "RECYCLE"]
FINAL = ("HANDED_OUT", "RECYCLE")
STORAGE = ("ssd", "hdd", "emmc", "none")
CHAIN = STATES[:8]

# Allowed next states for each state (rule 1).
ALLOWED = {s: [] for s in STATES}
for _a, _b in zip(CHAIN, CHAIN[1:]):
    ALLOWED[_a].append(_b)
ALLOWED["TESTED"].append("IMAGED")
for _s in STATES:
    if _s not in FINAL:
        ALLOWED[_s].append("RECYCLE")

SCHEMA = """
CREATE TABLE laptop(tag TEXT PRIMARY KEY, serial TEXT, model TEXT, donor_ref TEXT,
  storage TEXT, state TEXT, received TEXT, updated TEXT, hold INTEGER DEFAULT 0);
CREATE TABLE event(id INTEGER PRIMARY KEY AUTOINCREMENT, tag TEXT, at TEXT, action TEXT,
  from_state TEXT, to_state TEXT, operator TEXT, note TEXT);
CREATE TABLE wipe(id INTEGER PRIMARY KEY AUTOINCREMENT, tag TEXT, at TEXT, tool TEXT,
  version TEXT, method TEXT, result TEXT, operator TEXT, verifier TEXT,
  report_name TEXT, report_sha256 TEXT, tool_note TEXT);
CREATE TABLE image(id INTEGER PRIMARY KEY AUTOINCREMENT, tag TEXT, at TEXT, image TEXT,
  version TEXT, operator TEXT);
CREATE TABLE test(id INTEGER PRIMARY KEY AUTOINCREMENT, tag TEXT, at TEXT, result TEXT,
  operator TEXT, items_json TEXT);
CREATE TABLE handout(id INTEGER PRIMARY KEY AUTOINCREMENT, tag TEXT, at TEXT,
  recipient_ref TEXT, operator TEXT);
CREATE TABLE config(key TEXT PRIMARY KEY, value TEXT);
CREATE TRIGGER event_no_update BEFORE UPDATE ON event
BEGIN SELECT RAISE(ABORT, 'event log is append-only'); END;
CREATE TRIGGER event_no_delete BEFORE DELETE ON event
BEGIN SELECT RAISE(ABORT, 'event log is append-only'); END;
"""


class RuleError(Exception):
    """A rule refused the action (exit code 1)."""

    def __init__(self, code, tag, text):
        super().__init__(f"{code} {tag}: {text}")
        self.code, self.tag, self.text = code, tag, text


class DataError(Exception):
    """Usage, file, or data error (exit code 2)."""


def days_between(later, earlier):
    return (date.fromisoformat(later) - date.fromisoformat(earlier)).days


def version_parts(text):
    parts = re.findall(r"\d+", str(text))
    return [int(p) for p in parts]


def version_at_least(version, minimum):
    a, b = version_parts(version), version_parts(minimum)
    if not a:
        return False
    n = max(len(a), len(b))
    a += [0] * (n - len(a))
    b += [0] * (n - len(b))
    return a >= b


def check_id(value, label, tag="-"):
    """Reject an empty ID, an ID with a space, or one that looks like an email (LAP020)."""
    if value is None or value == "" or "@" in value or re.search(r"\s", value):
        raise RuleError("LAP020", tag, f"{label} must be a short code without '@' or spaces")
    return value


class Tracker:
    def __init__(self, path, today):
        date.fromisoformat(today)
        self.today = today
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row

    @classmethod
    def create(cls, path, today):
        if Path(path).exists():
            raise DataError(f"file exists: {path}")
        t = cls(path, today)
        t.db.executescript(SCHEMA)
        t.db.commit()
        return t

    @classmethod
    def open(cls, path, today):
        if not Path(path).is_file():
            raise DataError(f"database not found: {path}")
        return cls(path, today)

    def close(self):
        self.db.close()

    # ---- helpers ----
    def get(self, tag):
        row = self.db.execute("SELECT * FROM laptop WHERE tag=?", (tag,)).fetchone()
        if row is None:
            raise DataError(f"{tag}: laptop not found")
        return row

    def add_event(self, tag, action, frm, to, operator="", note=""):
        self.db.execute(
            "INSERT INTO event(tag,at,action,from_state,to_state,operator,note) VALUES(?,?,?,?,?,?,?)",
            (tag, self.today, action, frm, to, operator, note or ""))

    def set_state(self, tag, to):
        self.db.execute("UPDATE laptop SET state=?, updated=? WHERE tag=?", (to, self.today, tag))

    def passing_wipe(self, tag):
        return self.db.execute("SELECT 1 FROM wipe WHERE tag=? AND result='pass'", (tag,)).fetchone()

    def tool_config(self):
        row = self.db.execute("SELECT value FROM config WHERE key='tools'").fetchone()
        return json.loads(row["value"]) if row else {"tools": [], "two_person": True}

    # ---- commands ----
    def config_tools(self, path):
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            tools = data["tools"]
            for t in tools:
                t["name"], t["min_version"], list(t["methods"])
            two = bool(data.get("two_person", True))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise DataError(f"bad tool list: {exc}")
        self.db.execute("INSERT OR REPLACE INTO config VALUES('tools',?)",
                        (json.dumps({"tools": tools, "two_person": two}),))
        self.db.commit()
        return len(tools)

    def intake(self, serial, model, donor_ref=None, storage="ssd", note=None):
        if storage not in STORAGE:
            raise DataError(f"storage must be one of {', '.join(STORAGE)}")
        if donor_ref is not None:
            check_id(donor_ref, "donor ref")
        n = self.db.execute("SELECT COUNT(*) FROM laptop").fetchone()[0] + 1
        tag = f"LT-{n:04d}"
        self.db.execute("INSERT INTO laptop VALUES(?,?,?,?,?,?,?,?,0)",
                        (tag, serial, model, donor_ref, storage, "INTAKE", self.today, self.today))
        self.add_event(tag, "intake", None, "INTAKE", "", note)
        self.db.commit()
        return tag

    def _gate(self, lt, to, note):
        tag = lt["tag"]
        if to == "WIPED":
            if lt["storage"] == "none":
                if not note:
                    raise RuleError("LAP005", tag, "storage is none: give --note to move to WIPED")
            elif not self.passing_wipe(tag):
                raise RuleError("LAP002", tag, "no passing wipe record")
        elif to == "IMAGED":
            if not self.db.execute("SELECT 1 FROM image WHERE tag=?", (tag,)).fetchone():
                raise RuleError("LAP006", tag, "no image record")
        elif to == "TESTED":
            row = self.db.execute("SELECT result FROM test WHERE tag=? ORDER BY id DESC LIMIT 1", (tag,)).fetchone()
            if not row or row["result"] != "pass":
                raise RuleError("LAP007", tag, "no passing test record")
        elif to == "READY" and lt["hold"]:
            raise RuleError("LAP008", tag, "laptop is on hold")

    def move(self, tag, to, note=None):
        lt = self.get(tag)
        if to not in STATES:
            raise DataError(f"unknown state: {to}")
        if to not in ALLOWED[lt["state"]]:
            raise RuleError("LAP001", tag, f"move {lt['state']} to {to} is not allowed")
        self._gate(lt, to, note)
        self.set_state(tag, to)
        self.add_event(tag, "move", lt["state"], to, "", note)
        self.db.commit()
        return lt["state"], to

    def hold(self, tag, on):
        lt = self.get(tag)
        self.db.execute("UPDATE laptop SET hold=? WHERE tag=?", (1 if on else 0, tag))
        self.add_event(tag, "hold-on" if on else "hold-off", lt["state"], lt["state"])
        self.db.commit()

    def wipe_record(self, tag, tool, version, method, result, operator,
                    verifier=None, report_file=None, tool_note=None):
        lt = self.get(tag)
        check_id(operator, "operator", tag)
        if verifier is not None:
            check_id(verifier, "verifier", tag)
        if result not in ("pass", "fail"):
            raise DataError("result must be pass or fail")
        if lt["storage"] == "none":
            raise RuleError("LAP005", tag, "storage is none: no wipe record; use move WIPED with --note")
        if lt["state"] != "WIPE_PENDING":
            raise RuleError("LAP002", tag, f"wipe record needs state WIPE_PENDING, not {lt['state']}")
        cfg = self.tool_config()
        entry = next((t for t in cfg["tools"] if t["name"] == tool), None)
        if entry is None:
            raise RuleError("LAP003", tag, f"tool '{tool}' is not on the approved list")
        if not version_at_least(version, entry["min_version"]):
            raise RuleError("LAP003", tag, f"version {version} is below minimum {entry['min_version']}")
        if method not in entry["methods"]:
            raise RuleError("LAP003", tag, f"method '{method}' is not approved for {tool}")
        if cfg["two_person"]:
            if not verifier:
                raise RuleError("LAP004", tag, "a verifier is required")
            if verifier == operator:
                raise RuleError("LAP004", tag, "verifier must differ from operator")
        name = sha = ""
        if report_file:
            p = Path(report_file)
            if not p.is_file():
                raise DataError(f"report file not found: {report_file}")
            name, sha = p.name, hashlib.sha256(p.read_bytes()).hexdigest()
        self.db.execute(
            "INSERT INTO wipe(tag,at,tool,version,method,result,operator,verifier,report_name,report_sha256,tool_note)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (tag, self.today, tool, version, method, result, operator, verifier or "", name, sha, tool_note or ""))
        if result == "pass":
            self.set_state(tag, "WIPED")
            self.add_event(tag, "wipe-record", "WIPE_PENDING", "WIPED", operator, tool_note)
        else:
            self.db.execute("UPDATE laptop SET updated=? WHERE tag=?", (self.today, tag))
            self.add_event(tag, "wipe-record-fail", "WIPE_PENDING", "WIPE_PENDING", operator,
                           tool_note or "tool reported fail")
        self.db.commit()
        return result

    def image_record(self, tag, image, version, operator):
        lt = self.get(tag)
        check_id(operator, "operator", tag)
        if lt["state"] not in ("WIPED", "TESTED"):
            raise RuleError("LAP006", tag, f"image record needs a recorded wipe (state WIPED), not {lt['state']}")
        self.db.execute("INSERT INTO image(tag,at,image,version,operator) VALUES(?,?,?,?,?)",
                        (tag, self.today, image, version, operator))
        self.add_event(tag, "image-record", lt["state"], lt["state"], operator, image)
        self.db.commit()

    def test_record(self, tag, result, operator, items=()):
        lt = self.get(tag)
        check_id(operator, "operator", tag)
        if result not in ("pass", "fail"):
            raise DataError("result must be pass or fail")
        d = {}
        for it in items:
            k, sep, v = it.partition("=")
            if not sep or not k:
                raise DataError(f"item must be name=value: {it}")
            d[k] = v
        if lt["state"] not in ("IMAGED", "TESTED"):
            raise RuleError("LAP007", tag, f"test record needs state IMAGED, not {lt['state']}")
        self.db.execute("INSERT INTO test(tag,at,result,operator,items_json) VALUES(?,?,?,?,?)",
                        (tag, self.today, result, operator, json.dumps(d, sort_keys=True)))
        self.add_event(tag, "test-record", lt["state"], lt["state"], operator, f"test {result}")
        self.db.commit()

    def handout(self, tag, recipient_ref, operator):
        lt = self.get(tag)
        check_id(operator, "operator", tag)
        if not recipient_ref:
            raise RuleError("LAP009", tag, "recipient ref is required")
        check_id(recipient_ref, "recipient ref", tag)
        if lt["state"] != "READY":
            raise RuleError("LAP009", tag, f"hand-out needs state READY, not {lt['state']}")
        if lt["hold"]:
            raise RuleError("LAP009", tag, "laptop is on hold")
        self.db.execute("INSERT INTO handout(tag,at,recipient_ref,operator) VALUES(?,?,?,?)",
                        (tag, self.today, recipient_ref, operator))
        self.set_state(tag, "HANDED_OUT")
        self.add_event(tag, "handout", "READY", "HANDED_OUT", operator, recipient_ref)
        self.db.commit()

    # ---- queries ----
    def show(self, tag):
        lt = self.get(tag)
        out = {"laptop": dict(lt)}
        for tbl in ("event", "wipe", "image", "test", "handout"):
            out[tbl] = [dict(r) for r in self.db.execute(f"SELECT * FROM {tbl} WHERE tag=? ORDER BY id", (tag,))]
        return out

    def list(self, state=None):
        if state and state not in STATES:
            raise DataError(f"unknown state: {state}")
        sql = "SELECT * FROM laptop" + (" WHERE state=?" if state else "") + " ORDER BY tag"
        return [dict(r) for r in self.db.execute(sql, (state,) if state else ())]

    def report(self):
        rows = self.db.execute("SELECT * FROM laptop").fetchall()
        by_state = {s: 0 for s in STATES}
        open_days, done_days = [], []
        for r in rows:
            by_state[r["state"]] += 1
            if r["state"] == "HANDED_OUT":
                h = self.db.execute("SELECT at FROM handout WHERE tag=? ORDER BY id DESC LIMIT 1", (r["tag"],)).fetchone()
                done_days.append(days_between(h["at"] if h else r["updated"], r["received"]))
            elif r["state"] == "RECYCLE":
                done_days.append(days_between(r["updated"], r["received"]))
            else:
                open_days.append(days_between(self.today, r["received"]))

        def avg(xs):
            return round(sum(xs) / len(xs), 1) if xs else None

        def count(tbl, res):
            return self.db.execute(f"SELECT COUNT(*) FROM {tbl} WHERE result=?", (res,)).fetchone()[0]

        return {
            "today": self.today, "total": len(rows), "by_state": by_state,
            "no_storage": sum(1 for r in rows if r["storage"] == "none"),
            "open": {"count": len(open_days), "avg_days": avg(open_days)},
            "finished": {"count": len(done_days), "avg_days": avg(done_days)},
            "wipe": {"pass": count("wipe", "pass"), "fail": count("wipe", "fail")},
            "test": {"pass": count("test", "pass"), "fail": count("test", "fail")},
        }

    def check(self):
        found = []
        for lt in self.db.execute("SELECT * FROM laptop ORDER BY tag").fetchall():
            tag, state = lt["tag"], lt["state"]
            wipes = self.db.execute("SELECT * FROM wipe WHERE tag=?", (tag,)).fetchall()
            images = self.db.execute("SELECT * FROM image WHERE tag=?", (tag,)).fetchall()
            if any(w["at"] > i["at"] for w in wipes for i in images):
                found.append(("ERROR", "LAP010", tag, "wipe record is dated after the image record"))
            if (state in ("IMAGED", "TESTED", "READY", "HANDED_OUT") and lt["storage"] != "none"
                    and not any(w["result"] == "pass" for w in wipes)):
                found.append(("ERROR", "LAP011", tag, f"state {state} with no passing wipe record"))
            fails = sum(1 for w in wipes if w["result"] == "fail")
            if state == "WIPE_PENDING" and fails >= 3:
                found.append(("ERROR", "LAP012", tag, f"{fails} failed wipe records"))
            age = days_between(self.today, lt["updated"])
            if state not in FINAL and age > 30:
                found.append(("WARN", "LAP013", tag, f"in state {state} for {age} days"))
            if state == "WIPE_PENDING" and age > 7:
                found.append(("WARN", "LAP014", tag, f"in WIPE_PENDING for {age} days"))
            if any(w["result"] == "pass" and not w["report_name"] for w in wipes):
                found.append(("WARN", "LAP015", tag, "passing wipe record has no report name"))
        return found
