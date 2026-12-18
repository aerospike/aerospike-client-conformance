#!/usr/bin/env python3
"""Run the metrics conformance rows against a client's driver (metrics/DRIVER.md).

Draft. Runs every row of kind metrics-collection under metrics/, or those named with --row, one
driver process per row, and prints one result per row: pass, fail (with the failing checks), or
error (the environment or driver went wrong, so the row says nothing about the client).

    python metrics/rows.py --driver "path/to/driver --services-alternate" \\
        --seed 127.0.0.1:3000 --namespace test [--user admin] [--row CASE ...] [--json] \\
        [--declarations CLIENT_DECLARATIONS.yaml]

A client's declarations (metrics/README.md, "Missing keys") mark rows it does not support, by file and
case, with a reason. A declared row that fails reports unsupported and does not fail the run; a
declared row that passes reports fail, since the declaration no longer matches the client.
"""
import argparse
import copy
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import yaml

ROOT = pathlib.Path(__file__).resolve().parent
SEGMENT = re.compile(r"([a-z_][a-z0-9_]*)(?:\[([^\]]+)\])?$")


class RowError(Exception):
    """The row could not run: a driver error, a failed call, or a dead driver."""


class Driver:
    def __init__(self, command, args, stderr_path):
        self.stderr = open(stderr_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            f"{command} {args}",
            shell=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.stderr,
            text=True,
            encoding="utf-8",
        )
        self.logs = []

    def reply(self, timeout=120):
        """The next non-log line, keeping log lines aside."""
        result = {}

        def read():
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    result["eof"] = True
                    return
                msg = json.loads(line)
                if msg.get("type") == "log":
                    self.logs.append(msg)
                    continue
                result["msg"] = msg
                return

        t = threading.Thread(target=read, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            raise RowError(f"driver sent nothing for {timeout}s")
        if "eof" in result:
            raise RowError(f"driver exited (status {self.proc.wait()})")
        msg = result["msg"]
        if msg.get("type") == "error":
            raise RowError(f"driver error {msg.get('kind')}: {msg.get('message')}")
        return msg

    def send(self, line):
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        return self.reply()

    def close(self):
        try:
            self.proc.stdin.write("quit\n")
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.stderr.close()


def deep_merge(base, over):
    out = copy.deepcopy(base)
    for k, v in over.items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def resolve(obj, field, namespace):
    """Value at a field path (metrics/README.md), or None when the path reaches nothing."""
    values, multi = [obj], False
    for part in field.split("."):
        m = SEGMENT.match(part)
        if not m:
            raise ValueError(f"bad path segment {part!r}")
        name, sel = m.groups()
        nxt = []
        for v in values:
            if isinstance(v, dict) and name in v:
                nxt.append(v[name])
        if sel is not None:
            sel = sel.replace("{namespace}", namespace)
            picked = []
            for v in nxt:
                if not isinstance(v, list):
                    continue
                if sel == "*":
                    multi = True
                    picked.extend(v)
                else:
                    picked.extend(e for e in v if isinstance(e, dict) and e.get("name") == sel)
            nxt = picked
        values = nxt
    if not values:
        return None
    if multi:
        return sum(v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool))
    return values[0]


def evaluate(check, obs, namespace):
    if "at" in check:
        value = resolve(obs[check["at"]], check["field"], namespace)
        where = f"{check['at']}.{check['field']}"
    else:
        a, b = check["delta"]
        va = resolve(obs[a], check["field"], namespace)
        vb = resolve(obs[b], check["field"], namespace)
        value = None if va is None or vb is None else vb - va
        where = f"delta({a},{b}).{check['field']}"

    if check.get("absent"):
        return value is None, where, value, "absent"
    if value is None:
        return bool(check.get("orAbsent")), where, value, "present"
    if "equals" in check:
        return value == check["equals"], where, value, f"== {check['equals']}"
    if "atLeast" in check:
        return value >= check["atLeast"], where, value, f">= {check['atLeast']}"
    if "atMost" in check:
        return value <= check["atMost"], where, value, f"<= {check['atMost']}"
    lo, hi = check["between"]
    return lo <= value <= hi, where, value, f"in [{lo}, {hi}]"


