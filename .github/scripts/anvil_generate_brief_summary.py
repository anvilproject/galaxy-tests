"""Generate docs/analysis-data/brief-summary.json: the "Results brief"
page's AI-written takeaway for one run, via the Gemini API.

The dashboards already show what failed and when, so the brief exists to
diagnose: why a tool fails and what to check. Deterministic code decides
which tools deserve that, from each tool's own pass/fail history in the
raster matrix (error signatures are no good for this: their text varies
run to run, so a long-failing tool looks new every day):

- investigate: failed 2 to 7 runs in a row. A single bad day is usually
  transient and is only mentioned in passing; past 7 runs the problem is
  known and gets one line.
- tracked: failing, with an entry in .github/known-tool-issues.yml. The
  brief cites the link instead of diagnosing the tool again, and names
  entries whose tool passes again so they get deleted.

Each investigated tool goes to the model with the evidence a person would
gather first: the failing tests' messages, the versions tested now and at
the last pass, other installed versions, and for up to two failing jobs
the stdio rule that made Galaxy fail them, their error lines, and how
they differ from the same test's job in the last passing run (error lines
already present then, container, stdout, command line). That comparison
is what separates a changed tool from changed error detection or changed
expected outputs. The model returns JSON (an overview plus, per tool, a
headline, an assessment, a diagnosis and a next step) checked against a
response schema.

Gemini 4 ignores sampling parameters such as temperature and is due to
reject them, so none are sent; thinking level is set explicitly.

Local use needs only GEMINI_API_KEY and a checkout of main:

    python3 .github/scripts/anvil_generate_brief_summary.py \\
        --run-id <run> --no-save

--facts-only prints the model's input instead, --instruction-file tries
an alternative system instruction, and --known-issues "" ignores the
known-issues file, to check what the model concludes on its own.
"""

import argparse
import gzip
import json
import os
import re
import sys
from datetime import datetime, timezone

ANALYSIS_PATH_DEFAULT = "docs/analysis-data/analysis.json"
OUT_PATH_DEFAULT = "docs/analysis-data/brief-summary.json"
MATRIX_PATH_DEFAULT = "docs/raster-data/matrix.json"
DEPLOYMENTS_DIR = "reports/anvil/deployments"
TOOL_TESTS_DIR = "reports/anvil/tool-tests"
DETAILS_DIR_DEFAULT = "docs/raster-data/runs"
INVENTORY_PATH_DEFAULT = "reports/anvil/testable-tool-ids.txt"
KNOWN_ISSUES_PATH_DEFAULT = ".github/known-tool-issues.yml"
MODEL_DEFAULT = "gemini-4-neon"
THINKING_LEVEL_DEFAULT = "medium"

# A tool failing this many runs in a row gets its own investigation; past
# INVESTIGATE_MAX_STREAK it is a known problem and gets one line, not a
# repeated daily investigation.
INVESTIGATE_MIN_STREAK = 2
INVESTIGATE_MAX_STREAK = 7
# Tools investigated with full evidence; the rest are only named. A new
# instance can start with dozens failing (CFDE had 33), which would make
# every brief a long, near-identical list.
INVESTIGATE_CAP = 12
HISTORY_WINDOW = 14
FAILING_TESTS_CAP = 4
JOB_EVIDENCE_CAP = 2
FAILURE_MESSAGE_CHARS = 300
ERROR_LINE_CHARS = 200
ERROR_LINES_CAP = 8
STDERR_TAIL_LINES = 6
STDOUT_TAIL_LINES = 3
COMMAND_DIFF_CAP = 15

GALAXY_VERSION_RE = re.compile(r'"galaxy_version"\s*:\s*"([^"]+)"')
GALAXY_JOB_IMAGE_VERSION_RE = re.compile(r"galaxy-min:([0-9]+\.[0-9]+(?:\.[0-9]+)?)")
K8S_VERSION_RE = re.compile(r'"Running in Kubernetes cluster".*?\bgit="([^"]+)"')
GALAXY_CHART_VERSION_RE = re.compile(r"Galaxy Chart Version:\s*(\S.*?)\s*$")

SHARED_CAP = 8
TOOL_VERSION_CHANGE_CAP = 8

# A raw error sample is only attached (and elaboration only invited) for
# incidents meeting this "substantial" bar - see is_substantial_new().
# Everything shared already clears SHARED_TOOL_THRESHOLD (2 tools) in
# anvil_generate_analysis_data.py, so any *new* shared incident already
# qualifies; single-tool new issues need to hit this test count (or touch
# more than one version) to count as more than a one-off blip.
SUBSTANTIAL_NEW_ISOLATED_MIN_TESTS = 3
RAW_SAMPLE_CHARS = 600

