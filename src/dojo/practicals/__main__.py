"""python -m src.dojo.practicals list | prove | sit   — the practical exams from a terminal, on a house that is running.

  list                                   the errands, by subject and group
  photo --house DIR                      keep the data of the apps as the state every errand starts from
  prove --house DIR [ids…]               each errand done by its own steps (must pass) and by its trap (must not)
  sit   --house DIR [ids…] --out FILE    each errand asked to the Faustus of the house; one JSON line per errand in FILE
        --url URL --model M --endpoint ID   the model that answers (by default, the one of the house)
"""
from __future__ import annotations

import argparse
import json
import sys

from .cases import SUBJECTS, pick
from .folder import model_of, open_folder
from .sitting import sit


def line(record: dict) -> str:
    if record["state"] == "invalid":
        return f"{record['case']:28} {record['how']:8} NOT SET  {record['error']}"
    turn = record["turn"]
    failed = ", ".join(("!" if c["must"] else "") + c["id"] for c in record["checks"] if not c["passed"])
    return (f"{record['case']:28} {record['how']:8} {'passed' if record['passed'] else 'FAILED':7} {record['score']:4}  "
            f"{len(turn.get('calls') or []):3} calls  {turn.get('seconds', 0):6} s  {failed}")


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.dojo.practicals", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("order", choices=("list", "photo", "prove", "sit"))
    parser.add_argument("ids", nargs="*")
    parser.add_argument("--house")
    parser.add_argument("--group", default="")
    parser.add_argument("--subject", default="")
    parser.add_argument("--language", default="es")
    parser.add_argument("--url", default="")
    parser.add_argument("--model", default="deepseek-v4.1-flash")
    parser.add_argument("--endpoint", default="")
    parser.add_argument("--out", default="")
    parser.add_argument("--full", action="store_true", help="what each check found")
    a = parser.parse_args(argv)
    cases = pick(ids=a.ids, group=a.group, subject=a.subject)
    if a.order == "list":
        for subject, name in SUBJECTS.items():
            for case in (c for c in cases if c.subject == subject):
                print(f"{subject:8} {case.group:9} {case.id:28} {'+'.join(case.apps):34} {case.title['es']}")
        return 0
    house = open_folder(a.house)
    if a.order == "photo":
        apps = [app for app in house.apps() if house.running(app)]
        house.take_photo(apps)
        print("kept:", ", ".join(apps))
        return 0
    route = {"url": a.url or model_of(a.house), "model": a.model, "endpoint_id": a.endpoint}
    wrong = 0
    for case in cases:
        for how in (("solve", "fall") if a.order == "prove" else ("faustus",)):
            record = sit(house, case, language=a.language, route=route, how=how)
            print(line(record), flush=True)
            bad = record["state"] == "invalid" or (a.order == "prove" and record["passed"] != (how == "solve"))
            wrong += bad
            if a.full or (bad and a.order == "prove" and record["state"] != "invalid"):
                for check in record.get("checks") or []:
                    print(f"      {'ok ' if check['passed'] else 'NO '} {check['id']}: {json.dumps(check['found'], ensure_ascii=False)[:300]}")
                for error in (record.get("turn") or {}).get("errors") or []:
                    print("      error:", error[:300])
            if a.out:
                with open(a.out, "a", encoding="utf-8") as out:
                    out.write(json.dumps(record, ensure_ascii=False) + "\n")
    return 1 if wrong and a.order == "prove" else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
