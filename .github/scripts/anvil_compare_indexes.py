"""Check the bucket-built dashboard data against the git-built data it
replaces, during the migration's side-by-side period.

freeze: record every run id and which per-run views it has in the git data
(docs/ at one commit). Comparing run ids and views, not totals, catches a
missing run even when the counts happen to match.

compare: diff one bucket generation (and the per-run records) against the
git data and a frozen baseline. Differences the migration makes on purpose
are normalised away: report links become bucket paths, log links are only
set while the raw log exists, and deploy-stage history may hold runs the
git data had already lost. Anything else is a regression, and the command
exits non-zero.

HTML reports are not downloaded (they are most of the bucket's size), so
their existence comes from a listing of the actual bucket objects
(--report-objects, one gs:// URL per line), not from complete.json, which
only says what an upload meant to write.

Usage: anvil_compare_indexes.py freeze DOCS_ROOT OUT.json
       anvil_compare_indexes.py compare DOCS_ROOT GENERATION_DIR RUNS_DIR
                                        [--baseline BASELINE.json]
                                        [--report-objects LISTING]
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

VIEWS = {
    "raster": "docs/raster-data/runs/{run_id}/detail.json",
    "html_report": "docs/tool-tests/{run_id}/results.html",
    "parallelism": "docs/parallelism-data/runs/{run_id}.json",
    "job_runtime": "docs/job-runtime-data/runs/{run_id}.json",
    "cost": "docs/cost-data/runs/{run_id}.json",
    "reconciliation": "docs/cost-data/reconciliation/{run_id}.json",
}
RECORD_FILES = {
    "raster": "detail.json",
    "html_report": "results.html",
    "parallelism": "parallelism.json",
    "job_runtime": "job-runtime.json",
    "cost": "cost.json",
    "reconciliation": "cost-reconciliation.json",
    "brief": "brief.json",
}


def load(path: Path, default=None):
    if not path.is_file():
        return default
    with open(path) as f:
        return json.load(f)


def by_run(entries: list[dict]) -> dict[str, dict]:
    return {e["run_id"]: e for e in entries}


def git_views(docs_root: Path) -> dict[str, list[str]]:
    manifest = by_run(load(docs_root / "docs/raster-data/manifest.json", []))
    analysis = by_run(load(docs_root / "docs/analysis-data/analysis.json", {}).get("runs", []))
    briefs = load(docs_root / "docs/analysis-data/brief-summary.json", {}).get("summaries", {})
    stages = by_run(load(docs_root / "docs/deploy-data/stages.json", {}).get("runs", []))
    startup = by_run(load(docs_root / "docs/deploy-data/galaxy-startup-stages.json", {}).get("runs", []))
    costs = by_run(load(docs_root / "docs/cost-data/costs.json", {}).get("runs", []))
    run_ids = set(manifest) | set(analysis) | set(briefs) | set(stages) | set(startup) | set(costs)
    views: dict[str, list[str]] = {}
    for run_id in sorted(run_ids):
        present = [name for name, pattern in VIEWS.items()
                   if (docs_root / pattern.format(run_id=run_id)).is_file()]
        for name, table in (("manifest", manifest), ("analysis", analysis), ("brief", briefs),
                            ("deploy_stages", stages), ("startup_stages", startup), ("costs", costs)):
            if run_id in table:
                present.append(name)
        views[run_id] = sorted(present)
    return views


def freeze(docs_root: Path, out: Path) -> None:
    commit = subprocess.run(["git", "-C", str(docs_root), "rev-parse", "HEAD"],
                            capture_output=True, text=True).stdout.strip()
    views = git_views(docs_root)
    with open(out, "w") as f:
        json.dump({"commit": commit, "runs": views}, f, indent=1)
    counts: dict[str, int] = {}
    for present in views.values():
        for name in present:
            counts[name] = counts.get(name, 0) + 1
    print(f"Froze {len(views)} runs at {commit[:9]}: {dict(sorted(counts.items()))}")


def report_runs(listing: Path) -> set[str]:
    return {line.rstrip().rsplit("/", 2)[-2] for line in listing.read_text().splitlines()
            if line.rstrip().endswith("/results.html")}


def bucket_views(gen: Path, runs_dir: Path, reports: set[str] | None) -> dict[str, set[str]]:
    """The same view names git_views() reports, as one bucket generation and
    the per-run records provide them."""
    views: dict[str, set[str]] = {}
    for name, path, key in (
        ("manifest", "raster-data/manifest.json", None),
        ("analysis", "analysis-data/analysis.json", "runs"),
        ("deploy_stages", "deploy-data/stages.json", "runs"),
        ("startup_stages", "deploy-data/galaxy-startup-stages.json", "runs"),
        ("costs", "cost-data/costs.json", "runs"),
    ):
        data = load(gen / path, {} if key else [])
        for entry in data.get(key, []) if key else data:
            views.setdefault(entry["run_id"], set()).add(name)
    for run_id in load(gen / "analysis-data/brief-summary.json", {}).get("summaries", {}):
        views.setdefault(run_id, set()).add("brief")
    for run_dir in runs_dir.iterdir() if runs_dir.is_dir() else []:
        listed = set(load(run_dir / "complete.json", {}).get("files", []))
        for name, record in RECORD_FILES.items():
            if name == "brief" or (name == "html_report" and reports is not None):
                continue
            if record in listed or (run_dir / record).is_file():
                views.setdefault(run_dir.name, set()).add(name)
    for run_id in reports or ():
        views.setdefault(run_id, set()).add("html_report")
    return views


def without(entry: dict | None, *keys: str) -> dict | None:
    return None if entry is None else {k: v for k, v in entry.items() if k not in keys}


class Report:
    def __init__(self):
        self.problems: list[str] = []
        self.notes: list[str] = []

    def problem(self, text: str) -> None:
        self.problems.append(text)

    def compare_runs(self, name: str, old: dict, new: dict, ignore=(), new_may_add=False) -> None:
        missing = sorted(set(old) - set(new))
        extra = sorted(set(new) - set(old))
        if missing:
            self.problem(f"{name}: {len(missing)} run(s) missing, e.g. {missing[:3]}")
        if extra:
            (self.notes if new_may_add else self.problems).append(
                f"{name}: {len(extra)} run(s) only in the bucket, e.g. {extra[:3]}")
        differing = [r for r in set(old) & set(new)
                     if without(old[r], *ignore) != without(new[r], *ignore)]
        if differing:
            self.problem(f"{name}: {len(differing)} run(s) differ, e.g. {sorted(differing)[:3]}")


def check_report_links(report: "Report", name: str, old: dict, new: dict) -> None:
    """A run git links a report for must link exactly its bucket report."""
    for run_id, entry in new.items():
        expected = f"runs/{run_id}/results.html"
        had_link = bool(old.get(run_id, {}).get("results_html_url"))
        link = entry.get("results_html_url")
        if (had_link and link != expected) or (link and link != expected):
            report.problem(f"{name}: {run_id} links {link!r}, expected {expected!r}")


def compare(docs_root: Path, gen: Path, runs_dir: Path, baseline: Path | None,
            report_listing: Path | None) -> int:
    report = Report()
    d = docs_root / "docs"
    reports = report_runs(report_listing) if report_listing else None

    old_manifest = by_run(load(d / "raster-data/manifest.json", []))
    new_manifest = by_run(load(gen / "raster-data/manifest.json", []))
    check_report_links(report, "raster manifest", old_manifest, new_manifest)
    report.compare_runs("raster manifest", old_manifest, new_manifest, ignore=("results_html_url",))

    old_matrix = load(d / "raster-data/matrix.json", {})
    new_matrix = load(gen / "raster-data/matrix.json", {})
    for key in ("tools", "runs", "cells"):
        if old_matrix.get(key) != new_matrix.get(key):
            report.problem(f"raster matrix: '{key}' differs")

    # The git copy was written while the generator listed recovered
    # incidents in set order, which varied from process to process.
    def analysis_runs(path: Path) -> dict[str, dict]:
        runs = by_run(load(path, {}).get("runs", []))
        for run in runs.values():
            run["recovered"] = sorted(run.get("recovered", []), key=lambda r: (r["tool"], r["id"]))
        return runs

    old_analysis = analysis_runs(d / "analysis-data/analysis.json")
    new_analysis = analysis_runs(gen / "analysis-data/analysis.json")
    check_report_links(report, "analysis", old_analysis, new_analysis)
    report.compare_runs("analysis", old_analysis, new_analysis, ignore=("results_html_url",))
    old_briefs = load(d / "analysis-data/brief-summary.json", {}).get("summaries", {})
    new_briefs = load(gen / "analysis-data/brief-summary.json", {}).get("summaries", {})
    report.compare_runs("briefs", old_briefs, new_briefs)
    report.compare_runs(
        "costs",
        by_run(load(d / "cost-data/costs.json", {}).get("runs", [])),
        by_run(load(gen / "cost-data/costs.json", {}).get("runs", [])),
    )
    report.compare_runs(
        "startup stages",
        by_run(load(d / "deploy-data/galaxy-startup-stages.json", {}).get("runs", [])),
        by_run(load(gen / "deploy-data/galaxy-startup-stages.json", {}).get("runs", [])),
        ignore=("log_url",), new_may_add=True,
    )
    report.compare_runs(
        "deploy stages",
        by_run(load(d / "deploy-data/stages.json", {}).get("runs", [])),
        by_run(load(gen / "deploy-data/stages.json", {}).get("runs", [])),
        ignore=("log_url",), new_may_add=True,
    )

    for name, pattern in VIEWS.items():
        record = RECORD_FILES[name]
        for path in sorted((docs_root / pattern.split("{run_id}")[0]).glob("*")):
            run_id = path.name.removesuffix(".json")
            source = docs_root / pattern.format(run_id=run_id)
            if not source.is_file():
                continue
            target = runs_dir / run_id / record
            listed = load(runs_dir / run_id / "complete.json", {}).get("files", [])
            if name == "html_report" and reports is not None:
                if run_id not in reports:
                    report.problem(f"per-run {name}: {run_id} has no results.html in the bucket")
            elif not target.is_file() and record not in listed:
                report.problem(f"per-run {name}: {run_id} has no {record}")
            elif record.endswith(".json") and load(source) != load(target):
                report.problem(f"per-run {name}: {run_id}/{record} differs")

    # Checked against the bucket, not git: git keeps losing stage timings
    # as their logs are pruned, which the bucket is meant to stop.
    if baseline:
        present = bucket_views(gen, runs_dir, reports)
        for run_id, views in load(baseline)["runs"].items():
            if not (runs_dir / run_id / "complete.json").is_file():
                report.problem(f"baseline: {run_id} is not a complete run in the bucket")
                continue
            lost = sorted(set(views) - present.get(run_id, set()))
            if lost:
                report.problem(f"baseline: {run_id} has no {lost} in the bucket")

    for note in report.notes:
        print(f"note: {note}")
    for problem in report.problems:
        print(f"REGRESSION: {problem}")
    print(f"{len(report.problems)} regression(s), {len(report.notes)} note(s)")
    return 1 if report.problems else 0


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    fr = sub.add_parser("freeze")
    fr.add_argument("docs_root", type=Path)
    fr.add_argument("out", type=Path)
    cp = sub.add_parser("compare")
    cp.add_argument("docs_root", type=Path)
    cp.add_argument("generation_dir", type=Path)
    cp.add_argument("runs_dir", type=Path)
    cp.add_argument("--baseline", type=Path)
    cp.add_argument("--report-objects", type=Path,
                    help="Listing of the bucket's runs/*/results.html objects")
    args = parser.parse_args()
    if args.command == "freeze":
        freeze(args.docs_root, args.out)
    else:
        sys.exit(compare(args.docs_root, args.generation_dir, args.runs_dir, args.baseline,
                         args.report_objects))


if __name__ == "__main__":
    main()