SYSTEM_INSTRUCTION = """\
<role>
You are the first-pass analyst for a nightly job that runs tool tests
against a Galaxy server; server says which one and how it is run. The dashboard already shows
which tools failed, when, and how often. Your value is the diagnosis:
why a tool fails and what to do about it. Readers use your brief as the
starting point for a deeper investigation, so give them a conclusion
and the evidence for it, not a recap.
</role>

<input>
A JSON object computed by deterministic code from the run's results.
- server: the Galaxy under test, and what is and is not known about it.
- deployment_version_changes, shared_incidents,
  run_level_signals.queuepool_timeout_count (database connection-pool
  exhaustion in the server log; null means not checked).
- investigate: tools that failed 2 to 7 runs in a row and are not yet
  tracked. Each has its history (X failed, . passed, - untested, oldest
  first), the failing tests and their messages, the versions tested now
  and at the last pass, other installed versions, and job_evidence.
- job_evidence, per failing test: whether a job ran, its exit code, the
  tool's stdio rule that made Galaxy fail it (why_galaxy_failed_the_job),
  error lines and the end of stderr and stdout. last_pass_job is the same
  test in the last passing run, possibly at an older tool version: its
  own stdio verdict, which error lines were already present then and
  which are new, and what changed in runner, container, stdout and
  command line.
- tracked: failing tools with a known issue already filed (link, note).
- first_failures: failing this run after passing the previous one; most
  clear by the next run.
- long_standing: failing for more than 7 runs in a row.
- investigate_not_detailed: further tools in the same state as
  investigate, without evidence (only present when there are many).
- recovered_after_streak, known_issues_now_passing.
</input>

<diagnosis_method>
For each tool in investigate, reason through these silently:
1. Did a job run? If not, the failure lies in test submission or input
   staging, not in the tool.
2. If it ran, why was it failed: an exit code, a stdio regex on a
   stream, or an output that differs from the expected one?
3. Set it against last_pass_job. Evidence present in both a failing and
   a passing job cannot be the cause on its own; what changed is. For
   example, the same error line in both, with a stdio regex now firing on
   it, means the tool's error detection changed, not the tool's
   behavior.
4. If the job ran with the same version, container and stdout as the
   last pass but an output comparison now fails, the expected output or
   the test setup changed, not the tool. A newer installed version of
   the tool is a likely source of different expected outputs.
5. Failures that move between tests, or come and go in the history,
   point to flakiness; say which environmental cause the errors suggest.
You may use general knowledge of Galaxy (tool XML, stdio rules,
detect_errors, test data) and of common bioinformatics tools to explain
the evidence. Never present a commit, pull request or configuration
change that is not in the input as fact.
</diagnosis_method>

<task>
overview: at most 3 sentences: the day's takeaway. Name the tools that
need attention, each with its likely cause in a few words. Mention a
core version change or shared incident if there is one. Treat
first_failures in at most one short clause as likely transient, unless
one arrived with a version change. Cite tracked and long_standing tools
in one short clause as known. If investigate_not_detailed is present,
say in one short clause how many more tools are failing repeatedly. Name any known_issues_now_passing as
passing again, so their known-issue entry can be removed. If nothing
needs attention, say so in one sentence.

tools: one entry per tool in investigate, in the given order.
- headline: the conclusion, under 20 words, naming the cause rather
  than the symptom.
- assessment: your single best classification.
- diagnosis: at most 4 sentences giving the most likely root cause and
  the specific evidence that points to it. Do not recount counts,
  dates, history, runner names or container ids unless they are that
  evidence.
- next_step: one sentence: the check or fix that would confirm or
  resolve the cause.
</task>

<constraints>
- Plain text: no markdown, lists or code blocks. Short quoted error
  fragments are fine.
- Mark inference with "likely" or "possibly". If the evidence does not
  support a cause, say the cause is unclear and name the evidence that
  would settle it.
- Calm tone throughout; nothing here is an emergency.
</constraints>
"""


def short_tool_name(tool_id: str) -> str:
    return tool_id.rsplit("/", 1)[-1]


def is_substantial_new(i: dict) -> bool:
    """New this run, and either shared (already >=2 tools per
    SHARED_TOOL_THRESHOLD upstream) or a single-tool hit big enough to be
    more than a one-off blip - the bar for attaching a raw sample and
    inviting the model to elaborate at all."""
    if i.get("state") != "New":
        return False
    if i.get("shared"):
        return True
    return (i.get("tests_affected") or 0) >= SUBSTANTIAL_NEW_ISOLATED_MIN_TESTS or (
        i.get("versions_affected") or 0
    ) > 1


def trim_incident(i: dict) -> dict:
    trimmed = {
        "title": i.get("title"),
        "category": i.get("category"),
        "state": i.get("state"),
        "tools_affected": i.get("tools_affected"),
        "fraction_of_toolset": i.get("fraction_of_toolset"),
        "tests_affected": i.get("tests_affected"),
        "streak": i.get("streak"),
        "versions_affected": i.get("versions_affected"),
    }
    # Name the tool when there's exactly one - the common case for
    # tool-specific (non-shared) incidents, and worth the extra context.
    # Skipped for genuinely shared incidents (dozens of tools) where no
    # single name is representative and the title is what matters.
    tools_detail = i.get("tools_detail") or []
    if len(tools_detail) == 1:
        trimmed["tool"] = short_tool_name(tools_detail[0]["tool_id"])
    # See is_substantial_new()'s docstring and SYSTEM_INSTRUCTION for why
    # this is gated this tightly - a minor/persistent/continuing incident
    # must never carry this, or the model has grounds to elaborate on it.
    if is_substantial_new(i):
        raw = (i.get("sample") or {}).get("raw") or ""
        if raw:
            trimmed["sample_raw"] = raw[:RAW_SAMPLE_CHARS]
        trimmed["first_seen_run"] = i.get("first_seen_run")
    return trimmed


