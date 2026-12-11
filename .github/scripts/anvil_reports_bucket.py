"""Upload runs to the reports bucket and rebuild its dashboard indexes.

Bucket layout, per instance (see anvil_run_records.py for a run's records):

    <instance>/runs/<run_id>/...      records, kept forever
    <instance>/raw/<run_id>/...       raw results and logs, expire after 90 days
    <instance>/index/gen/<gen>/...    one complete, immutable set of indexes
    <instance>/index/current.json     {"generation": ...}: what pages read
    <instance>/latest/                newest inventory, for the version bump

upload: stores a run's files, then complete.json listing them. A rebuild
ignores runs without complete.json, so a half-uploaded run is invisible
rather than half-present. Uploading never deletes, so records added later
(a cost reconciliation, a brief) are kept.

rebuild: reads only runs/ (never raw/, which expires), writes a new
generation, then swaps index/current.json. GCS replaces one object
atomically but not a set, so a reader always sees one whole generation.
Everything is gzip-encoded except files that already are .gz; GCS serves
them decompressed to clients that don't accept gzip.

add-reconciliations: uploads cost reconciliations, which arrive days after
their run, as runs/<run_id>/cost-reconciliation.json - only those the
bucket does not have yet, so an existing record is never rewritten.

cost-data: lays out the current generation's costs.json and every run's
cost records as anvil_reconcile_costs.py reads them (costs.json, runs/,
reconciliation/), so it skips runs already reconciled.

Usage: anvil_reports_bucket.py upload RECORDS_DIR --instance NAME [--source S]
       anvil_reports_bucket.py add-reconciliations DIR --instance NAME
       anvil_reports_bucket.py cost-data OUT_DIR --instance NAME
       anvil_reports_bucket.py rebuild --instance NAME [--work DIR]
                                       [--local-only OUT_DIR] [--briefs]
"""

import argparse
import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import anvil_bucket_briefs as bucket_briefs  # noqa: E402
import anvil_generate_deploy_stages as deploy_stages  # noqa: E402

BUCKET = "galaxy-tool-tests-reports"
SCRIPTS_DIR = Path(__file__).parent
RECORD_CACHE = "public, max-age=86400"
POINTER_CACHE = "no-cache"
GENERATIONS_KEPT = 5
STARTUP_LOG_NAMES = ("galaxy-web-startup.log.gz", "galaxy-web-startup.log")
# gcloud guesses a type from the extension and has none for these, so
# browsers would download the logs the dashboards link to.
TEXT_SUFFIXES = (".log", ".jsonl")
TEXT_TYPE = "text/plain; charset=utf-8"


def gcloud(*args: str, capture: bool = False) -> str:
    result = subprocess.run(
        ["gcloud", "storage", *args], check=True, text=True,
        capture_output=capture,
    )
    return result.stdout if capture else ""


def stage_for_upload(src: Path, stage: Path) -> tuple[Path, Path, Path]:
    """Split src into gzip-encoded trees, plain text and everything else,
    and an as-is tree (already-.gz files stay as they are, or a download
    would hand back doubly compressed bytes)."""
    encoded, text, plain = stage / "encoded", stage / "text", stage / "plain"
    for path in src.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(src)
        if path.name.endswith(".gz"):
            target = plain / rel
        elif path.name.endswith(TEXT_SUFFIXES):
            target = text / rel
        else:
            target = encoded / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.name.endswith(".gz"):
            shutil.copy2(path, target)
        else:
            with open(path, "rb") as f_in, gzip.open(target, "wb") as f_out:
                shutil.copyfileobj(f_in, f_out)
    return encoded, text, plain


def rsync_up(src: Path, dest: str, encoded: bool, cache_control: str,
             content_type: str = "") -> None:
    if not src.is_dir() or not any(src.rglob("*")):
        return
    args = ["rsync", str(src), dest, "--recursive", f"--cache-control={cache_control}"]
    if encoded:
        args.append("--content-encoding=gzip")
    if content_type:
        args.append(f"--content-type={content_type}")
    gcloud(*args)


