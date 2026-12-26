from __future__ import annotations

import json
import urllib.error
import urllib.request

from ..base import Check, Context, Finding, Severity, Status

# Documented Dataplex/Knowledge Catalog REST resources (v1):
#   GET https://dataplex.googleapis.com/v1/{parent=projects/*/locations/*}/changeRequests
#   GET https://dataplex.googleapis.com/v1/{parent=projects/*/locations/*}/agentTasks
# Both are LOCATION-scoped, not context-set-scoped. The context set is matched
# client-side against the agent task payloads.
CHANGE_REQUEST_PATH = "/v1/projects/{project}/locations/{location}/changeRequests"
AGENT_TASKS_PATH = "/v1/projects/{project}/locations/{location}/agentTasks"

API = "https://dataplex.googleapis.com"

AUTH_STATUSES = (401, 403)
MISSING_STATUSES = (404, 405, 400)


def _token() -> str:
    import subprocess

    from ..base import which

    binary = which("gcloud")
    if not binary:
        raise RuntimeError("gcloud not found on PATH")
    proc = subprocess.run(
        [binary, "auth", "print-access-token"],
        capture_output=True, text=True, timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "could not mint access token")
    return proc.stdout.strip()


def _get(path: str, token: str) -> tuple[int, str]:
    url = f"{API}{path}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:
        return 0, f"{type(exc).__name__}: {exc}"


def _count(payload: str) -> tuple[int | None, list[str]]:
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return None, []
    if not isinstance(data, dict):
        return None, []
    items: list | None = None
    for key in ("changeRequests", "agentTasks", "enrichmentJobs", "enrichments", "items"):
        value = data.get(key)
        if isinstance(value, list):
            items = value
            break
    if items is not None:
        names = []
        for it in items:
            if isinstance(it, dict):
                names.append(str(it.get("name") or it.get("id") or ""))
        return len(items), names
    if "name" in data:
        return 1, [str(data["name"])]
    return None, list(data.keys())


def _finding(status: Status, title: str, detail: str, evidence: str = "",
             remediation: str = "", severity: Severity = Severity.MEDIUM) -> Finding:
    return Finding(
        check_id="enrichment_empty",
        status=status,
        title=title,
        detail=detail,
        evidence=evidence,
        remediation=remediation,
        severity=severity,
    )