def count_queuepool_timeouts(run_id: str, deployments_dir: str | None = None) -> int | None:
    """Direct evidence of server-side DB/connection-pool overload for this
    run, independent of any one incident - the same signal used to
    manually diagnose this failure mode via galaxy-k8s-boot PR #115.
    Returns None (not 0) when the log isn't available, so the caller can
    tell "checked, found none" apart from "couldn't check"."""
    deployments_dir = deployments_dir or DEPLOYMENTS_DIR
    for name in ("galaxy-web.log.gz", "galaxy-web.log"):
        path = os.path.join(deployments_dir, run_id, name)
        if not os.path.isfile(path):
            continue
        opener = gzip.open if path.endswith(".gz") else open
        count = 0
        with opener(path, "rt", errors="replace") as f:
            for line in f:
                if "QueuePool limit" in line:
                    count += 1
        return count
    return None


def _extract_galaxy_version(
    run_id: str, deployments_dir: str | None = None, tool_tests_dir: str | None = None
) -> str | None:
    """Extract the Galaxy server version for a run from tool-test results.json
    (data.job.galaxy_version), falling back to galaxy-job.log(.gz) container
    tag if needed. Reads in 64 KiB chunks so multi-megabyte single-line JSON
    files are scanned in under a millisecond."""
    deployments_dir = deployments_dir or DEPLOYMENTS_DIR
    tool_tests_dir = tool_tests_dir or TOOL_TESTS_DIR
    results_path = os.path.join(tool_tests_dir, run_id, "results.json")
    if os.path.isfile(results_path):
        tail = ""
        with open(results_path, "r", errors="replace") as f:
            while chunk := f.read(65536):
                window = tail + chunk
                m = GALAXY_VERSION_RE.search(window)
                if m:
                    return m.group(1)
                tail = window[-128:]
    for name in ("galaxy-job.log.gz", "galaxy-job.log"):
        path = os.path.join(deployments_dir, run_id, name)
        if not os.path.isfile(path):
            continue
        opener = gzip.open if path.endswith(".gz") else open
        with opener(path, "rt", errors="replace") as f:
            for line in f:
                m = GALAXY_JOB_IMAGE_VERSION_RE.search(line)
                if m:
                    return m.group(1)
    return None


def _extract_k8s_version(run_id: str, deployments_dir: str | None = None) -> str | None:
    """Extract the Kubernetes/RKE2 version logged at startup in ingress-nginx.log(.gz)."""
    deployments_dir = deployments_dir or DEPLOYMENTS_DIR
    for name in ("ingress-nginx.log.gz", "ingress-nginx.log"):
        path = os.path.join(deployments_dir, run_id, name)
        if not os.path.isfile(path):
            continue
        opener = gzip.open if path.endswith(".gz") else open
        with opener(path, "rt", errors="replace") as f:
            for line in f:
                m = K8S_VERSION_RE.search(line)
                if m:
                    return m.group(1)
    return None


def _extract_galaxy_chart_version(run_id: str, deployments_dir: str | None = None) -> str | None:
    """Extract the explicit Galaxy Helm chart version from ansible-output.log(.gz)
    when set to a concrete version rather than '(role default)'."""
    deployments_dir = deployments_dir or DEPLOYMENTS_DIR
    for name in ("ansible-output.log.gz", "ansible-output.log"):
        path = os.path.join(deployments_dir, run_id, name)
        if not os.path.isfile(path):
            continue
        opener = gzip.open if path.endswith(".gz") else open
        with opener(path, "rt", errors="replace") as f:
            for line in f:
                m = GALAXY_CHART_VERSION_RE.search(line)
                if m:
                    val = m.group(1).strip().strip("\"',")
                    if val and val != "(role default)":
                        return val
                    return None
    return None


def extract_deployment_versions(
    run_id: str, deployments_dir: str | None = None, tool_tests_dir: str | None = None
) -> dict[str, str]:
    """Return core deployment component versions for run_id (excluding tool versions)."""
    versions: dict[str, str] = {}
    galaxy_version = _extract_galaxy_version(run_id, deployments_dir, tool_tests_dir)
    if galaxy_version:
        versions["galaxy_version"] = galaxy_version
    k8s_version = _extract_k8s_version(run_id, deployments_dir)
    if k8s_version:
        versions["k8s_version"] = k8s_version
    chart_version = _extract_galaxy_chart_version(run_id, deployments_dir)
    if chart_version:
        versions["galaxy_chart_version"] = chart_version
    return versions


def run_signals(run_id: str, reports_dir: str) -> dict:
    """What the brief reads from a run's logs, for its signals.json record:
    the logs expire from the bucket after 90 days, and the brief runs where
    they were never downloaded."""
    deployments_dir = os.path.join(reports_dir, "deployments")
    return {
        "deployment_versions": extract_deployment_versions(
            run_id, deployments_dir, os.path.join(reports_dir, "tool-tests")
        ),
        "queuepool_timeout_count": count_queuepool_timeouts(run_id, deployments_dir),
    }


def get_run_deployment_versions(
    run: dict, cache: dict[str, dict[str, str]] | None = None
) -> dict[str, str]:
    run_id = run["run_id"]
    if cache is not None and run_id in cache:
        return cache[run_id]
    versions = extract_deployment_versions(run_id)
    if isinstance(run.get("deployment_versions"), dict):
        for k, v in run["deployment_versions"].items():
            if v:
                versions[k] = str(v)
    if cache is not None:
        cache[run_id] = versions
    return versions


