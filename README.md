> **This tool only records. It never erases a disk. Use an established, maintained wipe tool, follow the drive maker's method for the drive type, and keep the tool's own report.**

# laptop-refurbish-tracker

[![ci](https://github.com/andrew-myers-collab/laptop-refurbish-tracker/actions/workflows/ci.yml/badge.svg)](https://github.com/andrew-myers-collab/laptop-refurbish-tracker/actions/workflows/ci.yml)

Charities that refurbish donated laptops need to show, for each machine, that the old data was removed before it went to a new user. Too often the proof is a note on a sticky label. This tool tracks each laptop from intake to hand-out in a local SQLite database. It blocks the next step until the wipe, which an external tool performed, is recorded with who did it and who checked it. Python 3.12+, standard library only.

## Quick start

```
python -m laptoptracker demo
```

The demo builds a synthetic sample in a temp folder, prints the report, two refused actions, the exception list, and one laptop. It ends with `exit code 1` because the sample holds planted errors. That is expected.

Own database:

```
python -m laptoptracker --db refurb.db init
python -m laptoptracker --db refurb.db config-tools tools.json
python -m laptoptracker --db refurb.db intake --serial SN-1 --model "ModelA 14" --donor-ref D-0001
python -m laptoptracker --db refurb.db move LT-0001 TRIAGE
python -m laptoptracker --db refurb.db move LT-0001 WIPE_PENDING
python -m laptoptracker --db refurb.db wipe-record LT-0001 --tool ExampleWipeTool --version 1.2 --method overwrite --result pass --operator V-01 --verifier V-02
```

Commands: `init`, `intake`, `move`, `wipe-record`, `image-record`, `test-record`, `handout`, `show`, `list`, `report` (`--format text|csv|json`), `check`, `config-tools`, `sample --out DIR`, `demo`, and `hold TAG on|off` (sets the hold flag that rules LAP008 and LAP009 read). Global options: `--db FILE` (default `./refurb.db`), `--today YYYY-MM-DD`.
Exit codes: 0 ok; 1 a rule refused the action or `check` found an ERROR; 2 usage, file, or data error. Errors print `LAPnnn <TAG>: <text>` to stderr.

`tools.json` ships as a placeholder. Replace it with the tool your program chose and the versions and methods you approve. An empty list refuses every wipe record. The tracker never picks a tool for you.

## Sample output

```
Report for 2026-03-01: 40 laptops
Counts by state:
  INTAKE       2
  TRIAGE       4
  WIPE_PENDING 6
  WIPED        4
  IMAGED       5
  TESTED       4
  READY        6
  HANDED_OUT   8
  RECYCLE      1

Refused actions:
$ wipe-record LT-0028 --tool OtherTool --version 1.0 --method overwrite --result pass --operator V-01 --verifier V-02
LAP003 LT-0028: tool 'OtherTool' is not on the approved list
$ wipe-record LT-0028 --tool ExampleWipeTool --version 1.2 --method overwrite --result pass --operator V-01 --verifier V-01
LAP004 LT-0028: verifier must differ from operator

Check list:
ERROR LAP011 LT-0021: state IMAGED with no passing wipe record
ERROR LAP011 LT-0022: state IMAGED with no passing wipe record
ERROR LAP010 LT-0023: wipe record is dated after the image record
WARN  LAP014 LT-0032: in WIPE_PENDING for 9 days
WARN  LAP013 LT-0036: in state TRIAGE for 45 days
ERROR LAP012 LT-0040: 3 failed wipe records
4 ERROR, 2 WARN
...
exit code 1
```

## Workflow

```mermaid
stateDiagram-v2
    [*] --> INTAKE
    INTAKE --> TRIAGE
    TRIAGE --> WIPE_PENDING
    WIPE_PENDING --> WIPED: wipe record, pass
    WIPED --> IMAGED: image record
    IMAGED --> TESTED: test record, pass
    TESTED --> IMAGED: re-image
    TESTED --> READY: no hold
    READY --> HANDED_OUT: recipient ref
    INTAKE --> RECYCLE
    TRIAGE --> RECYCLE
    WIPE_PENDING --> RECYCLE
    WIPED --> RECYCLE
    IMAGED --> RECYCLE
    TESTED --> RECYCLE
    READY --> RECYCLE
    HANDED_OUT --> [*]
    RECYCLE --> [*]
```

`hold` is a flag, not a state.

## Rules

| Code | Rule |
|---|---|
| LAP001 | Transition not allowed. Nothing changes. |
| LAP002 | Entry to WIPED needs a passing wipe record. |
| LAP003 | Tool not on the approved list, version below the minimum, or method not listed. An empty list refuses all. |
| LAP004 | Two-person check: the verifier is required and differs from the operator. |
| LAP005 | `storage none` (drive removed): no wipe record; `move TAG WIPED --note` instead. |
| LAP006 | Entry to IMAGED needs state WIPED and an image record. |
| LAP007 | Entry to TESTED needs a passing test record. |
| LAP008 | Entry to READY needs no hold. |
| LAP009 | Hand-out needs state READY, a recipient ref, and no hold. |
| LAP010 | `check` ERROR: a wipe record is dated after an image record of the same laptop. |
| LAP011 | `check` ERROR: IMAGED, TESTED, READY, or HANDED_OUT with no passing wipe record and storage not none. |
| LAP012 | `check` ERROR: three failed wipe records while still WIPE_PENDING. |
| LAP013 | `check` WARN: same state for over 30 days. |
| LAP014 | `check` WARN: WIPE_PENDING for over 7 days. |
| LAP015 | `check` WARN: passing wipe record with an empty report name. |
| LAP016-LAP019 | Not used. |
| LAP020 | An ID with `@` or a space is rejected everywhere. |

## What a wipe record holds

`tag`, date, `tool`, `version`, `method`, `result` (`pass` or `fail`, as the external tool reported), `operator`, `verifier`, `report_name`, `report_sha256`, `tool_note`. With `--report-file` the tracker stores only the file name and its SHA-256, never the content. Keep the tool's own report where your program keeps records.

## Two-person check

When the tool list sets `"two_person": true` (the default), every wipe record needs a verifier, and the verifier must differ from the operator. IDs are short codes such as `V-07`. No names or email addresses are stored.

## Design notes

- SQLite through the standard library. One file holds laptops, events, and records.
- The `event` table is append-only. A SQLite trigger aborts any UPDATE or DELETE on it, and the code never issues one. A test checks the trigger.
- Dates are ISO strings from `--today`, so reports are repeatable.
- A source-scan test fails the build if the code contains process, device, or raw-write calls.
- Reference: NIST SP 800-88 Rev. 2, Guidelines for Media Sanitization (September 2025, supersedes Rev. 1). The tool takes one idea from it: sanitization is a documented, verified step. It records method, tool, operator, verifier, and result. It does not implement or check any method. ISO/IEC 27040:2024 is related guidance on storage security (confirm the edition before you cite it). No compliance claim.

## Limits

- The tracker cannot know whether a wipe really happened. It records what people report.
- It issues no certificate and makes no claim of compliance with any standard.
- It stores no donor or recipient personal data, only short reference codes.
- The version check compares numeric dot parts only.
- Single user, local file. No locking beyond SQLite's own.

## Tests

```
python -m unittest discover -s tests -t .
```

All data is synthetic.

## License

MIT. See `LICENSE`.
