import csv
import io
import json
import re
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from laptoptracker import cli
from laptoptracker.core import DataError, RuleError, Tracker
from laptoptracker.sample import build_sample

TODAY = "2026-03-01"
TOOLS = {"tools": [{"name": "ExampleWipeTool", "min_version": "1.0",
                    "methods": ["overwrite", "firmware-erase"]}], "two_person": True}
GOOD = dict(tool="ExampleWipeTool", version="1.2", method="overwrite", result="pass",
            operator="V-01", verifier="V-02")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.t = Tracker.create(self.dir / "t.db", TODAY)
        tf = self.dir / "tools.json"
        tf.write_text(json.dumps(TOOLS))
        self.t.config_tools(tf)

    def tearDown(self):
        self.t.close()
        self.tmp.cleanup()

    def laptop(self, state="INTAKE", storage="ssd"):
        """Make a laptop and walk it to state through valid actions."""
        tag = self.t.intake("SN-X", "ModelA 14", storage=storage)
        if state == "RECYCLE":
            self.t.move(tag, "RECYCLE")
            return tag
        order = ["INTAKE", "TRIAGE", "WIPE_PENDING", "WIPED", "IMAGED", "TESTED", "READY", "HANDED_OUT"]
        for s in order[1:order.index(state) + 1]:
            if s == "WIPED":
                if storage == "none":
                    self.t.move(tag, s, note="drive removed")
                else:
                    self.t.wipe_record(tag, **GOOD)
            elif s == "IMAGED":
                self.t.image_record(tag, "Img", "1", "V-01")
                self.t.move(tag, s)
            elif s == "TESTED":
                self.t.test_record(tag, "pass", "V-01")
                self.t.move(tag, s)
            elif s == "HANDED_OUT":
                self.t.handout(tag, "R-0001", "V-01")
            else:
                self.t.move(tag, s)
        return tag

    def state(self, tag):
        return self.t.get(tag)["state"]

    def code(self, fn, *a, **k):
        with self.assertRaises(RuleError) as cm:
            fn(*a, **k)
        return cm.exception.code


class TestWorkflow(Base):
    def test_valid_path(self):
        tag = self.laptop("HANDED_OUT")
        self.assertEqual(self.state(tag), "HANDED_OUT")

    def test_skip_refused(self):
        tag = self.laptop("INTAKE")
        self.assertEqual(self.code(self.t.move, tag, "WIPE_PENDING"), "LAP001")
        self.assertEqual(self.state(tag), "INTAKE")

    def test_final_states(self):
        for st in ("HANDED_OUT", "RECYCLE"):
            tag = self.laptop(st)
            self.assertEqual(self.code(self.t.move, tag, "RECYCLE"), "LAP001")
            self.assertEqual(self.code(self.t.move, tag, "TRIAGE"), "LAP001")

    def test_recycle_from_any_state(self):
        for st in ("INTAKE", "TRIAGE", "WIPE_PENDING", "WIPED", "IMAGED", "TESTED", "READY"):
            tag = self.laptop(st)
            self.t.move(tag, "RECYCLE")
            self.assertEqual(self.state(tag), "RECYCLE")

    def test_tested_back_to_imaged(self):
        tag = self.laptop("TESTED")
        self.t.move(tag, "IMAGED")
        self.assertEqual(self.state(tag), "IMAGED")

    def test_event_row_per_move(self):
        tag = self.laptop("TRIAGE")
        n = self.t.db.execute("SELECT COUNT(*) FROM event WHERE tag=?", (tag,)).fetchone()[0]
        self.assertEqual(n, 2)  # intake + one move
        self.t.move(tag, "WIPE_PENDING")
        rows = self.t.db.execute("SELECT * FROM event WHERE tag=? ORDER BY id", (tag,)).fetchall()
        self.assertEqual((rows[-1]["from_state"], rows[-1]["to_state"]), ("TRIAGE", "WIPE_PENDING"))

    def test_event_is_append_only(self):
        tag = self.laptop("TRIAGE")
        with self.assertRaises(sqlite3.DatabaseError):
            self.t.db.execute("UPDATE event SET note='x' WHERE tag=?", (tag,))
        with self.assertRaises(sqlite3.DatabaseError):
            self.t.db.execute("DELETE FROM event WHERE tag=?", (tag,))
        self.assertGreaterEqual(self.t.db.execute("SELECT COUNT(*) FROM event").fetchone()[0], 2)