def compute_deployment_version_changes(
    target_versions: dict[str, str],
    prior_runs: list[dict],
    cache: dict[str, dict[str, str]] | None = None,
) -> dict[str, dict[str, str]]:
    """Compare target_versions against the most recent prior run that recorded
    each component version. Only components whose version changed are returned."""
    changes: dict[str, dict[str, str]] = {}
    for component, current_val in target_versions.items():
        if not current_val:
            continue
        for prev_run in reversed(prior_runs):
            prev_versions = get_run_deployment_versions(prev_run, cache)
            prev_val = prev_versions.get(component)
            if prev_val:
                if prev_val != current_val:
                    changes[component] = {
                        "previous": prev_val,
                        "current": current_val,
                        "previous_run_id": prev_run["run_id"],
                    }
                break
    return changes


def _bad_tests(cell: dict) -> int:
    return (cell.get("tests_failed") or 0) + (cell.get("tests_errored") or 0)


def compute_tool_version_changes(matrix: dict | None, run_id: str) -> list[dict]:
    """Tools that fail this run, did not fail in their previous tested
    run, and were tested at different versions then - i.e. failures that
    arrived together with a tool update."""
    if not matrix or run_id not in matrix.get("runs", []):
        return []
    prior_runs = matrix["runs"][: matrix["runs"].index(run_id)]
    changes = []
    for tool, cells in matrix.get("cells", {}).items():
        current = cells.get(run_id)
        if not current or not _bad_tests(current):
            continue
        previous_run = next((r for r in reversed(prior_runs) if r in cells), None)
        if previous_run is None:
            continue
        previous = cells[previous_run]
        if _bad_tests(previous):
            continue
        if sorted(previous.get("versions") or []) == sorted(current.get("versions") or []):
            continue
        changes.append(
            {
                "tool": short_tool_name(tool),
                "previous_versions": previous.get("versions"),
                "current_versions": current.get("versions"),
                "previous_run_id": previous_run,
                "tests_failed_or_errored": _bad_tests(current),
                "tests_attempted": current.get("tests_attempted"),
            }
        )
    changes.sort(key=lambda c: -c["tests_failed_or_errored"])
    return changes[:TOOL_VERSION_CHANGE_CAP]


RUN_DATE_RE = re.compile(r"(\d{2})(\d{2})(\d{2})-\d{6}$")


def run_date(run_id: str | None) -> str | None:
    """Run ids end in yymmdd-hhmmss; readers know runs by date."""
    match = RUN_DATE_RE.search(run_id or "")
    return f"20{match.group(1)}-{match.group(2)}-{match.group(3)}" if match else run_id


def _cell_failed(cell: dict | None) -> bool:
    return bool(cell) and _bad_tests(cell) > 0


def failing_streak(cells: dict, runs: list[str]) -> int:
    """Consecutive runs, ending at runs[-1], in which the tool failed.
    Runs where the tool was not tested neither break nor extend it."""
    streak = 0
    for run in reversed(runs):
        cell = cells.get(run)
        if cell is None:
            continue
        if not _cell_failed(cell):
            break
        streak += 1
    return streak


def tested_runs(cells: dict, runs: list[str]) -> list[str]:
    return [r for r in runs if r in cells]


def load_detail(details_dir: str, run_id: str) -> dict:
    path = os.path.join(details_dir, run_id, "detail.json")
    if not os.path.isfile(path):
        return {}
    with open(path) as f:
        return json.load(f)


def bad_test_entries(detail: dict, tool_id: str) -> list[dict]:
    entries = []
    for version, tests in (detail.get(tool_id) or {}).items():
        for test in tests:
            if test.get("status") in ("failure", "error"):
                entries.append(dict(test, version=version))
    return entries


def test_message(test: dict) -> str:
    problems = test.get("output_problems") or []
    return test.get("execution_problem") or (problems[0] if problems else "") or ""


VOLATILE_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|/tmp/\S+|/galaxy/server/database/\S+"
)
TIMESTAMP_RE = re.compile(r"\[?\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\]?\s*")


def normalized(text: str | None) -> str:
    """Strip paths, ids and timestamps that differ between otherwise
    identical runs, so text from two runs can be compared."""
    return TIMESTAMP_RE.sub("", VOLATILE_RE.sub("<path>", text or "")).strip()


class ResultsCache:
    """results.json files are large (~15 MB); load each at most once."""

    def __init__(self, tool_tests_dir: str):
        self.tool_tests_dir = tool_tests_dir
        self._jobs: dict[str, dict | None] = {}

    def jobs(self, run_id: str) -> dict | None:
        """{(tool_id, version, test_index): job} for one run, or None if
        the run's results.json is not available."""
        if run_id not in self._jobs:
            path = os.path.join(self.tool_tests_dir, run_id, "results.json")
            if not os.path.isfile(path):
                self._jobs[run_id] = None
            else:
                with open(path) as f:
                    tests = json.load(f).get("tests", [])
                self._jobs[run_id] = {
                    (t["data"].get("tool_id"), t["data"].get("tool_version"), t["data"].get("test_index")): (
                        t["data"].get("job") or {}
                    )
                    for t in tests
                    if t.get("data")
                }
        return self._jobs[run_id]

    def find(self, run_id: str, tool_id: str, test_index, version: str) -> tuple[str, dict] | None:
        """The job for this test in run_id, preferring the same tool
        version but accepting another: after a version bump the last pass
        ran the previous version."""
        jobs = self.jobs(run_id) or {}
        if (tool_id, version, test_index) in jobs:
            return version, jobs[(tool_id, version, test_index)]
        for (tool, other_version, index), job in jobs.items():
            if tool == tool_id and index == test_index and job:
                return other_version, job
        return None


