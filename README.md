# Galaxy tool tests

Automated tool testing for Galaxy instances that serve the
[AnVIL](https://anvilproject.org/) and
[CFDE](https://galaxy.cfdeworkspace.org/) communities. Every night a fixed
list of tools is run through each tool's own test cases, and the results
are published as dashboards:

- [Tool tests](https://tool-tests.anvilproject.org/raster.html): a tool by
  run heatmap, with each failing test's details and full report
- [Results brief](https://tool-tests.anvilproject.org/results-brief.html):
  failures grouped into incidents, with an AI-written diagnosis of the
  newest run
- [Deployment stage timing](https://tool-tests.anvilproject.org/deploy-stages.html):
  how long each part of an AnVIL deployment and Galaxy's startup took
- [Costs](https://tool-tests.anvilproject.org/costs.html): the GCP cost of
  each AnVIL run, checked against billing

The Instance menu in each dashboard's header switches between instances
(or add `?instance=cfde` to the address); an instance shows only the
tabs it has data for.

## Instances

| Instance | What is tested | Workflow |
|---|---|---|
| AnVIL | A fresh Galaxy deployed for each run on a GCE VM with [galaxy-k8s-boot](https://github.com/galaxyproject/galaxy-k8s-boot), then deleted | `anvil-nightly.yaml` (daily) |
| CFDE | The hosted CFDE Workspace Galaxy at TACC, as a non-admin bot account | `cfde-nightly.yaml` (on demand) |

Each instance's settings are in `instances/<name>.yml`. The tools it tests
are a pinned list of tool ids and versions: `.github/scheduled-tool-ids.txt`
for AnVIL, `tool-lists/cfde/` for CFDE. Testing the same list every night
keeps runs comparable. A weekly job
(`update-scheduled-tool-versions.yaml`) moves each instance's pins to the
newest versions that instance has: AnVIL's from the newest run's inventory
in the bucket, CFDE's by asking the server. Which tools are on a list is
decided by hand.

## How a run flows

1. The run tests every pinned tool with `galaxy-tool-test`, the client
   Galaxy itself uses for tool tests
   (`.github/actions/tool-tests`, or the AnVIL job's own steps).
2. It turns its results and logs into per-run records and uploads them to
   the public bucket `gs://galaxy-tool-tests-reports`, under
   `<instance>/runs/<run_id>/`. Raw results and logs go to
   `<instance>/raw/<run_id>/`.
3. A publish job (`_publish.yaml`) rebuilds the dashboards' indexes from
   every run's records, writes the newest run's results brief, and points
   `<instance>/index/current.json` at the new set of indexes.
4. The dashboards, served by GitHub Pages from `docs/`, read the bucket
   directly.

Run data is never committed to this repository.

## What is kept, and for how long

- Per-run records, including each run's HTML test report: indefinitely.
  The dashboards are rebuilt from these alone.
- Raw results and logs: 90 days. After that a run's dashboard entries
  remain, but its log links disappear.
- The full results and logs of any run are also attached to its GitHub
  Actions run as a workflow artifact, kept for 90 days.

## Repository layout

| Path | Contents |
|---|---|
| `.github/workflows/` | The nightly and on-demand workflows; a leading `_` marks reusable ones |
| `.github/actions/tool-tests/` | The shared test-running steps |
| `.github/scripts/` | Report generation, bucket upload and index rebuild, with their tests |
| `instances/` | Per-instance settings |
| `tool-lists/` | Pinned tool lists other than AnVIL's |
| `docs/` | The dashboard pages (Jekyll on GitHub Pages) |
| `benchmarks/` | Workload definitions for the benchmark experiment |

## Working on it

Runs need the project's GCP access and secrets, so a workflow change is
validated by dispatching it. The Python scripts have unit tests:

    cd .github/scripts && python3 -m unittest

To preview the dashboards locally (needs `python-liquid` and `PyYAML`):

    python3 .github/scripts/preview_docs.py /tmp/preview
    cd /tmp/preview && python3 -m http.server 8000

then open <http://localhost:8000/raster.html>. The bucket accepts requests
from that address.

To test another hosted Galaxy (one someone else runs), write
`instances/<name>.yml` with `name` (lower-case letters, digits and
hyphens, matching the file name), `galaxy_url`, `api_key_secret` (the name of a
repository secret holding a bot account's API key), `tool_list`, and
`test_client_ref` (that server's Galaxy release branch), plus the tool
list. Optional time limits: `test_wait_seconds` (one test's jobs,
queueing included; default 900), `tool_timeout_seconds` (all of one
tool's tests; 0 is none; default 3600) and `test_budget_seconds` (the
whole list; tools not done by then become errors; default none). Then
run `hosted-tool-tests.yaml` with the instance name. Its results stay
in the workflow artifact unless publishing is turned on.
Publishing to the dashboards also needs the instance's `label`,
`dashboards` and `brief_context`, an entry in `docs/_data/instances.json`
(a test checks the two match), and a 90-day lifecycle rule for
`<name>/raw/` in the bucket. Add `version_source: live` to have the
weekly job keep its pins current, and a caller like `cfde-nightly.yaml`
for regular runs.
