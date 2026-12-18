"""Run the demo scenarios against the real app and (optionally) verify the traces in the three viewers.

    .venv/bin/python demo/run_scenarios.py                 # everything, with viewer verification (the demo command)
    .venv/bin/python demo/run_scenarios.py --only S01,S16 --no-verify-viewers --tree
    .venv/bin/python demo/run_scenarios.py --list

Needs: docker stack up (scripts/stack.sh up), Ollama reachable, .env with the app settings, demo/.env.local with the
Sentry API settings (only for viewer verification). Exit code 1 on any FAIL, a missing trace in a viewer, or an
INCONCLUSIVE scenario (unless --allow-inconclusive). Demo-only fault switches live in demo/faults.py and are set for
one scenario at a time.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")
HERE = Path(__file__).resolve().parent

from harness import Ctx, Verdict  # noqa: E402  (also sets sys.path and loads .env)
import logging  # noqa: E402

logging.disable(logging.CRITICAL)

import failure_coverage as coverage  # noqa: E402
from faults import reset_role_timeout  # noqa: E402
from scenarios import GAPS, SCENARIOS  # noqa: E402
from viewers import Viewers  # noqa: E402


def warm_up() -> None:
    """One unrecorded request to Ollama so model load time does not pollute the slow scenarios."""
    import os

    import httpx

    base = os.environ["OLLAMA_ENDPOINT"]
    httpx.post(f"{base}/chat/completions", json={"model": os.environ["OLLAMA_CHAT_MODEL"], "messages": [{"role": "user", "content": "hi"}], "max_tokens": 4}, timeout=300)
    httpx.post(f"{base}/embeddings", json={"model": os.environ["OLLAMA_EMBED_MODEL"], "input": "warm up"}, timeout=300)


def print_failure_coverage(ctx: Ctx, args) -> None:
    """FT-13: declared and observed inventory, the status of every requirement, then the maturity of the S01 run."""
    from collections import defaultdict

    from conformance_check import exporter_down_check
    from createx_observe.conformance import run_checks

    from scenarios import expect

    by_scenario: dict[str, list] = defaultdict(list)
    for run in ctx.all_runs:
        by_scenario[run.scenario].append(run)
    fc = coverage.build(by_scenario)
    if fc is None:
        print("\nFT-13 failure coverage: not run (needs S01 as the happy run)")
        return
    happy = by_scenario[coverage.HAPPY][-1]
    print("\nFT-13 FAILURE COVERAGE (happy run = S01 " + happy.trace_id + ")")
    for rid, sc in coverage.MAPPING.items():
        print(f"  {rid:42} <- {sc}")
    for problem in coverage.mapping_problems(happy.spans):
        print(f"  mapping problem: {problem}")
    print("\n".join("  " + line for line in fc.format().splitlines()))
    ft08 = None
    if not args.no_ft08:
        ft08 = exporter_down_check(happy.payload, baseline_seconds=happy.seconds)
    report = run_checks(happy.spans, expect(coverage.HAPPY), exporter_down=ft08, failure_coverage=fc)
    print("\nreport on the S01 run (plus FT-08 and FT-13):")
    print("\n".join("  " + line for line in report.format().splitlines()))
    print(f"MATURITY: {report.maturity}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="comma separated scenario ids, e.g. S01,S16")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--coverage", action="store_true", help="FT-13 only: run S01 and the scenario of every failure requirement, print the failure coverage and the maturity")
    ap.add_argument("--no-ft08", action="store_true", help="do not run FT-08 (one more real request) for the maturity line")
    ap.add_argument("--tree", action="store_true", help="print the span tree of every run")
    ap.add_argument("--no-export", action="store_true", help="do not send spans to the collector")
    ap.add_argument("--no-verify-viewers", action="store_true", help="skip the Phoenix/Langfuse/Sentry check")
    ap.add_argument("--allow-inconclusive", action="store_true", help="INCONCLUSIVE does not fail the run (live demos)")
    ap.add_argument("--viewer-timeout", type=int, default=240)
    ap.add_argument("--json", default=str(HERE / "last_run.json"), help="write results here (git-ignored)")
    args = ap.parse_args()

    if args.list:
        for s in SCENARIOS:
            print(f"{s.id}  {s.name:24} {s.kind:9} {'NOT COVERED: ' + s.not_covered if s.not_covered else ''}")
        return 0

    only = {x.strip() for x in args.only.split(",")} if args.only else None
    if args.coverage:
        only = set(coverage.COVERAGE_SCENARIOS) | (only or set())
    tag = uuid.uuid4().hex[:6]
    ctx = Ctx(tag, export=not args.no_export, tree=args.tree)
    verify = not args.no_verify_viewers and not args.no_export
    print(f"run tag {tag}; export to collector: {ctx.endpoint if ctx.export else 'off'}; viewer verification: {'on' if verify else 'off'}")

    reset_role_timeout()  # an aborted earlier run must not leave a statement_timeout on the role
    print("warm-up ...", flush=True)
    warm_up()

    verdicts: list[tuple[object, Verdict]] = []
    notcov = []
    for sc in SCENARIOS:
        if only and sc.id not in only:
            continue
        if sc.run is None:
            notcov.append(sc)
            print(f"NOT-COVERED   {sc.id} {sc.name} ({sc.not_covered})")
            continue
        ctx.current = sc.id
        v = Verdict(sc.id, gaps_allowed=GAPS.get(sc.id, ()))
        start = time.perf_counter()
        try:
            sc.run(ctx, v)
        except Exception as e:  # noqa: BLE001
            v.fail(f"runner error: {type(e).__name__}: {e}")
        v.seconds = time.perf_counter() - start
        verdicts.append((sc, v))
        extra = ""
        if v.gaps_seen:
            extra += "  [" + "; ".join(v.gaps_seen) + "]"
        if v.status == "FAIL":
            extra += "  reasons: " + " | ".join(v.reasons)
        if v.inconclusive:
            extra += f"  ({v.inconclusive})"
        trace = v.primary or "-"
        status = v.status
        if status == "PASS" and v.gaps_seen:
            status = "PASS (known-gap)"
        print(f"{status:<13} {sc.id} {sc.name:24} trace={trace}  {v.seconds:.1f}s{extra}", flush=True)
        for n in v.notes:
            print(f"                note: {n}")

    print_failure_coverage(ctx, args)

    viewer_rows: dict[str, dict] = {}
    viewer_fail = False
    if verify:
        wanted: dict[str, int] = {}
        for run in ctx.all_runs:
            wanted[run.trace_id] = len(run.spans)
        print(f"\nverifying {len(wanted)} traces in Phoenix, Langfuse and Sentry (spans found / spans exported) ...", flush=True)
        snap = Viewers().wait_for(wanted, timeout=args.viewer_timeout)
        viewer_rows = snap
        for sc, v in verdicts:
            for label, tid, n in v.traces:
                row = snap.get(tid, {})
                parts, ok = [], True
                for name in ("phoenix", "langfuse", "sentry"):
                    got = row.get(name)
                    good = got is not None and got >= n
                    ok &= good
                    parts.append(f"{name}={'ok' if good else 'MISSING'}({got}/{n})")
                if not ok:
                    viewer_fail = True
                print(f"{'viewers-ok' if ok else 'VIEWERS-FAIL':<13} {sc.id} {label:10} {tid}  {'  '.join(parts)}")

    fails = [v for _, v in verdicts if v.status == "FAIL"]
    inconc = [v for _, v in verdicts if v.status == "INCONCLUSIVE"]
    passed = [v for _, v in verdicts if v.status == "PASS"]
    print("\nSUMMARY")
    print(f"  PASS {len(passed)}  FAIL {len(fails)}  INCONCLUSIVE {len(inconc)}  NOT-COVERED {len(notcov)}  viewers {'FAIL' if viewer_fail else 'ok' if verify else 'not checked'}")
    gaps = sorted({g for _, v in verdicts for g in v.gaps_seen})
    for g in gaps:
        print(f"  {g}")
    for sc, v in verdicts:
        for g in v.gaps_allowed:
            if v.status == "PASS" and not any(g.finding in s for s in v.gaps_seen):
                print(f"  note: allowed gap {g.finding} ({g.check}) of {sc.id} did not occur this run")
    out = {
        "tag": tag,
        "scenarios": [
            {"id": sc.id, "name": sc.name, "status": v.status, "primary": v.primary, "traces": v.traces, "gaps": v.gaps_seen, "reasons": v.reasons, "notes": v.notes, "seconds": round(v.seconds, 1)}
            for sc, v in verdicts
        ],
        "viewers": viewer_rows,
    }
    Path(args.json).write_text(json.dumps(out, indent=1))
    if fails or viewer_fail:
        return 1
    if inconc and not args.allow_inconclusive:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
