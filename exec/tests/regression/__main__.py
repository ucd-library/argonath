"""
Manage regression cases.

    uv run python -m tests.regression list
    uv run python -m tests.regression run [name ...]
    uv run python -m tests.regression update <name> [name ...]
    uv run python -m tests.regression record <name> --source searchable.pdf \\
        --replies <export>/accessibility/<file>/ [--original received.pdf] [--title "..."]

record and update write to DIGTK_REGRESSION_CORPUS when it is set, else to
tests/regression/cases.
"""
import argparse
import json
import os
import sys

from tests.regression import harness


def _find(names):
    """Case folders for the given names; every case when none are given."""
    dirs = harness.case_dirs()
    if not names:
        return dirs
    by_name = {os.path.basename(d): d for d in dirs}
    missing = [n for n in names if n not in by_name]
    if missing:
        raise SystemExit(f"no such case: {', '.join(missing)} (have: {', '.join(sorted(by_name)) or 'none'})")
    return [by_name[n] for n in names]


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m tests.regression", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list the cases")
    run = sub.add_parser("run", help="replay cases and report what changed")
    run.add_argument("names", nargs="*")
    update = sub.add_parser("update", help="store a case's current numbers as expected")
    update.add_argument("names", nargs="+")
    record = sub.add_parser("record", help="make a case from a finished run")
    record.add_argument("name")
    record.add_argument("--source", required=True, help="the run's searchable.pdf")
    record.add_argument("--replies", required=True, help="the run's accessibility/<file>/ folder")
    record.add_argument("--original", help="the PDF as received, for the existing-tags check")
    record.add_argument("--title")
    args = parser.parse_args(argv)

    if args.command == "list":
        for case_dir in harness.case_dirs():
            case = harness.load(case_dir)
            print(f"{case['name']}: {case.get('expected', {}).get('pages', '?')} page(s)  {case_dir}")
        return 0
    if args.command == "record":
        case_dir = harness.record(args.name, args.source, args.replies,
                                  {"original": args.original, "title": args.title})
        print(f"recorded {case_dir}")
        print(json.dumps(harness.load(case_dir).get("expected"), indent=2))
        return 0
    if args.command == "update":
        for case_dir in _find(args.names):
            harness.update(case_dir)
            print(f"updated {case_dir}")
        return 0
    failed = 0
    for case_dir in _find(args.names):
        result = harness.run(harness.load(case_dir))
        print(f"{'FAIL' if result['problems'] else 'ok  '} {os.path.basename(case_dir)}")
        for problem in result["problems"]:
            print(f"       {problem}")
        failed += bool(result["problems"])
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