def job_container(job: dict) -> str | None:
    for metric in job.get("job_metrics") or []:
        if metric.get("name") == "container_id":
            return metric.get("value")
    return None


ERROR_LINE_RE = re.compile(
    r"error|exception|traceback|fatal|killed|denied|no such file|not found|out of memory|segmentation|"
    r"cannot|could not|failed",
    re.IGNORECASE,
)


def error_lines(text: str | None) -> list[str]:
    seen: list[str] = []
    for line in normalized(text).splitlines():
        line = line.strip()[:ERROR_LINE_CHARS]
        if line and ERROR_LINE_RE.search(line) and line not in seen:
            seen.append(line)
    return seen


def last_lines(text: str | None, count: int) -> list[str]:
    lines = [line.strip()[:ERROR_LINE_CHARS] for line in normalized(text).splitlines() if line.strip()]
    return lines[-count:]


def failure_triggers(job: dict) -> list[str]:
    """Why Galaxy marked the job failed: the tool's stdio rules that
    matched (exit code or a regex on stdout/stderr)."""
    triggers = []
    for message in job.get("job_messages") or []:
        kind = message.get("type") or "rule"
        stream = message.get("stream")
        match = message.get("match") or message.get("code_desc") or message.get("desc")
        triggers.append(f"{kind}{f' on {stream}' if stream else ''}: {match!r}")
    return triggers


def command_tokens(job: dict) -> list[str]:
    return normalized(job.get("command_line")).split()


def job_evidence(tool_id: str, test: dict, run_id: str, last_pass_run: str | None, results: ResultsCache) -> dict | None:
    """The failing job as Galaxy recorded it, set against the same test's
    job in the last run where the tool passed. Identical evidence on both
    sides points away from the tool; what differs points to the cause."""
    found = results.find(run_id, tool_id, test.get("test_index"), test["version"])
    if not found:
        return None
    _, current = found
    if not current:
        return {"test_index": test.get("test_index"), "job": "none; the test failed before a job was created"}
    current_errors = error_lines(current.get("tool_stderr"))
    evidence = {
        "test_index": test.get("test_index"),
        "job_state": current.get("state"),
        "exit_code": current.get("exit_code"),
        "why_galaxy_failed_the_job": failure_triggers(current),
        "stderr_error_lines": current_errors[:ERROR_LINES_CAP],
        "stderr_last_lines": last_lines(current.get("tool_stderr"), STDERR_TAIL_LINES),
        "stdout_last_lines": last_lines(current.get("tool_stdout"), STDOUT_TAIL_LINES),
        "runner": current.get("job_runner_name"),
        "container": job_container(current),
    }
    previous = results.find(last_pass_run, tool_id, test.get("test_index"), test["version"]) if last_pass_run else None
    if not previous:
        evidence["last_pass_job"] = "not available"
        return evidence
    previous_version, previous_job = previous
    previous_errors = error_lines(previous_job.get("tool_stderr"))
    current_command, previous_command = command_tokens(current), command_tokens(previous_job)
    evidence["last_pass_job"] = {
        "date": run_date(last_pass_run),
        "version": previous_version,
        "job_state": previous_job.get("state"),
        "exit_code": previous_job.get("exit_code"),
        "why_galaxy_failed_the_job": failure_triggers(previous_job),
        "stderr_error_lines_also_present_then": [line for line in current_errors if line in previous_errors][
            :ERROR_LINES_CAP
        ],
        "stderr_error_lines_new_now": [line for line in current_errors if line not in previous_errors][:ERROR_LINES_CAP],
        "same_runner": previous_job.get("job_runner_name") == current.get("job_runner_name"),
        "same_container": job_container(previous_job) == job_container(current),
        "same_tool_stdout": normalized(previous_job.get("tool_stdout")) == normalized(current.get("tool_stdout")),
        "command_line_tokens_added": [t for t in current_command if t not in previous_command][:COMMAND_DIFF_CAP],
        "command_line_tokens_removed": [t for t in previous_command if t not in current_command][:COMMAND_DIFF_CAP],
    }
    return evidence


def parse_inventory(path: str) -> dict[str, list[str]]:
    """{unversioned tool id: [installed versions]} from testable-tool-ids.txt."""
    versions: dict[str, list[str]] = {}
    if not os.path.isfile(path):
        return versions
    with open(path) as f:
        for line in f:
            line = line.strip()
            if "/repos/" in line:
                tool_id, version = line.rsplit("/", 1)
                versions.setdefault(tool_id, []).append(version)
    return versions


def other_installed_versions(tool_id: str, tested: list[str], inventory: dict[str, list[str]]) -> list[str]:
    return sorted(v for v in inventory.get(tool_id, []) if v not in tested)


def history_strip(cells: dict, runs: list[str]) -> str:
    """One character per run, oldest first: X failed, . passed, - not tested."""
    return "".join("-" if r not in cells else ("X" if _cell_failed(cells[r]) else ".") for r in runs)