def run_row(row, args, workdir):
    set_name = "m" + uuid.uuid4().hex[:12]
    report_dir = workdir / set_name
    flags = f"--seed {args.seed} --namespace {args.namespace} --set {set_name} --timeout {args.timeout}"
    if args.user:
        flags += f" --user {args.user}"
    drv = Driver(args.driver, flags, workdir / f"{row['case']}.stderr.log")
    obs, interval_ms, transcript = {}, None, []
    try:
        ready = drv.reply()
        if ready.get("type") != "ready":
            raise RowError(f"expected ready, got {ready}")
        transcript.append(ready)
        for step in row["input"]["steps"]:
            (verb, arg), = step.items()
            if verb == "enable":
                cfg = deep_merge(row["config"]["metrics"], arg or {})
                if report_dir.exists():
                    shutil.rmtree(report_dir)
                report_dir.mkdir(parents=True)
                text = json.dumps(cfg).replace("{report_dir}", report_dir.as_posix())
                r = drv.send("enable " + text)
                interval_ms = r["exportIntervalMs"]
            elif verb == "disable":
                r = drv.send("disable")
            elif verb == "run":
                r = drv.send(f"run {arg['op']} {arg['count']} {arg['prefix']}")
                if r["failed"]:
                    raise RowError(f"run {arg['op']} {arg['prefix']}: {r['failed']} failed, first {r['firstFailure']}")
            elif verb == "wait":
                if interval_ms is None:
                    raise RowError("wait before any enable")
                time.sleep((arg["exports"] + 1) * interval_ms / 1000)
                continue
            elif verb in ("snapshot", "files"):
                r = drv.send(f"{verb} {arg}")
                obs[arg] = r.get("snapshot", r)
            transcript.append(r)
    except RowError as e:
        return {"case": row["case"], "result": "error", "message": str(e), "logs": drv.logs}
    finally:
        drv.close()

    failures = []
    for check in row["expect"]["checks"]:
        ok, where, value, want = evaluate(check, obs, args.namespace)
        if not ok:
            failures.append({"field": where, "got": "absent" if value is None else value, "want": want})
    result = {"case": row["case"], "result": "fail" if failures else "pass", "failures": failures, "logs": drv.logs}
    if args.keep:
        (workdir / f"{row['case']}.transcript.json").write_text(json.dumps(transcript, indent=1))
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--driver", required=True, help="driver command; the harness appends the contract flags")
    p.add_argument("--seed", required=True)
    p.add_argument("--namespace", default="test")
    p.add_argument("--user")
    p.add_argument("--timeout", type=int, default=1000)
    p.add_argument("--row", action="append", help="run only this case (repeatable)")
    p.add_argument("--json", action="store_true", help="print one JSON object per row")
    p.add_argument("--keep", action="store_true", help="keep transcripts and stderr in the work directory")
    p.add_argument("--declarations", help="the client's declarations YAML: {file: {case: {result, reason}}}")
    args = p.parse_args()

    rows = []
    for path in sorted(ROOT.rglob("*.yaml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        if doc.get("kind") != "metrics-collection":
            continue
        for row in doc["rows"]:
            if args.row and row["case"] not in args.row:
                continue
            rows.append((path.relative_to(ROOT).as_posix(), row))

    declared = {}
    if args.declarations:
        for file, cases in (yaml.safe_load(pathlib.Path(args.declarations).read_text(encoding="utf-8")) or {}).items():
            for case, decl in cases.items():
                declared[(file.removeprefix("metrics/"), case)] = decl

    workdir = pathlib.Path(tempfile.mkdtemp(prefix="metrics-rows-"))
    counts = {"pass": 0, "fail": 0, "error": 0, "blocked": 0, "unsupported": 0}
    for file, row in rows:
        if row.get("state") == "blocked":
            res = {"case": row["case"], "result": "blocked", "message": row.get("blockedBy", "")}
        else:
            res = run_row(row, args, workdir)
            decl = declared.get((file, row["case"]))
            if decl and decl.get("result") == "unsupported":
                if res["result"] == "fail":
                    res = {"case": row["case"], "result": "unsupported", "message": decl.get("reason", ""),
                           "failures": res["failures"]}
                elif res["result"] == "pass":
                    res["result"] = "fail"
                    res["message"] = "declared unsupported, but passed: update the declaration"
        res["file"] = file
        counts[res["result"]] += 1
        if args.json:
            print(json.dumps(res))
            continue
        print(f"{res['result'].upper():7} {file}: {row['case']}")
        for f in res.get("failures", []) if res["result"] == "fail" else []:
            print(f"          {f['field']}: got {f['got']}, want {f['want']}")
        if res.get("message"):
            print(f"          {res['message']}")
        for log in res.get("logs", [])[:3]:
            print(f"          log {log['level']}: {log['message'][:160]}")
    print(", ".join(f"{v} {k}" for k, v in counts.items() if v), file=sys.stderr)
    if args.keep:
        print(f"work directory: {workdir}", file=sys.stderr)
    else:
        shutil.rmtree(workdir, ignore_errors=True)
    sys.exit(1 if counts["fail"] or counts["error"] else 0)


if __name__ == "__main__":
    main()
