"""Build the per-run records the reports bucket keeps for each run, from the
repo layout the report generators write (docs/*-data/, reports/<instance>/).

One run's records are everything the dashboards need from it, so the
indexes can be rebuilt without the raw results or logs, which expire:

    runs/<run_id>/entries.json   rows this run adds to each combined index
                                 (raster manifest entry and cells, deploy and
                                 Galaxy-startup stage timings, cost summary,
                                 deployment outcome, including failures)
    runs/<run_id>/detail.json    raster inspector drill-down
    runs/<run_id>/signals.json   what the results brief reads from the logs
                                 (component versions, pool exhaustion)
    runs/<run_id>/parallelism.json, job-runtime.json, cost.json,
        cost-reconciliation.json, brief.json, results.html
    runs/<run_id>/inventory/{installed,testable}-tool-ids.txt
    raw/<run_id>/results/...     raw galaxy-tool-test output
    raw/<run_id>/logs/...        deployment and pod logs

The same code serves the backfill (--all) and the in-run upload (--run-id),
so a record built from history and one built tonight cannot differ in
shape. Records hold paths within the bucket, never full URLs: the raster's
results_html_url becomes "runs/<run_id>/results.html".

Usage: anvil_run_records.py OUT_DIR (--all | --run-id ID ...)
       [--root DIR] [--instance NAME] [--stage-history] [--inventory-run ID]
       [--deployment FILE]
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import anvil_generate_brief_summary as brief  # noqa: E402
import anvil_generate_deploy_stages as deploy_stages  # noqa: E402

PER_RUN_FILES = {
    "docs/raster-data/runs/{run_id}/detail.json": "detail.json",
    "docs/parallelism-data/runs/{run_id}.json": "parallelism.json",
    "docs/job-runtime-data/runs/{run_id}.json": "job-runtime.json",
    "docs/cost-data/runs/{run_id}.json": "cost.json",
    "docs/cost-data/reconciliation/{run_id}.json": "cost-reconciliation.json",
    "docs/tool-tests/{run_id}/results.html": "results.html",
}
STAGES_PATH = "docs/deploy-data/stages.json"
STARTUP_STAGES_PATH = "docs/deploy-data/galaxy-startup-stages.json"
INVENTORY_FILES = ("installed-tool-ids.txt", "testable-tool-ids.txt")
RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*-\d{6}-\d{6}$")


def load_json(path: Path, default=None):
    if not path.is_file():
        return default
    with open(path) as f:
        return json.load(f)


def runs_by_id(entries: list[dict]) -> dict[str, dict]:
    return {entry["run_id"]: entry for entry in entries if entry.get("run_id")}


def stage_runs_from_history(root: Path, path: str) -> dict[str, dict]:
    """Every run any committed version of a stages file ever held, newest
    version winning. The generators rebuild these files from logs that are
    pruned after 30 days, so older runs survive only in git history."""
    revisions = subprocess.run(
        ["git", "-C", str(root), "log", "--reverse", "--format=%H", "--", path],
        check=True, capture_output=True, text=True,
    ).stdout.split()
    merged: dict[str, dict] = {}
    for revision in revisions:
        shown = subprocess.run(
            ["git", "-C", str(root), "show", f"{revision}:{path}"],
            capture_output=True, text=True,
        )
        if shown.returncode != 0:
            continue
        try:
            merged.update(runs_by_id(json.loads(shown.stdout).get("runs", [])))
        except json.JSONDecodeError:
            continue
    return merged


class Sources:
    """The combined files, loaded once and indexed by run id."""

    def __init__(self, root: Path, stage_history: bool, instance: str = "anvil"):
        self.root = root
        self.instance = instance
        self.reports = root / "reports" / instance
        self.manifest = runs_by_id(load_json(root / "docs/raster-data/manifest.json", []))
        matrix = load_json(root / "docs/raster-data/matrix.json", {})
        self.cells: dict[str, dict[str, dict]] = {}
        for tool_id, runs in matrix.get("cells", {}).items():
            for run_id, cell in runs.items():
                self.cells.setdefault(run_id, {})[tool_id] = cell
        self.stages = runs_by_id(load_json(root / STAGES_PATH, {}).get("runs", []))
        self.startup_stages = runs_by_id(load_json(root / STARTUP_STAGES_PATH, {}).get("runs", []))
        if stage_history:
            self.stages = {**stage_runs_from_history(root, STAGES_PATH), **self.stages}
            self.startup_stages = {
                **stage_runs_from_history(root, STARTUP_STAGES_PATH),
                **self.startup_stages,
            }
        self.costs = runs_by_id(load_json(root / "docs/cost-data/costs.json", {}).get("runs", []))
        self.briefs = load_json(root / "docs/analysis-data/brief-summary.json", {}).get("summaries", {})

    def all_run_ids(self) -> set[str]:
        ids = set(self.manifest) | set(self.cells) | set(self.stages)
        ids |= set(self.startup_stages) | set(self.costs) | set(self.briefs)
        for pattern in PER_RUN_FILES:
            parent = self.root / pattern.split("{run_id}")[0]
            if parent.is_dir():
                ids |= {p.name.removesuffix(".json") for p in parent.iterdir()}
        for parent in (self.reports / "tool-tests", self.reports / "deployments"):
            if parent.is_dir():
                ids |= {p.name for p in parent.iterdir() if p.is_dir()}
        return {run_id for run_id in ids if run_id.startswith(f"{self.instance}-")}


def entries_for(sources: Sources, run_id: str, deployment: dict | None) -> dict:
    entries = {}
    manifest_entry = sources.manifest.get(run_id)
    if manifest_entry:
        has_report = (sources.root / f"docs/tool-tests/{run_id}/results.html").is_file()
        entries["raster_manifest"] = dict(
            manifest_entry,
            results_html_url=f"runs/{run_id}/results.html" if has_report else None,
        )
    if run_id in sources.cells:
        entries["raster_cells"] = sources.cells[run_id]
    for key, table in (
        ("deploy_stages", sources.stages),
        ("startup_stages", sources.startup_stages),
        ("costs", sources.costs),
    ):
        if run_id in table:
            entries[key] = table[run_id]
    # Deploy stages fold all but the globally largest tasks into "Other",
    # so a stored stage list depends on which other runs were charted with
    # it. Keep the full per-task durations while the log exists and let the
    # rebuild do the folding; older runs only have the folded list.
    log = sources.reports / "deployments" / run_id / "ansible-output.log"
    durations = deploy_stages.parse_task_durations(str(log)) if log.is_file() else {}
    if durations:
        entries["deploy_task_durations"] = durations
        entries.pop("deploy_stages", None)
    for key in ("deploy_stages", "startup_stages"):
        if key in entries:
            entries[key] = {k: v for k, v in entries[key].items() if k != "log_url"}
    if deployment:
        entries["deployment"] = deployment
    return entries


def copy_tree(src: Path, dst: Path) -> None:
    if not src.is_dir():
        return
    for path in src.rglob("*"):
        if path.is_file():
            target = dst / path.relative_to(src)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)


def write_run(sources: Sources, run_id: str, out: Path, deployment: dict | None,
              with_inventory: bool) -> list[str]:
    root = sources.root
    run_dir = out / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    entries = entries_for(sources, run_id, deployment)
    with open(run_dir / "entries.json", "w") as f:
        json.dump(entries, f, separators=(",", ":"))
    for pattern, name in PER_RUN_FILES.items():
        src = root / pattern.format(run_id=run_id)
        if src.is_file():
            shutil.copy2(src, run_dir / name)
    if run_id in sources.briefs:
        with open(run_dir / "brief.json", "w") as f:
            json.dump(sources.briefs[run_id], f, indent=2)
    if (sources.reports / "deployments" / run_id).is_dir():
        with open(run_dir / "signals.json", "w") as f:
            json.dump(brief.run_signals(run_id, str(sources.reports)), f, indent=2)
    if with_inventory:
        for name in INVENTORY_FILES:
            src = sources.reports / name
            if src.is_file():
                (run_dir / "inventory").mkdir(exist_ok=True)
                shutil.copy2(src, run_dir / "inventory" / name)

    copy_tree(sources.reports / "tool-tests" / run_id, out / "raw" / run_id / "results")
    copy_tree(sources.reports / "deployments" / run_id, out / "raw" / run_id / "logs")
    return sorted(str(p.relative_to(run_dir)) for p in run_dir.rglob("*") if p.is_file())


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("out_dir", type=Path)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--instance", default="anvil",
                        help="Read reports/<instance>/; --all takes only <instance>- run ids")
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--all", action="store_true")
    which.add_argument("--run-id", action="append")
    parser.add_argument("--stage-history", action="store_true",
                        help="Recover stage timings from every committed version of the stages files")
    parser.add_argument("--inventory-run", help="Attach reports/<instance>/*-tool-ids.txt to this run")
    parser.add_argument("--deployment", type=Path,
                        help="This run's deployment outcome (JSON), written by the workflow")
    args = parser.parse_args()

    sources = Sources(args.root, args.stage_history, args.instance)
    run_ids = sorted(sources.all_run_ids()) if args.all else args.run_id
    invalid = [r for r in run_ids if not RUN_ID_RE.match(r)]
    if invalid:
        parser.error(f"not a run id: {invalid}")
    deployment = load_json(args.deployment) if args.deployment else None
    for run_id in run_ids:
        files = write_run(sources, run_id, args.out_dir, deployment,
                          with_inventory=run_id == args.inventory_run)
        print(f"{run_id}: {len(files)} record files")


if __name__ == "__main__":
    main()