def upload_tree(src: Path, dest: str, cache_control: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        encoded, text, plain = stage_for_upload(src, Path(tmp))
        rsync_up(encoded, dest, True, cache_control)
        rsync_up(text, dest, True, cache_control, TEXT_TYPE)
        rsync_up(plain, dest, False, cache_control)


def upload(records_dir: Path, instance: str, source: str) -> None:
    prefix = f"gs://{BUCKET}/{instance}"
    run_ids = sorted(p.name for p in (records_dir / "runs").iterdir() if p.is_dir())
    upload_tree(records_dir, prefix, RECORD_CACHE)

    with tempfile.TemporaryDirectory() as tmp:
        markers = Path(tmp) / "runs"
        for run_id in run_ids:
            run_dir = records_dir / "runs" / run_id
            files = sorted(str(p.relative_to(run_dir)) for p in run_dir.rglob("*") if p.is_file())
            (markers / run_id).mkdir(parents=True)
            with open(markers / run_id / "complete.json", "w") as f:
                json.dump({
                    "run_id": run_id,
                    "files": files,
                    "source": source,
                    "completed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }, f, indent=2)
        upload_tree(Path(tmp), prefix, RECORD_CACHE)
    print(f"Uploaded {len(run_ids)} run(s) to {prefix}/runs/")


def add_reconciliations(reconciliation_dir: Path, instance: str, requested: str = "") -> int:
    prefix = f"gs://{BUCKET}/{instance}/runs"
    try:
        listing = gcloud("ls", f"{prefix}/*/cost-reconciliation.json", capture=True)
    except subprocess.CalledProcessError:
        listing = ""
    present = {line.rsplit("/", 2)[-2] for line in listing.split()}
    new = sorted(p for p in reconciliation_dir.glob("*.json") if p.stem not in present)
    if requested and requested in present:
        print(f"::warning::{requested} already has a reconciliation in the bucket; "
              "records are never replaced, so the new one was not stored")
    with tempfile.TemporaryDirectory() as tmp:
        for path in new:
            target = Path(tmp) / "runs" / path.stem / "cost-reconciliation.json"
            target.parent.mkdir(parents=True)
            shutil.copy(path, target)
        upload_tree(Path(tmp), f"gs://{BUCKET}/{instance}", RECORD_CACHE)
    print(f"Added {len(new)} reconciliation(s)")
    return len(new)


def cost_data(out: Path, instance: str) -> None:
    prefix = f"gs://{BUCKET}/{instance}"
    pointer = json.loads(gcloud("cat", f"{prefix}/index/current.json", capture=True))
    (out / "runs").mkdir(parents=True, exist_ok=True)
    (out / "reconciliation").mkdir(exist_ok=True)
    gcloud("cp", f"{prefix}/index/gen/{pointer['generation']}/cost-data/costs.json", str(out / "costs.json"))
    with tempfile.TemporaryDirectory() as tmp:
        gcloud("rsync", f"{prefix}/runs", tmp, "--recursive",
               "--exclude=^(?!.*/cost(-reconciliation)?\\.json$).*")
        for path in Path(tmp).glob("*/cost.json"):
            shutil.copy(path, out / "runs" / f"{path.parent.name}.json")
        for path in Path(tmp).glob("*/cost-reconciliation.json"):
            shutil.copy(path, out / "reconciliation" / f"{path.parent.name}.json")
    print(f"Cost data for {len(list((out / 'runs').iterdir()))} run(s), "
          f"{len(list((out / 'reconciliation').iterdir()))} already reconciled")


def load(path: Path, default=None):
    if not path.is_file():
        return default
    with open(path) as f:
        return json.load(f)


def raw_files(instance: str) -> set[str]:
    try:
        listing = gcloud("ls", "--recursive", f"gs://{BUCKET}/{instance}/raw/**", capture=True)
    except subprocess.CalledProcessError:
        return set()
    marker = f"gs://{BUCKET}/{instance}/"
    return {line.strip().removeprefix(marker) for line in listing.splitlines() if line.startswith(marker)}


def deploy_stage_runs(entries: dict[str, dict], raw: set[str]) -> list[dict]:
    full = {r: e["deploy_task_durations"] for r, e in entries.items() if "deploy_task_durations" in e}
    totals: dict[str, float] = {}
    for durations in full.values():
        for name, seconds in durations.items():
            totals[name] = totals.get(name, 0.0) + seconds
    named = {
        name for name, _ in sorted(totals.items(), key=lambda kv: -kv[1])[: deploy_stages.MAX_INDIVIDUAL_STAGES]
    }
    runs = []
    for run_id in sorted(entries, key=run_order):
        if run_id in full:
            run = {
                "run_id": run_id,
                "timestamp": deploy_stages.run_timestamp(run_id),
                "total_seconds": round(sum(full[run_id].values()), 2),
                "stages": deploy_stages.build_stages(full[run_id], named),
            }
        elif "deploy_stages" in entries[run_id]:
            run = dict(entries[run_id]["deploy_stages"])
        else:
            continue
        log = f"raw/{run_id}/logs/ansible-output.log"
        if log in raw:
            run["log_url"] = log
        runs.append(run)
    return runs


def startup_stage_runs(entries: dict[str, dict], raw: set[str]) -> list[dict]:
    runs = []
    for run_id in sorted(entries, key=run_order):
        if "startup_stages" not in entries[run_id]:
            continue
        run = dict(entries[run_id]["startup_stages"])
        for name in STARTUP_LOG_NAMES:
            if f"raw/{run_id}/logs/{name}" in raw:
                run["log_url"] = f"raw/{run_id}/logs/{name}"
                break
        runs.append(run)
    return runs


def build_generation(runs_dir: Path, out: Path, raw: set[str]) -> list[str]:
    """Write every index from runs_dir's complete runs into out. Returns the
    run ids included."""
    # In time order: the run id's prefix is a dispatch input, so sorting by
    # name would misplace a run named differently from the nightly.
    complete = sorted((p.name for p in runs_dir.iterdir() if (p / "complete.json").is_file()),
                      key=run_order)
    entries = {run_id: load(runs_dir / run_id / "entries.json", {}) for run_id in complete}

    raster_runs = [r for r in complete if "raster_manifest" in entries[r]]
    manifest = [entries[r]["raster_manifest"] for r in raster_runs]
    cells: dict[str, dict[str, dict]] = {}
    for run_id in raster_runs:
        for tool_id, cell in entries[run_id].get("raster_cells", {}).items():
            cells.setdefault(tool_id, {})[run_id] = cell
    tools = sorted(cells, key=lambda t: (t.rsplit("/", 1)[-1].lower(), t))
    matrix = {"tools": tools, "runs": raster_runs, "cells": {t: cells[t] for t in tools}}

    (out / "raster-data").mkdir(parents=True, exist_ok=True)
    with open(out / "raster-data/manifest.json", "w") as f:
        json.dump(manifest, f, indent=2)
    with open(out / "raster-data/matrix.json", "w") as f:
        json.dump(matrix, f, separators=(",", ":"))

    (out / "deploy-data").mkdir(parents=True, exist_ok=True)
    with open(out / "deploy-data/stages.json", "w") as f:
        json.dump({"runs": deploy_stage_runs(entries, raw)}, f, separators=(",", ":"))
    with open(out / "deploy-data/galaxy-startup-stages.json", "w") as f:
        json.dump({"runs": startup_stage_runs(entries, raw)}, f, separators=(",", ":"))

    costs = [entries[r]["costs"] for r in complete if "costs" in entries[r]]
    costs.sort(key=lambda r: r.get("timestamp", ""))
    (out / "cost-data").mkdir(parents=True, exist_ok=True)
    with open(out / "cost-data/costs.json", "w") as f:
        json.dump({"runs": costs}, f, separators=(",", ":"))

    # The analysis generator reads docs/raster-data/ relative to its cwd,
    # including each run's detail.json for the incident clustering.
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp)
        raster = scratch / "docs/raster-data"
        (raster / "runs").mkdir(parents=True)
        shutil.copy(out / "raster-data/manifest.json", raster / "manifest.json")
        shutil.copy(out / "raster-data/matrix.json", raster / "matrix.json")
        for run_id in raster_runs:
            detail = runs_dir / run_id / "detail.json"
            if detail.is_file():
                (raster / "runs" / run_id).mkdir()
                shutil.copy(detail, raster / "runs" / run_id / "detail.json")
        subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "anvil_generate_analysis_data.py")],
            cwd=scratch, check=True,
        )
        (out / "analysis-data").mkdir(parents=True, exist_ok=True)
        shutil.copy(scratch / "docs/analysis-data/analysis.json", out / "analysis-data/analysis.json")

    briefs = {r: load(runs_dir / r / "brief.json") for r in complete}
    with open(out / "analysis-data/brief-summary.json", "w") as f:
        json.dump({"summaries": {r: b for r, b in sorted(briefs.items()) if b}}, f, indent=2)
        f.write("\n")
    return complete