def investigate_entry(
    tool_id: str,
    cells: dict,
    runs: list[str],
    streak: int,
    details_dir: str,
    results: ResultsCache,
    inventory: dict[str, list[str]],
) -> dict:
    run_id = runs[-1]
    tested = tested_runs(cells, runs)
    streak_runs = tested[-streak:]
    earlier = tested[: len(tested) - streak]
    last_pass_run = earlier[-1] if earlier else None

    failing_by_run = {r: bad_test_entries(load_detail(details_dir, r), tool_id) for r in streak_runs}
    current_failures = failing_by_run[run_id]
    failing_sets = [
        sorted((t["version"], t.get("test_index")) for t in failures) for failures in failing_by_run.values() if failures
    ]
    window = tested[-HISTORY_WINDOW:]
    current_versions = cells[run_id].get("versions") or []
    streak_versions = sorted({v for r in streak_runs for v in (cells[r].get("versions") or [])})
    pass_versions = (cells[last_pass_run].get("versions") or []) if last_pass_run else []

    return {
        "tool": short_tool_name(tool_id),
        "consecutive_failing_runs": streak,
        "streak_started": run_date(streak_runs[0]),
        "last_passing_run": run_date(last_pass_run),
        "history_last_runs": history_strip(cells, runs[-HISTORY_WINDOW:]),
        "failed_runs_in_window": f"{sum(_cell_failed(cells[r]) for r in window)} of {len(window)}",
        "tests_failed_or_errored": _bad_tests(cells[run_id]),
        "tests_attempted": cells[run_id].get("tests_attempted"),
        "tested_versions": current_versions,
        "versions_tested_during_streak": streak_versions,
        "versions_tested_at_last_pass": pass_versions,
        "other_installed_versions": other_installed_versions(tool_id, current_versions, inventory),
        "same_tests_failed_every_run_of_streak": len({tuple(s) for s in failing_sets}) == 1
        if len(failing_sets) > 1
        else None,
        "failing_tests_this_run": [
            {
                "version": t["version"],
                "test_index": t.get("test_index"),
                "status": t.get("status"),
                "message": test_message(t)[:FAILURE_MESSAGE_CHARS],
            }
            for t in current_failures[:FAILING_TESTS_CAP]
        ],
        "failing_tests_earlier_in_streak": {
            run_date(r): [{"test_index": t.get("test_index"), "message": test_message(t)[:200]} for t in failures[:FAILING_TESTS_CAP]]
            for r, failures in failing_by_run.items()
            if r != run_id
        },
        "job_evidence": [
            e
            for e in (
                job_evidence(tool_id, t, run_id, last_pass_run, results)
                for t in current_failures[:JOB_EVIDENCE_CAP]
            )
            if e
        ],
    }


KNOWN_ISSUE_NOTE_CHARS = 120


def load_known_issues(path: str) -> dict[str, dict]:
    """{short tool id: {link, note}}. Malformed entries are skipped with a
    warning so a bad edit cannot stop the brief."""
    if not path or not os.path.isfile(path):
        return {}
    import yaml

    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    known = {}
    for tool, entry in raw.items():
        link = (entry or {}).get("link")
        note = str((entry or {}).get("note") or "").strip()
        if not link or len(note) > KNOWN_ISSUE_NOTE_CHARS:
            print(
                f"::warning::{path}: entry {tool!r} needs a link and a note of at most "
                f"{KNOWN_ISSUE_NOTE_CHARS} characters; ignored",
                file=sys.stderr,
            )
            continue
        known[str(tool)] = {"link": link, "note": note}
    return known


def tool_tiers(
    matrix: dict | None,
    run_id: str,
    details_dir: str = DETAILS_DIR_DEFAULT,
    tool_tests_dir: str = TOOL_TESTS_DIR,
    inventory_path: str = INVENTORY_PATH_DEFAULT,
    known_issues: dict[str, dict] | None = None,
) -> dict:
    """Sort this run's tools by how much attention they need, from each
    tool's own pass/fail history rather than error signatures (whose text
    varies run to run, making a long-failing tool look new)."""
    tiers = {
        "investigate": [],
        "tracked": [],
        "first_failures": [],
        "long_standing": [],
        "recovered_after_streak": [],
        "known_issues_now_passing": [],
    }
    known_issues = known_issues or {}
    if not matrix or run_id not in matrix.get("runs", []):
        return tiers
    runs = matrix["runs"][: matrix["runs"].index(run_id) + 1]
    results = ResultsCache(tool_tests_dir)
    inventory = parse_inventory(inventory_path)
    version_changes = {c["tool"]: c for c in compute_tool_version_changes(matrix, run_id)}

    for tool_id, cells in sorted(matrix.get("cells", {}).items()):
        if run_id not in cells:
            continue
        tested = tested_runs(cells, runs)
        window = tested[-HISTORY_WINDOW:]
        streak = failing_streak(cells, runs)
        name = short_tool_name(tool_id)
        known = known_issues.get(name)
        if streak == 0 and known:
            tiers["known_issues_now_passing"].append(name)
        if streak == 0:
            previous_streak = failing_streak(cells, tested[:-1]) if len(tested) > 1 else 0
            if previous_streak >= INVESTIGATE_MIN_STREAK:
                tiers["recovered_after_streak"].append({"tool": name, "failed_runs_before_recovery": previous_streak})
        elif streak == 1:
            entry = {
                "tool": name,
                "tests_failed_or_errored": _bad_tests(cells[run_id]),
                "tests_attempted": cells[run_id].get("tests_attempted"),
                "failed_runs_in_window": f"{sum(_cell_failed(cells[r]) for r in window)} of {len(window)}",
            }
            if name in version_changes:
                change = version_changes[name]
                entry["version_changed"] = {
                    "previous": change["previous_versions"],
                    "current": change["current_versions"],
                }
            if known:
                entry["known_issue"] = known
            tiers["first_failures"].append(entry)
        elif known:
            tiers["tracked"].append({"tool": name, "consecutive_failing_runs": streak, **known})
        elif streak <= INVESTIGATE_MAX_STREAK:
            tiers["investigate"].append(
                investigate_entry(tool_id, cells, runs, streak, details_dir, results, inventory)
            )
        else:
            tiers["long_standing"].append({"tool": name, "consecutive_failing_runs": streak})

    tiers["investigate"].sort(key=lambda t: (-t["consecutive_failing_runs"], t["tool"]))
    overflow = tiers["investigate"][INVESTIGATE_CAP:]
    if overflow:
        tiers["investigate"] = tiers["investigate"][:INVESTIGATE_CAP]
        tiers["investigate_not_detailed"] = [
            {"tool": t["tool"], "consecutive_failing_runs": t["consecutive_failing_runs"]} for t in overflow
        ]
    return tiers


