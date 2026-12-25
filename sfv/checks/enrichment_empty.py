from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

from ..base import Check, Context, Finding, Severity, Status

CHANGE_REQUEST_PATHS = (
    "/v1/{parent}/changeRequests",
    "/v1/{parent}:listChangeRequests",
    "/v1/{parent}/enrichmentJobs",
    "/v1/{parent}/enrichments",
    "/v1/{parent}:listEnrichmentJobs",
)

ROOT_PATHS = (
    "/v1/{root}/contextSets/{cs}",
    "/v1/{root}/contextSets/{cs}/enrichment",
    "/v1/{root}/contextSets/{cs}:get",
)

API = "https://dataplex.googleapis.com"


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
    items = data.get("changeRequests") or data.get("enrichmentJobs") or data.get("enrichments") or data.get("items")
    if isinstance(items, list):
        names = []
        for it in items:
            if isinstance(it, dict):
                names.append(str(it.get("name") or it.get("id") or ""))
        return len(items), names
    if "name" in data:
        return 1, [str(data["name"])]
    return None, list(data.keys())


def run(ctx: Context) -> list[Finding]:
    if not ctx.context_set:
        return [Finding(
            check_id="enrichment_empty",
            status=Status.SKIP,
            title="No context set configured",
            detail="Pass --context-set NAME to enable the enrichment probe.",
            severity=Severity.LOW,
        )]

    try:
        token = _token()
    except Exception as exc:
        return [Finding(
            check_id="enrichment_empty",
            status=Status.SKIP,
            title="Could not mint Dataplex access token",
            detail=f"{type(exc).__name__}: {exc}",
            severity=Severity.LOW,
        )]

    root = f"projects/{ctx.project_id}/locations/{ctx.context_set_location}"
    parent = f"{root}/contextSets/{ctx.context_set}"
    quoted_parent = urllib.parse.quote(parent, safe="/")

    root_status, root_body = 0, ""
    for tpl in ROOT_PATHS:
        status, body = _get(tpl.format(root=root, cs=ctx.context_set), token)
        if status == 200:
            root_status, root_body = status, body
            break
        if status not in (404, 400):
            root_status, root_body = status, body

    if root_status == 404:
        return [Finding(
            check_id="enrichment_empty",
            status=Status.SKIP,
            title=f"Context set {ctx.context_set} not found",
            detail=f"Dataplex returned 404 for {parent}.",
            severity=Severity.MEDIUM,
        )]

    probed: list[str] = []
    successes: list[tuple[str, int, list[str]]] = []
    not_found: list[str] = []
    other_errors: list[str] = []

    for tpl in CHANGE_REQUEST_PATHS:
        path = tpl.format(parent=quoted_parent)
        status, body = _get(path, token)
        probed.append(f"{path} -> {status}")
        if status == 200:
            count, names = _count(body)
            successes.append((path, count if count is not None else -1, names))
        elif status in (404, 405, 400):
            not_found.append(f"{path} -> {status}")
        else:
            other_errors.append(f"{path} -> {status} {body[:160]}")

    evidence = "\n".join(probed)

    if not successes:
        detail = (
            "No enrichment/change-request endpoint responded. Dataplex exposes the context "
            "set but not the enrichment job surface on this path, so a task that appears "
            "'running' in the console cannot be verified programmatically."
        )
        findings = [Finding(
            check_id="enrichment_empty",
            status=Status.FAIL,
            title="Enrichment progress is unverifiable (0 change-request endpoints)",
            detail=detail,
            evidence=evidence,
            remediation=(
                "Open Knowledge Studio and read the enrichment job status directly; "
                "do not treat 'job created' as 'entries enriched'. Re-run this check "
                "if a change-request endpoint becomes available."
            ),
            severity=Severity.HIGH,
        )]
        if root_status == 200:
            findings.append(Finding(
                check_id="enrichment_empty",
                status=Status.PASS,
                title="Context set itself is reachable",
                detail=f"GET {parent} -> 200. The object exists; only the enrichment surface is missing.",
                evidence=(root_body or "")[:240],
                severity=Severity.LOW,
            ))
        return findings

    findings = []
    for path, count, names in successes:
        if count == 0:
            findings.append(Finding(
                check_id="enrichment_empty",
                status=Status.FAIL,
                title="Enrichment endpoint returned ZERO change requests",
                detail=(
                    "The context set exists and the enrichment surface answers, but the "
                    "change-request collection is empty. The enrichment task never staged "
                    "any work - semantic entries were never written."
                ),
                evidence=f"{path} -> 200 with 0 items",
                remediation=(
                    "Do not report Path A as complete. Re-run the enrichment from Knowledge "
                    "Studio and confirm changeRequests > 0 before scoring."
                ),
                severity=Severity.HIGH,
            ))
        else:
            findings.append(Finding(
                check_id="enrichment_empty",
                status=Status.PASS,
                title=f"Enrichment staged {count} change request(s)",
                detail=", ".join(n for n in names if n)[:240] or "collection non-empty",
                evidence=path,
                severity=Severity.LOW,
            ))
    if other_errors:
        findings.append(Finding(
            check_id="enrichment_empty",
            status=Status.WARN,
            title="Some enrichment endpoints errored",
            detail="; ".join(other_errors)[:400],
            evidence=evidence,
            severity=Severity.MEDIUM,
        ))
    return findings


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