def run_order(run_id: str) -> tuple[str, str]:
    # The run id's prefix is a dispatch input, so only its trailing
    # -YYMMDD-HHMMSS orders runs in time.
    return (deploy_stages.run_timestamp(run_id) or "", run_id)


def newer_inventory(with_inventory: list[str], current: str) -> str | None:
    """The run whose inventory should replace latest/, if any."""
    if not with_inventory:
        return None
    newest = max(with_inventory, key=run_order)
    if current and run_order(newest) <= run_order(current):
        return None
    return newest


def update_latest(instance: str, runs_dir: Path, complete: list[str]) -> None:
    prefix = f"gs://{BUCKET}/{instance}/latest"
    try:
        current = json.loads(gcloud("cat", f"{prefix}/source.json", capture=True)).get("run_id", "")
    except subprocess.CalledProcessError:
        current = ""
    newest = newer_inventory([r for r in complete if (runs_dir / r / "inventory").is_dir()], current)
    if newest is None:
        return
    with tempfile.TemporaryDirectory() as tmp:
        latest = Path(tmp)
        for path in (runs_dir / newest / "inventory").iterdir():
            shutil.copy(path, latest / path.name)
        with open(latest / "source.json", "w") as f:
            json.dump({"run_id": newest}, f)
        rsync_up(latest, prefix, False, POINTER_CACHE)
    print(f"latest/ now from {newest}")


