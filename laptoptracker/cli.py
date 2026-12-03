"""Command line for the laptop tracker."""
import argparse
import csv
import io
import json
import sqlite3
import sys
import tempfile
from datetime import date
from pathlib import Path

from .core import DataError, RuleError, Tracker
from .sample import SAMPLE_TODAY, build_sample


def build_parser():
    p = argparse.ArgumentParser(prog="laptoptracker", description="Laptop refurbish tracker. It only records.")
    p.add_argument("--db", default="./refurb.db")
    p.add_argument("--today", default=None, help="YYYY-MM-DD (default: system date)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    a = sub.add_parser("intake")
    a.add_argument("--serial", required=True)
    a.add_argument("--model", required=True)
    a.add_argument("--donor-ref")
    a.add_argument("--storage", choices=["ssd", "hdd", "emmc", "none"], default="ssd")
    a.add_argument("--note")
    a = sub.add_parser("move")
    a.add_argument("tag")
    a.add_argument("state")
    a.add_argument("--note")
    a = sub.add_parser("hold")
    a.add_argument("tag")
    a.add_argument("flag", choices=["on", "off"])
    a = sub.add_parser("wipe-record")
    a.add_argument("tag")
    a.add_argument("--tool", required=True)
    a.add_argument("--version", required=True)
    a.add_argument("--method", required=True)
    a.add_argument("--result", required=True, choices=["pass", "fail"])
    a.add_argument("--operator", required=True)
    a.add_argument("--verifier")
    a.add_argument("--report-file")
    a.add_argument("--tool-note")
    a = sub.add_parser("image-record")
    a.add_argument("tag")
    a.add_argument("--image", required=True)
    a.add_argument("--version", required=True)
    a.add_argument("--operator", required=True)
    a = sub.add_parser("test-record")
    a.add_argument("tag")
    a.add_argument("--result", required=True, choices=["pass", "fail"])
    a.add_argument("--operator", required=True)
    a.add_argument("--item", action="append", default=[])
    a = sub.add_parser("handout")
    a.add_argument("tag")
    a.add_argument("--recipient-ref", required=True)
    a.add_argument("--operator", required=True)
    sub.add_parser("show").add_argument("tag")
    sub.add_parser("list").add_argument("--state")
    sub.add_parser("report").add_argument("--format", choices=["text", "csv", "json"], default="text")
    sub.add_parser("check")
    sub.add_parser("config-tools").add_argument("file")
    sub.add_parser("sample").add_argument("--out", required=True)
    sub.add_parser("demo")
    return p


def report_text(r):
    lines = [f"Report for {r['today']}: {r['total']} laptops", "Counts by state:"]
    lines += [f"  {s:<13}{n}" for s, n in r["by_state"].items()]
    lines.append(f"No storage (drive removed): {r['no_storage']}")
    lines.append(f"Open: {r['open']['count']}, average days in process: {r['open']['avg_days']}")
    lines.append(f"Finished: {r['finished']['count']}, average days in process: {r['finished']['avg_days']}")
    lines.append(f"Wipe records: {r['wipe']['pass']} pass, {r['wipe']['fail']} fail")
    lines.append(f"Test records: {r['test']['pass']} pass, {r['test']['fail']} fail")
    return "\n".join(lines)


def report_csv(r):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["section", "key", "value"])
    for s, n in r["by_state"].items():
        w.writerow(["state", s, n])
    w.writerow(["storage", "no_storage", r["no_storage"]])
    for grp in ("open", "finished"):
        w.writerow([grp, "count", r[grp]["count"]])
        w.writerow([grp, "avg_days", "" if r[grp]["avg_days"] is None else r[grp]["avg_days"]])
    for grp in ("wipe", "test"):
        w.writerow([grp, "pass", r[grp]["pass"]])
        w.writerow([grp, "fail", r[grp]["fail"]])
    return buf.getvalue().rstrip("\n")


def format_check(found):
    return [f"{lvl:<5} {code} {tag}: {text}" for lvl, code, tag, text in found]