def build_facts(
    analysis: dict, run_id: str | None, matrix: dict | None = None, known_issues: dict[str, dict] | None = None
) -> dict:
    runs = analysis["runs"]
    by_id = {r["run_id"]: idx for idx, r in enumerate(runs)}
    if run_id is None:
        idx = len(runs) - 1
    elif run_id in by_id:
        idx = by_id[run_id]
    else:
        raise SystemExit(f"run_id {run_id!r} not found in analysis.json")

    target = runs[idx]

    version_cache: dict[str, dict[str, str]] = {}
    deployment_versions = get_run_deployment_versions(target, version_cache)
    deployment_version_changes = compute_deployment_version_changes(
        deployment_versions, runs[:idx], version_cache
    )

    tiers = tool_tiers(matrix, target["run_id"], known_issues=known_issues)
    facts = {
        "run_id": target["run_id"],
        "run_date": run_date(target["run_id"]),
        "deployment_versions": deployment_versions,
        "deployment_version_changes": deployment_version_changes,
        "tools_attempted": target.get("tools_attempted"),
        "shared_incidents": [trim_incident(i) for i in target.get("shared_incidents", [])[:SHARED_CAP]],
        **tiers,
        "run_level_signals": {
            "queuepool_timeout_count": (
                target["queuepool_timeout_count"]
                if "queuepool_timeout_count" in target
                else count_queuepool_timeouts(target["run_id"])
            ),
            "queuepool_timeout_count_note": (
                "Count of 'QueuePool limit' DB-connection-pool-exhaustion errors in this "
                "run's own galaxy-web.log - direct evidence of server-side overload. "
                "null means the log wasn't available to check, NOT that it was clean."
            ),
        },
    }
    return facts


LEAKED_THOUGHT_MARKERS = (
    "The prompt says:",
    "Let's re-read the prompt",
    "Let's check if I need",
    "Let's write a clean",
    "[Wait —",
    "[Wait -",
)


def sanitize_summary_text(text: str) -> str:
    """Strip leaked inline chain-of-thought / self-correction blocks that
    thinking models occasionally emit mid-stream (e.g. '}[Wait — let's check
    if I need the second paragraph...')."""
    text = text.strip()
    if "}[" in text:
        before, after = text.split("}[", 1)
        before = before.strip()
        if before and before[-1] in ".!?":
            text = before
        else:
            # Drop the remainder of the corrupted thought paragraph and keep
            # clean paragraphs that follow.
            parts = re.split(r"\n\s*\n", after)
            text = "\n\n".join(parts[1:]).strip() if len(parts) > 1 else ""

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    clean_paragraphs = [
        p
        for p in paragraphs
        if not any(marker in p for marker in LEAKED_THOUGHT_MARKERS)
    ]
    return "\n\n".join(clean_paragraphs).strip()


def extract_gemini_text(data: dict) -> str:
    try:
        parts = data["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError, TypeError) as e:
        raise SystemExit(f"Unexpected Gemini response shape: {json.dumps(data)[:2000]}") from e

    non_thought_texts = [
        p["text"].strip()
        for p in parts
        if isinstance(p, dict)
        and not p.get("thought")
        and isinstance(p.get("text"), str)
        and p["text"].strip()
    ]
    if not non_thought_texts:
        raise SystemExit(f"No non-thought text parts in Gemini response: {json.dumps(data)[:2000]}")

    return "\n".join(non_thought_texts)


ASSESSMENTS = ["regression", "flaky", "test or harness", "infrastructure", "unclear"]
TOOL_TEXT_FIELDS = ("headline", "diagnosis", "next_step")


def response_schema(facts: dict) -> dict:
    tool_names = [t["tool"] for t in facts.get("investigate", [])]
    tool_item = {
        "type": "object",
        "properties": {
            "tool": {"type": "string", "enum": tool_names} if tool_names else {"type": "string"},
            "assessment": {"type": "string", "enum": ASSESSMENTS},
            **{field: {"type": "string"} for field in TOOL_TEXT_FIELDS},
        },
        "required": ["tool", "assessment", *TOOL_TEXT_FIELDS],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "overview": {"type": "string"},
            "tools": {"type": "array", "items": tool_item, "maxItems": len(tool_names)},
        },
        "required": ["overview", "tools"],
        "additionalProperties": False,
    }