def prune_generations(instance: str, keep: str) -> None:
    prefix = f"gs://{BUCKET}/{instance}/index/gen/"
    listing = gcloud("ls", prefix, capture=True).split()
    generations = sorted(line.rstrip("/").rsplit("/", 1)[-1] for line in listing if line.endswith("/"))
    stale = [g for g in generations[:-GENERATIONS_KEPT] if g != keep]
    for generation in stale:
        gcloud("rm", "--recursive", f"{prefix}{generation}/")
    if stale:
        print(f"Pruned {len(stale)} old generation(s)")


def store_brief(instance: str, run_id: str, path: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp) / "runs" / run_id
        tree.mkdir(parents=True)
        shutil.copy(path, tree / "brief.json")
        upload_tree(Path(tmp), f"gs://{BUCKET}/{instance}", RECORD_CACHE)


def fetch_results(instance: str, raw: set[str], run_id: str, path: Path) -> None:
    name = f"raw/{run_id}/results/results.json"
    if name in raw:
        gcloud("cp", f"gs://{BUCKET}/{instance}/{name}", str(path))


def brief_context(instance: str) -> str:
    # Imported here: a failed deploy uploads with this module before any
    # pip install has run.
    import yaml
    with open(SCRIPTS_DIR.parents[1] / "instances" / f"{instance}.yml") as f:
        return yaml.safe_load(f).get("brief_context", "")


def rebuild(instance: str, work: Path, local_only: Path | None, briefs: bool) -> None:
    prefix = f"gs://{BUCKET}/{instance}"
    # Absolute: the brief generator runs in a subdirectory of it.
    work = work.resolve()
    runs_dir = work / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    gcloud("rsync", f"{prefix}/runs", str(runs_dir), "--recursive",
           "--exclude=.*results\\.html$")
    raw = raw_files(instance)

    generation = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = local_only or (work / "gen" / generation)
    complete = build_generation(runs_dir, out, raw)
    if briefs and not local_only:
        written = bucket_briefs.write_briefs(
            runs_dir, out, work, brief_context(instance),
            lambda run_id, path: fetch_results(instance, raw, run_id, path),
            lambda run_id, path: store_brief(instance, run_id, path),
        )
        if written:
            shutil.rmtree(out)
            build_generation(runs_dir, out, raw)
    print(f"Built generation {generation} from {len(complete)} complete run(s)")
    if local_only:
        return

    upload_tree(out, f"{prefix}/index/gen/{generation}", RECORD_CACHE)
    with tempfile.TemporaryDirectory() as tmp:
        pointer = Path(tmp)
        with open(pointer / "current.json", "w") as f:
            json.dump({
                "generation": generation,
                "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "runs": len(complete),
            }, f)
        # Uncompressed: gcloud storage cat, unlike browsers and rsync,
        # hands back gzip-encoded objects still compressed.
        rsync_up(pointer, f"{prefix}/index", False, POINTER_CACHE)
    print(f"index/current.json -> {generation}")
    update_latest(instance, runs_dir, complete)
    prune_generations(instance, generation)


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    up = sub.add_parser("upload")
    up.add_argument("records_dir", type=Path)
    up.add_argument("--instance", required=True)
    up.add_argument("--source", default="run")
    rc = sub.add_parser("add-reconciliations")
    rc.add_argument("reconciliation_dir", type=Path)
    rc.add_argument("--instance", required=True)
    rc.add_argument("--requested", default="", help="A run reconciled on request, to warn if it was not stored")
    cd = sub.add_parser("cost-data")
    cd.add_argument("out_dir", type=Path)
    cd.add_argument("--instance", required=True)
    rb = sub.add_parser("rebuild")
    rb.add_argument("--instance", required=True)
    rb.add_argument("--work", type=Path, default=Path(tempfile.gettempdir()) / "reports-rebuild")
    rb.add_argument("--local-only", type=Path, help="Build into this directory without publishing")
    rb.add_argument("--briefs", action="store_true",
                    help="Write missing results briefs (needs GEMINI_API_KEY)")
    args = parser.parse_args()

    if args.command == "upload":
        upload(args.records_dir, args.instance, args.source)
    elif args.command == "cost-data":
        cost_data(args.out_dir, args.instance)
    elif args.command == "add-reconciliations":
        added = add_reconciliations(args.reconciliation_dir, args.instance, args.requested)
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write(f"added={added}\n")
    else:
        rebuild(args.instance, args.work, args.local_only, args.briefs)


if __name__ == "__main__":
    main()