def format_show(d):
    lt = d["laptop"]
    lines = [f"{lt['tag']}  {lt['model']}  serial {lt['serial']}  storage {lt['storage']}",
             f"  state {lt['state']}  hold {'yes' if lt['hold'] else 'no'}  received {lt['received']}  updated {lt['updated']}"]
    for w in d["wipe"]:
        lines.append(f"  wipe record {w['at']}: {w['tool']} {w['version']} {w['method']} -> {w['result']}; "
                     f"operator {w['operator']}, verifier {w['verifier'] or '-'}, report {w['report_name'] or '-'}")
    for i in d["image"]:
        lines.append(f"  image record {i['at']}: {i['image']} {i['version']} by {i['operator']}")
    for x in d["test"]:
        lines.append(f"  test record {x['at']}: {x['result']} {x['items_json']} by {x['operator']}")
    for h in d["handout"]:
        lines.append(f"  hand-out {h['at']}: {h['recipient_ref']} by {h['operator']}")
    lines.append("  events:")
    for e in d["event"]:
        lines.append(f"    {e['at']} {e['action']} {e['from_state'] or '-'} -> {e['to_state']} {e['note'] or ''}".rstrip())
    return "\n".join(lines)


def run_demo():
    with tempfile.TemporaryDirectory() as tmp:
        db, tools = build_sample(tmp)
        t = Tracker.open(db, SAMPLE_TODAY)
        t.config_tools(tools)
        print(f"Demo on a synthetic sample (today {SAMPLE_TODAY}).\n")
        print(report_text(t.report()))
        target = next(r["tag"] for r in t.list("WIPE_PENDING") if r["tag"] == "LT-0028")
        print("\nRefused actions:")
        print(f"$ wipe-record {target} --tool OtherTool --version 1.0 --method overwrite --result pass --operator V-01 --verifier V-02")
        try:
            t.wipe_record(target, "OtherTool", "1.0", "overwrite", "pass", "V-01", "V-02")
        except RuleError as e:
            print(e)
        print(f"$ wipe-record {target} --tool ExampleWipeTool --version 1.2 --method overwrite --result pass --operator V-01 --verifier V-01")
        try:
            t.wipe_record(target, "ExampleWipeTool", "1.2", "overwrite", "pass", "V-01", "V-01")
        except RuleError as e:
            print(e)
        found = t.check()
        print("\nCheck list:")
        print("\n".join(format_check(found)))
        n_err = sum(1 for f in found if f[0] == "ERROR")
        print(f"{n_err} ERROR, {len(found) - n_err} WARN")
        print("\nShow LT-0001:")
        print(format_show(t.show("LT-0001")))
        t.close()
    code = 1 if n_err else 0
    print(f"exit code {code}")
    return code


def run(args):
    if args.cmd == "init":
        Tracker.create(args.db, today(args)).close()
        print(f"created {args.db}")
        return 0
    if args.cmd == "sample":
        db, tools = build_sample(args.out)
        print(f"wrote {db} and {tools}")
        return 0
    if args.cmd == "demo":
        return run_demo()
    t = Tracker.open(args.db, today(args))
    try:
        c = args.cmd
        if c == "intake":
            print(t.intake(args.serial, args.model, args.donor_ref, args.storage, args.note))
        elif c == "move":
            print(f"{args.tag} {' -> '.join(t.move(args.tag, args.state, args.note))}")
        elif c == "hold":
            t.hold(args.tag, args.flag == "on")
            print(f"{args.tag} hold {args.flag}")
        elif c == "wipe-record":
            res = t.wipe_record(args.tag, args.tool, args.version, args.method, args.result, args.operator,
                                args.verifier, args.report_file, args.tool_note)
            print(f"{args.tag} wipe recorded: {res}")
        elif c == "image-record":
            t.image_record(args.tag, args.image, args.version, args.operator)
            print(f"{args.tag} image recorded")
        elif c == "test-record":
            t.test_record(args.tag, args.result, args.operator, args.item)
            print(f"{args.tag} test recorded: {args.result}")
        elif c == "handout":
            t.handout(args.tag, args.recipient_ref, args.operator)
            print(f"{args.tag} handed out to {args.recipient_ref}")
        elif c == "show":
            print(format_show(t.show(args.tag)))
        elif c == "list":
            for r in t.list(args.state):
                print(f"{r['tag']}  {r['state']:<13}{r['model']}  {r['serial']}")
        elif c == "report":
            r = t.report()
            print({"text": report_text, "csv": report_csv, "json": lambda x: json.dumps(x, indent=2)}[args.format](r))
        elif c == "check":
            found = t.check()
            print("\n".join(format_check(found)) or "no findings")
            return 1 if any(f[0] == "ERROR" for f in found) else 0
        elif c == "config-tools":
            print(f"loaded {t.config_tools(args.file)} approved tool(s)")
        return 0
    finally:
        t.close()


def today(args):
    return args.today or date.today().isoformat()


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except RuleError as e:
        print(e, file=sys.stderr)
        return 1
    except (DataError, ValueError, OSError, sqlite3.Error) as e:
        print(f"ERR: {e}", file=sys.stderr)
        return 2