class TestWipeGate(Base):
    def test_pass_moves_to_wiped(self):
        tag = self.laptop("WIPE_PENDING")
        self.t.wipe_record(tag, **GOOD)
        self.assertEqual(self.state(tag), "WIPED")

    def test_fail_stays_with_note(self):
        tag = self.laptop("WIPE_PENDING")
        self.t.wipe_record(tag, **{**GOOD, "result": "fail"})
        self.assertEqual(self.state(tag), "WIPE_PENDING")
        note = self.t.db.execute("SELECT note FROM event WHERE tag=? ORDER BY id DESC", (tag,)).fetchone()[0]
        self.assertTrue(note)

    def test_unapproved_tool(self):
        tag = self.laptop("WIPE_PENDING")
        self.assertEqual(self.code(self.t.wipe_record, tag, **{**GOOD, "tool": "Other"}), "LAP003")

    def test_empty_list_refuses(self):
        tf = self.dir / "empty.json"
        tf.write_text('{"tools":[],"two_person":true}')
        self.t.config_tools(tf)
        tag = self.laptop("WIPE_PENDING")
        self.assertEqual(self.code(self.t.wipe_record, tag, **GOOD), "LAP003")

    def test_low_version(self):
        tag = self.laptop("WIPE_PENDING")
        self.assertEqual(self.code(self.t.wipe_record, tag, **{**GOOD, "version": "0.9.9"}), "LAP003")
        self.t.wipe_record(tag, **{**GOOD, "version": "1.0.0"})  # equal to minimum passes
        self.assertEqual(self.state(tag), "WIPED")

    def test_unknown_method(self):
        tag = self.laptop("WIPE_PENDING")
        self.assertEqual(self.code(self.t.wipe_record, tag, **{**GOOD, "method": "magic"}), "LAP003")

    def test_same_operator_and_verifier(self):
        tag = self.laptop("WIPE_PENDING")
        self.assertEqual(self.code(self.t.wipe_record, tag, **{**GOOD, "verifier": "V-01"}), "LAP004")

    def test_missing_verifier(self):
        tag = self.laptop("WIPE_PENDING")
        self.assertEqual(self.code(self.t.wipe_record, tag, **{**GOOD, "verifier": None}), "LAP004")

    def test_storage_none_path(self):
        tag = self.laptop("TRIAGE", storage="none")
        self.t.move(tag, "WIPE_PENDING")
        self.assertEqual(self.code(self.t.move, tag, "WIPED"), "LAP005")  # note needed
        self.assertEqual(self.code(self.t.wipe_record, tag, **GOOD), "LAP005")  # no wipe row
        self.t.move(tag, "WIPED", note="drive removed")
        self.assertEqual(self.state(tag), "WIPED")

    def test_move_to_wiped_needs_wipe_row(self):
        tag = self.laptop("WIPE_PENDING")
        self.assertEqual(self.code(self.t.move, tag, "WIPED"), "LAP002")

    def test_report_file_stores_name_and_hash_only(self):
        tag = self.laptop("WIPE_PENDING")
        rf = self.dir / "toolreport.txt"
        rf.write_text("secret content")
        self.t.wipe_record(tag, **GOOD, report_file=str(rf))
        row = self.t.db.execute("SELECT * FROM wipe WHERE tag=?", (tag,)).fetchone()
        self.assertEqual(row["report_name"], "toolreport.txt")
        self.assertEqual(len(row["report_sha256"]), 64)
        self.assertNotIn("secret", json.dumps(dict(row)))


class TestLaterGates(Base):
    def test_image_without_wipe_refused(self):
        tag = self.laptop("WIPE_PENDING")
        self.assertEqual(self.code(self.t.image_record, tag, "Img", "1", "V-01"), "LAP006")
        w = self.laptop("WIPED")
        self.assertEqual(self.code(self.t.move, w, "IMAGED"), "LAP006")  # no image row

    def test_test_pass_needed(self):
        tag = self.laptop("IMAGED")
        self.assertEqual(self.code(self.t.move, tag, "TESTED"), "LAP007")
        self.t.test_record(tag, "fail", "V-01")
        self.assertEqual(self.code(self.t.move, tag, "TESTED"), "LAP007")

    def test_hold_blocks_ready(self):
        tag = self.laptop("TESTED")
        self.t.hold(tag, True)
        self.assertEqual(self.code(self.t.move, tag, "READY"), "LAP008")
        self.t.hold(tag, False)
        self.t.move(tag, "READY")

    def test_handout_needs_ready(self):
        tag = self.laptop("TESTED")
        self.assertEqual(self.code(self.t.handout, tag, "R-0001", "V-01"), "LAP009")

    def test_recipient_ref_required(self):
        tag = self.laptop("READY")
        self.assertEqual(self.code(self.t.handout, tag, "", "V-01"), "LAP009")
        self.t.hold(tag, True)
        self.assertEqual(self.code(self.t.handout, tag, "R-0001", "V-01"), "LAP009")