def call_gemini(facts: dict, model: str, thinking_level: str, api_key: str, instruction: str = SYSTEM_INSTRUCTION) -> dict:
    # Imported here: the run's records use this module's log readers, and a
    # failed deploy uploads its record before any pip install has run.
    import requests

    # Gemini 4 models ignore temperature/top_p/top_k and will reject them,
    # so determinism comes from the instruction and the response schema.
    resp = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        params={"key": api_key},
        json={
            "system_instruction": {"parts": [{"text": instruction}]},
            "contents": [{"role": "user", "parts": [{"text": json.dumps(facts, indent=1)}]}],
            "generationConfig": {
                "thinkingConfig": {"thinkingLevel": thinking_level},
                "responseMimeType": "application/json",
                "responseJsonSchema": response_schema(facts),
            },
        },
        timeout=300,
    )
    if not resp.ok:
        raise SystemExit(f"Gemini API error {resp.status_code}: {resp.text[:2000]}")
    text = extract_gemini_text(resp.json())
    try:
        brief = json.loads(text)
    except json.JSONDecodeError as e:
        raise SystemExit(f"Gemini returned invalid JSON: {text[:2000]}") from e
    brief["overview"] = sanitize_summary_text(brief.get("overview", ""))
    if not brief["overview"]:
        raise SystemExit(f"Empty overview in Gemini response: {text[:2000]}")
    for tool in brief.get("tools", []):
        for field in TOOL_TEXT_FIELDS:
            tool[field] = sanitize_summary_text(tool.get(field, ""))
    investigated = [t["tool"] for t in facts.get("investigate", [])]
    order = {name: i for i, name in enumerate(investigated)}
    brief["tools"] = sorted(
        (t for t in brief.get("tools", []) if t.get("tool") in order), key=lambda t: order[t["tool"]]
    )
    return brief


def save_summary(path: str, summary: dict) -> None:
    """Update one run while preserving prior text and model provenance."""
    summaries = {}
    if os.path.exists(path):
        with open(path) as f:
            existing = json.load(f)
        if "summaries" in existing:
            summaries.update(existing["summaries"])
        elif existing.get("run_id"):
            summaries[existing["run_id"]] = existing
    summaries[summary["run_id"]] = summary
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as f:
        json.dump({"summaries": dict(sorted(summaries.items()))}, f, indent=2)
        f.write("\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-id", default=None, help="Target run (default: latest in analysis.json)")
    parser.add_argument("--model", default=os.environ.get("GEMINI_MODEL", MODEL_DEFAULT))
    parser.add_argument("--thinking-level", default=THINKING_LEVEL_DEFAULT, choices=["low", "medium", "high", "xhigh"])
    parser.add_argument("--analysis-json", default=ANALYSIS_PATH_DEFAULT)
    parser.add_argument("--out", default=OUT_PATH_DEFAULT)
    parser.add_argument("--matrix-json", default=MATRIX_PATH_DEFAULT)
    parser.add_argument("--known-issues", default=KNOWN_ISSUES_PATH_DEFAULT, help="Empty to ignore known issues")
    parser.add_argument("--server-context", default="",
                        help="What the Galaxy under test is (instances/<name>.yml brief_context)")
    parser.add_argument("--facts-only", action="store_true", help="Print the facts sent to the model and stop")
    parser.add_argument("--instruction-file", help="Use this system instruction instead of the built-in one")
    parser.add_argument("--no-save", action="store_true", help="Print the brief without writing --out")
    args = parser.parse_args()

    with open(args.analysis_json) as f:
        analysis = json.load(f)

    matrix = None
    if os.path.exists(args.matrix_json):
        with open(args.matrix_json) as f:
            matrix = json.load(f)

    facts = build_facts(analysis, args.run_id, matrix, load_known_issues(args.known_issues))
    if args.server_context:
        facts = {"server": args.server_context, **facts}
    if args.facts_only:
        print(json.dumps(facts, indent=1))
        return

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise SystemExit("GEMINI_API_KEY is not set")
    instruction = SYSTEM_INSTRUCTION
    if args.instruction_file:
        with open(args.instruction_file) as f:
            instruction = f.read()

    brief = call_gemini(facts, args.model, args.thinking_level, api_key, instruction)
    print(brief["overview"])
    for tool in brief["tools"]:
        print(f"\n== {tool['tool']} [{tool['assessment']}]: {tool['headline']}\n{tool['diagnosis']}\n-> {tool['next_step']}")
    print(f"\n(model={args.model}, thinking={args.thinking_level}, run_id={facts['run_id']})", file=sys.stderr)

    if args.no_save:
        return
    save_summary(
        args.out,
        {
            "run_id": facts["run_id"],
            "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "model": args.model,
            "thinking_level": args.thinking_level,
            "summary": brief["overview"],
            "tools": brief["tools"],
        },
    )
    print(f"Wrote {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
