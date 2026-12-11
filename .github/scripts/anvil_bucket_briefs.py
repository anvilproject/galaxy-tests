"""Write results briefs for runs in the reports bucket, during the rebuild.

A brief reads the whole run history (analysis.json, matrix.json), so it is
written after the rebuild has built a generation that includes its run,
and stored as runs/<run_id>/brief.json; the rebuild then builds the
generation again so the brief goes live with it.

anvil_generate_brief_summary.py reads the repo layout the nightly used to
write. layout() recreates the parts it needs from the generation and the
run records, plus the raw results.json of the recent runs it takes job
evidence from. Each run's signals.json stands in for its logs. The layout
uses the generator's reports/anvil/ paths whatever the instance.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import anvil_generate_brief_summary as brief_summary
import anvil_generate_deploy_stages as deploy_stages

SCRIPTS_DIR = Path(__file__).parent
KNOWN_ISSUES = SCRIPTS_DIR.parent / "known-tool-issues.yml"
# Job evidence compares a failing test with the last run the tool passed
# in, counting only runs that tested it, so that run can lie further back
# than the streak; the brief's own history window bounds it in practice.
RESULTS_RUNS = brief_summary.HISTORY_WINDOW
# Normally one new run per rebuild; the cap keeps a bad key or model from
# looping over a backlog.
BRIEFS_PER_REBUILD = 2


def run_order(run_id: str) -> tuple[str, str]:
    return (deploy_stages.run_timestamp(run_id) or "", run_id)


def eligible(runs_dir: Path, matrix_runs: list[str]) -> list[str]:
    """Runs in the generation's matrix (the runs that tested tools, which
    the brief's analysis covers) that have no brief, newer than the newest
    run that has one. Older gaps stay gaps: a brief written today would
    read today's history, not that night's."""
    with_brief = [r for r in matrix_runs if (runs_dir / r / "brief.json").is_file()]
    newest_brief = max(with_brief, key=run_order) if with_brief else ""
    candidates = [
        r for r in matrix_runs
        if not (runs_dir / r / "brief.json").is_file()
        and (not newest_brief or run_order(r) > run_order(newest_brief))
    ]
    return sorted(candidates, key=run_order)[-BRIEFS_PER_REBUILD:]


def with_signals(analysis: dict, runs_dir: Path) -> dict:
    """analysis.json with each run's signals.json folded into its entry,
    where build_facts reads them in place of the logs."""
    for run in analysis.get("runs", []):
        signals = runs_dir / run["run_id"] / "signals.json"
        if signals.is_file():
            with open(signals) as f:
                run.update(json.load(f))
    return analysis


def layout(target: str, runs_dir: Path, generation: Path, out: Path, fetch_results) -> None:
    """Recreate in out the files the brief reads for target. fetch_results(
    run_id, path) downloads that run's raw results.json, if it still exists."""
    with open(generation / "analysis-data/analysis.json") as f:
        analysis = with_signals(json.load(f), runs_dir)
    data = out / "docs/analysis-data"
    data.mkdir(parents=True)
    with open(data / "analysis.json", "w") as f:
        json.dump(analysis, f)

    raster = out / "docs/raster-data"
    shutil.copytree(generation / "raster-data", raster)
    with open(raster / "matrix.json") as f:
        matrix_runs = json.load(f).get("runs", [])
    for run_id in matrix_runs:
        detail = runs_dir / run_id / "detail.json"
        if detail.is_file():
            (raster / "runs" / run_id).mkdir(parents=True)
            shutil.copy(detail, raster / "runs" / run_id / "detail.json")

    reports = out / "reports/anvil"
    reports.mkdir(parents=True)
    with_inventory = [r for r in matrix_runs if (runs_dir / r / "inventory").is_dir()
                      and run_order(r) <= run_order(target)]
    if with_inventory:
        source = runs_dir / max(with_inventory, key=run_order) / "inventory/testable-tool-ids.txt"
        if source.is_file():
            shutil.copy(source, reports / "testable-tool-ids.txt")

    recent = matrix_runs[: matrix_runs.index(target) + 1][-RESULTS_RUNS:]
    for run_id in recent:
        path = reports / "tool-tests" / run_id / "results.json"
        path.parent.mkdir(parents=True)
        fetch_results(run_id, path)


def generate(target: str, workdir: Path, server_context: str) -> dict | None:
    """Run the brief generator in workdir; the run's brief, or None if the
    call failed (the run stays eligible for the next rebuild)."""
    out = workdir / "brief-summary.json"
    result = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "anvil_generate_brief_summary.py"),
         "--run-id", target, "--out", str(out), "--known-issues", str(KNOWN_ISSUES),
         "--server-context", server_context],
        cwd=workdir, text=True, capture_output=True,
    )
    sys.stdout.write(result.stdout)
    if result.returncode != 0 or not out.is_file():
        print(f"::warning::No brief for {target}: {(result.stderr or '').strip()[-500:]}")
        return None
    with open(out) as f:
        return json.load(f).get("summaries", {}).get(target)


def write_briefs(runs_dir: Path, generation: Path, work: Path, server_context: str,
                 fetch_results, store) -> list[str]:
    """Brief every eligible run; store(run_id, brief_path) persists one.
    Returns the runs briefed."""
    if not os.environ.get("GEMINI_API_KEY"):
        print("GEMINI_API_KEY is not set - no briefs this rebuild")
        return []
    with open(generation / "raster-data/matrix.json") as f:
        matrix_runs = json.load(f).get("runs", [])
    written = []
    for target in eligible(runs_dir, matrix_runs):
        workdir = work / "briefs" / target
        shutil.rmtree(workdir, ignore_errors=True)
        layout(target, runs_dir, generation, workdir, fetch_results)
        result = generate(target, workdir, server_context)
        if result is None:
            continue
        path = runs_dir / target / "brief.json"
        with open(path, "w") as f:
            json.dump(result, f, indent=2)
        store(target, path)
        written.append(target)
        print(f"Wrote the brief for {target}")
    return written