class TestCheck(Base):
    def codes(self):
        return sorted(f[1] for f in self.t.check())

    def put_wipe(self, tag, at, result="pass", name="r.txt"):
        self.t.db.execute("INSERT INTO wipe(tag,at,tool,version,method,result,operator,verifier,report_name)"
                          " VALUES(?,?,?,?,?,?,?,?,?)", (tag, at, "T", "1", "m", result, "V-01", "V-02", name))

    def test_lap010(self):
        tag = self.laptop("IMAGED")
        self.t.db.execute("UPDATE wipe SET at='2026-03-01' WHERE tag=?", (tag,))
        self.t.db.execute("UPDATE image SET at='2026-02-20' WHERE tag=?", (tag,))
        self.assertIn("LAP010", self.codes())

    def test_lap011(self):
        tag = self.laptop("IMAGED")
        self.t.db.execute("DELETE FROM wipe WHERE tag=?", (tag,))
        self.assertEqual(self.codes(), ["LAP011"])
        self.t.db.execute("UPDATE laptop SET storage='none' WHERE tag=?", (tag,))
        self.assertEqual(self.codes(), [])

    def test_lap012(self):
        tag = self.laptop("WIPE_PENDING")
        for _ in range(2):
            self.put_wipe(tag, TODAY, "fail", "")
        self.assertEqual(self.codes(), [])
        self.put_wipe(tag, TODAY, "fail", "")
        self.assertEqual(self.codes(), ["LAP012"])

    def test_lap013(self):
        tag = self.laptop("TRIAGE")
        self.t.db.execute("UPDATE laptop SET updated='2026-01-15' WHERE tag=?", (tag,))
        self.assertEqual(self.codes(), ["LAP013"])
        self.t.db.execute("UPDATE laptop SET updated='2026-01-30' WHERE tag=?", (tag,))  # 30 days
        self.assertEqual(self.codes(), [])

    def test_lap014(self):
        tag = self.laptop("WIPE_PENDING")
        self.t.db.execute("UPDATE laptop SET updated='2026-02-20' WHERE tag=?", (tag,))
        self.assertEqual(self.codes(), ["LAP014"])
        self.t.db.execute("UPDATE laptop SET updated='2026-02-22' WHERE tag=?", (tag,))  # 7 days
        self.assertEqual(self.codes(), [])

    def test_lap015(self):
        tag = self.laptop("WIPED")
        self.t.db.execute("UPDATE wipe SET report_name='' WHERE tag=?", (tag,))
        self.assertEqual(self.codes(), ["LAP015"])

    def test_planted_sample(self):
        db, _ = build_sample(self.dir / "sample")
        s = Tracker.open(db, TODAY)
        found = s.check()
        s.close()
        errs = sorted(f[1] for f in found if f[0] == "ERROR")
        warns = sorted(f[1] for f in found if f[0] == "WARN")
        self.assertEqual(errs, ["LAP010", "LAP011", "LAP011", "LAP012"])
        self.assertEqual(warns, ["LAP013", "LAP014"])

    def test_check_exit_code(self):
        build_sample(self.dir / "s2")
        with redirect_stdout(io.StringIO()):
            rc = cli.main(["--db", str(self.dir / "s2" / "refurb.db"), "--today", TODAY, "check"])
        self.assertEqual(rc, 1)


class TestIds(Base):
    def test_email_like_refused(self):
        tag = self.laptop("WIPE_PENDING")
        self.assertEqual(self.code(self.t.wipe_record, tag, **{**GOOD, "operator": "a@b.org"}), "LAP020")
        self.assertEqual(self.code(self.t.wipe_record, tag, **{**GOOD, "verifier": "x@y"}), "LAP020")
        self.assertEqual(self.code(self.t.intake, "S", "M", donor_ref="me@x.org"), "LAP020")

    def test_spaced_refused(self):
        tag = self.laptop("READY")
        self.assertEqual(self.code(self.t.handout, tag, "R 0001", "V-01"), "LAP020")
        self.assertEqual(self.code(self.t.handout, tag, "R-0001", "Jo Bloggs"), "LAP020")