def run(ctx: Context) -> list[Finding]:
    if not ctx.context_set:
        return [_finding(
            Status.SKIP,
            "No context set configured",
            "Pass --context-set NAME to enable the enrichment probe.",
            severity=Severity.LOW,
        )]

    try:
        token = _token()
    except Exception as exc:
        return [_finding(
            Status.SKIP,
            "Could not mint Dataplex access token",
            f"{type(exc).__name__}: {exc}",
            severity=Severity.LOW,
        )]

    location = ctx.context_set_location
    cr_path = CHANGE_REQUEST_PATH.format(project=ctx.project_id, location=location)
    at_path = AGENT_TASKS_PATH.format(project=ctx.project_id, location=location)

    cr_status, cr_body = _get(cr_path, token)
    at_status, at_body = _get(at_path, token)
    evidence = f"GET {cr_path} -> {cr_status}\nGET {at_path} -> {at_status}"

    # Auth errors are an IAM problem, never evidence about enrichment progress.
    if cr_status in AUTH_STATUSES or at_status in AUTH_STATUSES:
        blocked = [p for p, s in ((cr_path, cr_status), (at_path, at_status))
                   if s in AUTH_STATUSES]
        return [_finding(
            Status.WARN,
            "Enrichment probe blocked by IAM (HTTP 403/401)",
            (
                "The Dataplex API refused the probe with an authorization error. "
                "This says NOTHING about whether enrichment staged change requests; "
                "it means the verifier cannot read the surface at all."
            ),
            evidence=evidence,
            remediation=(
                "Grant the caller roles/dataplex.contentUser (plus "
                "roles/dataplex.catalogViewer on the project) and confirm "
                "`gcloud auth print-access-token` uses the right account. "
                f"Blocked: {', '.join(blocked)}"
            ),
            severity=Severity.MEDIUM,
        )]

    # Documented endpoints missing on this API build: cannot verify, never FAIL.
    if cr_status in MISSING_STATUSES:
        return [_finding(
            Status.WARN,
            "Change-request endpoint not present in this API build",
            (
                f"GET {cr_path} returned {cr_status}. The documented "
                "projects.locations.changeRequests collection is unavailable here, "
                "so enrichment progress cannot be verified from the CLI. "
                "This is NOT evidence that enrichment failed."
            ),
            evidence=evidence,
            remediation=(
                "Check the Dataplex REST reference for your API version, or read "
                "the enrichment job status directly in Knowledge Studio."
            ),
            severity=Severity.MEDIUM,
        )]

    if cr_status != 200:
        return [_finding(
            Status.SKIP,
            "Change-request probe failed",
            f"GET {cr_path} returned {cr_status or 'a transport error'}: "
            f"{cr_body[:200]}",
            evidence=evidence,
            severity=Severity.LOW,
        )]

    count, names = _count(cr_body)
    if count is None:
        return [_finding(
            Status.SKIP,
            "Change-request response unparseable",
            f"GET {cr_path} returned 200 but no list payload: {cr_body[:200]}",
            evidence=evidence,
            severity=Severity.LOW,
        )]

    if count > 0:
        return [_finding(
            Status.PASS,
            f"Enrichment staged {count} change request(s)",
            ", ".join(n for n in names if n)[:240] or "collection non-empty",
            evidence=f"{cr_path} -> 200 with {count} item(s)",
            severity=Severity.LOW,
        )]

    # count == 0: only a task staged for THIS context set turns that into a
    # silent-failure FAIL; location-wide zeros alone are not evidence.
    if at_status != 200:
        return [_finding(
            Status.WARN,
            "Zero change requests, task status unreadable - NOT verified",
            (
                f"The change-request collection is empty, but the agentTasks probe "
                f"returned {at_status or 'a transport error'}, so there is no "
                "evidence an enrichment task for this context set should have "
                "staged work. Not a pass and not a failure."
            ),
            evidence=evidence,
            remediation="Fix agentTasks access (see IAM roles) and re-run.",
            severity=Severity.MEDIUM,
        )]

    _, task_names = _count(at_body)
    # Task payloads embed the context set reference; match on names or raw body.
    mentions = any(ctx.context_set in n for n in task_names) or ctx.context_set in at_body
    if not mentions:
        return [_finding(
            Status.SKIP,
            f"No enrichment task found for context set {ctx.context_set}",
            (
                "agentTasks answered but no task references this context set, "
                "so an empty change-request collection is expected (nothing "
                "was supposed to stage work)."
            ),
            evidence=evidence,
            severity=Severity.LOW,
        )]

    return [_finding(
        Status.FAIL,
        "Enrichment task exists but staged ZERO change requests",
        (
            f"An agent task references context set {ctx.context_set} while the "
            "change-request collection is empty: the task reported progress but "
            "never staged any metadata work. Caveat: tasks with auto-publish "
            "write directly without change-request records - confirm the job "
            "status in Knowledge Studio before scoring."
        ),
        evidence=evidence,
        remediation=(
            "Do not report the enrichment as complete. Re-run the task from "
            "Knowledge Studio and confirm changeRequests > 0 (or job output) "
            "before scoring."
        ),
        severity=Severity.HIGH,
    )]


CHECK = Check(
    check_id="enrichment_empty",
    title="Semantic enrichment staged zero change requests",
    failure_mode=(
        "An enrichment task is reported as running while changeRequests stays empty. "
        "No error is raised, so Path A looks complete while zero semantic entries were written."
    ),
    run=run,
    tags=("dataplex", "enrichment", "knowledge-catalog", "false-complete"),
)