class TestReport(Base):
    def test_counts_by_state(self):
        self.laptop("TRIAGE")
        self.laptop("TRIAGE")
        self.laptop("READY")
        r = self.t.report()
        self.assertEqual(r["by_state"]["TRIAGE"], 2)
        self.assertEqual(r["by_state"]["READY"], 1)
        self.assertEqual(sum(r["by_state"].values()), r["total"], 3)

    def test_days_in_process(self):
        a = self.laptop("TRIAGE")
        b = self.laptop("HANDED_OUT")
        self.t.db.execute("UPDATE laptop SET received='2026-02-20' WHERE tag=?", (a,))  # open: 9 days
        self.t.db.execute("UPDATE laptop SET received='2026-02-24' WHERE tag=?", (b,))
        self.t.db.execute("UPDATE handout SET at='2026-02-28' WHERE tag=?", (b,))  # finished: 4 days
        r = self.t.report()
        self.assertEqual(r["open"], {"count": 1, "avg_days": 9.0})
        self.assertEqual(r["finished"], {"count": 1, "avg_days": 4.0})

    def test_csv_row_count(self):
        self.laptop("READY")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--db", str(self.dir / "t.db"), "--today", TODAY,
                                       "report", "--format", "csv"]), 0)
        rows = list(csv.reader(io.StringIO(out.getvalue())))
        self.assertEqual(rows[0], ["section", "key", "value"])
        self.assertEqual(len(rows) - 1, 9 + 1 + 4 + 4)


class TestCli(Base):
    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(["--db", str(self.dir / "c.db"), "--today", TODAY, *args])
        return rc, out.getvalue(), err.getvalue()

    def test_init_refuses_existing(self):
        self.assertEqual(self.run_cli("init")[0], 0)
        self.assertEqual(self.run_cli("init")[0], 2)

    def test_error_format_and_exit_code(self):
        self.run_cli("init")
        rc, out, _ = self.run_cli("intake", "--serial", "S1", "--model", "M")
        self.assertEqual((rc, out.strip()), (0, "LT-0001"))
        rc, _, err = self.run_cli("move", "LT-0001", "WIPED")
        self.assertEqual(rc, 1)
        self.assertRegex(err, r"^LAP001 LT-0001: ")

    def test_missing_laptop_is_exit_2(self):
        self.run_cli("init")
        self.assertEqual(self.run_cli("show", "LT-9999")[0], 2)

    def test_demo_exit_code(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["demo"])
        self.assertEqual(rc, 1)
        self.assertEqual(out.getvalue().strip().splitlines()[-1], "exit code 1")


class TestSourceScan(unittest.TestCase):
    FILES = sorted((Path(__file__).resolve().parent.parent / "laptoptracker").glob("*.py"))
    BANNED = ["subprocess", "os.system", "os.popen", "ctypes", "PhysicalDrive", "/dev/", "shred"]

    def test_no_device_or_process_code(self):
        self.assertTrue(self.FILES)
        for f in self.FILES:
            text = f.read_text(encoding="utf-8")
            for word in self.BANNED:
                self.assertNotIn(word, text, f"{word} in {f.name}")
            self.assertIsNone(re.search(r"(?<![A-Za-z])dd ", text), f"'dd ' in {f.name}")
            self.assertIsNone(re.search(r"open\([^)]*[\"'][wa]b?\+?[\"']", text), f"write open in {f.name}")
            self.assertIsNone(re.search(r"os\.open|os\.remove|os\.unlink|shutil", text), f.name)

    def test_wipe_word_only_in_records(self):
        bad_def = re.compile(r"def\s+(?!wipe_record\b|passing_wipe\b)\w*(wipe|erase|overwrite|sanitize)\w*\(", re.I)
        for f in self.FILES:
            for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                self.assertIsNone(bad_def.search(line), f"{f.name}:{n}")
                if "erase" in line.lower() or "overwrite" in line.lower():
                    # allowed only inside quoted sample data (method names)
                    self.assertIn('"', line, f"{f.name}:{n}")


if __name__ == "__main__":
    unittest.main()
