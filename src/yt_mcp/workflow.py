"""Project-aware YouTrack workflow metadata and status accessors.

YouTrack stores a project's workflow/status field as a custom field.  The
field is commonly named ``State``, but it is not a server-wide invariant (for
example AIC uses ``Stage``).  This module is deliberately independent from
tool registration so every tool can use the same resolution and fallback
rules.

Metadata discovery is authoritative. Discovery is cached per client/project
for a bounded TTL and never logs issue contents or credentials. A failed
discovery returns a diagnostic and uses the compatibility ``State`` fallback.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any

_logger = logging.getLogger("yt_mcp")
_PROJECT_RE = re.compile(r"(?:^|\s)project\s*:\s*\{?([A-Za-z][A-Za-z0-9_-]*)", re.I)


def project_from_issue_id(issue_id: str) -> str:
    """Return a project short name from a readable issue ID."""
    return (issue_id or "").strip().rsplit("-", 1)[0]


def project_from_query(query: str) -> str:
    match = _PROJECT_RE.search(query or "")
    return match.group(1) if match else ""


@dataclass(frozen=True)
class WorkflowDescriptor:
    project: str
    project_id: str = ""
    status_field: str = "State"
    status_field_id: str = ""
    values: tuple[tuple[str, str], ...] = ()
    resolved_values: tuple[str, ...] = ()
    source: str = "fallback"
    diagnostic: str = ""

    @property
    def value_names(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.values)

    def status_clause(self, values: list[str] | tuple[str, ...]) -> str:
        """Build a YouTrack comma-list query for this workflow field."""
        clean = [str(v).strip() for v in values if str(v).strip()]
        return f"{self.status_field}: " + ", ".join(f"{{{v}}}" for v in clean) if clean else ""


@dataclass
class _CacheEntry:
    expires_at: float
    descriptor: WorkflowDescriptor


_CACHE: dict[tuple[int, str], _CacheEntry] = {}


def _ttl_seconds() -> float:
    try:
        return max(1.0, min(float(os.environ.get("YOUTRACK_WORKFLOW_CACHE_TTL", "300")), 3600.0))
    except ValueError:
        return 300.0


def invalidate_workflow_cache(project: str = "", client: object | None = None) -> None:
    """Invalidate one project or all cached workflow metadata."""
    if not project and client is None:
        _CACHE.clear()
        return
    client_key = id(client) if client is not None else None
    project_key = (project or "").lower()
    for key in list(_CACHE):
        if (client_key is None or key[0] == client_key) and (not project_key or key[1] == project_key):
            _CACHE.pop(key, None)


def status_value(issue: dict, status_field: str = "State") -> str:
    """Read a workflow value from an issue, preserving ``state`` semantics."""
    # Prefer the explicitly resolved custom field. Some YouTrack selectors
    # expose an unrelated top-level ``state`` key (or a stale compatibility
    # projection), which must never override Stage/Status/State.
    for cf in issue.get("customFields", []) or []:
        if str(cf.get("name", "")).casefold() != status_field.casefold():
            continue
        value = cf.get("value")
        if isinstance(value, dict):
            return str(value.get("name") or value.get("presentation") or value.get("text") or "")
        if isinstance(value, list):
            return ", ".join(str(v.get("name") or v.get("presentation") or "") for v in value if isinstance(v, dict))
        return str(value or "")
    # If the caller did not provide a project descriptor, recognize the
    # standard state-type field names directly from the server response.
    # Never fall back to an arbitrary enum such as Priority.
    if status_field.casefold() == "state":
        for candidate in ("Stage", "Status", "State"):
            for cf in issue.get("customFields", []) or []:
                if str(cf.get("name", "")).casefold() == candidate.casefold():
                    value = cf.get("value")
                    if isinstance(value, dict):
                        return str(value.get("name") or value.get("presentation") or value.get("text") or "")
                    if isinstance(value, str):
                        return value
                    break
    top = issue.get("state")
    if isinstance(top, dict) and top.get("name"):
        return str(top["name"])
    # Compatibility for callers receiving a project configured as Stage but
    # an older selector that only returned a top-level status field.
    for key in ("status", "stage"):
        value = issue.get(key)
        if isinstance(value, dict) and value.get("name"):
            return str(value["name"])
        if isinstance(value, str) and value:
            return value
    return "Unknown"


def is_resolved(issue: dict, descriptor: WorkflowDescriptor) -> bool:
    value = status_value(issue, descriptor.status_field)
    return bool(value and descriptor.resolved_values and value.casefold() in {v.casefold() for v in descriptor.resolved_values})


async def describe_workflow(client: Any, project: str, *, force: bool = False) -> WorkflowDescriptor:
    """Resolve workflow metadata from YouTrack project metadata."""
    project = (project or "").strip()
    key = (id(client), project.lower())
    now = time.monotonic()
    if not force and (entry := _CACHE.get(key)) and entry.expires_at > now:
        return entry.descriptor

    metadata_resolved: list[str] = []
    project_id = ""
    metadata: list[dict] = []
    diagnostic = ""
    try:
        project_id = await client.resolve_project_id(project) or ""
        if project_id:
            metadata = await client.get(
                f"/api/admin/projects/{project_id}/customFields",
                params={
                    "fields": "field(id,name,fieldType(id,presentation)),bundle(values(id,name,archived,isResolved))",
                    "$top": "500",
                },
            ) or []
    except Exception as exc:  # metadata is advisory; issue reads still work
        diagnostic = f"workflow metadata unavailable: {type(exc).__name__}"

    status_field = ""
    status_field_id = ""
    values: list[tuple[str, str]] = []
    state_candidate: tuple[str, str, list[tuple[str, str]], list[str]] | None = None
    named_candidates: list[tuple[str, str, list[tuple[str, str]], list[str]]] = []
    for item in metadata:
        field = item.get("field") or {}
        name = str(field.get("name") or "").strip()
        field_type = str((field.get("fieldType") or {}).get("id") or "").lower()
        bundle_values = (item.get("bundle") or {}).get("values") or []
        if not name:
            continue
        field_values = [
            (str(v.get("name")), str(v.get("id") or ""))
            for v in bundle_values
            if isinstance(v, dict) and v.get("name") and not v.get("archived")
        ]
        resolved = [
            str(v.get("name"))
            for v in bundle_values
            if isinstance(v, dict)
            and v.get("name")
            and not v.get("archived")
            and v.get("isResolved") is True
        ]
        candidate = (name, str(field.get("id") or ""), field_values, resolved)
        if name.casefold() in {"state", "status", "stage"}:
            named_candidates.append(candidate)
        elif state_candidate is None and "state" in field_type:
            # A true State field may have a custom display name. Do not use
            # generic enum fields here: Priority, Severity, Type, etc. are
            # all enums but are not workflow fields.
            state_candidate = candidate

    candidate = (named_candidates[0] if named_candidates else state_candidate)
    if candidate:
        status_field, status_field_id, values, metadata_resolved = candidate

    if not status_field:
        status_field = "State"
        diagnostic = diagnostic or "status field not found in project metadata; using State compatibility fallback"
    resolved_values = tuple(metadata_resolved)
    if not resolved_values:
        diagnostic = diagnostic or "resolved values unavailable from project metadata; no resolved value was assumed"

    descriptor = WorkflowDescriptor(
        project=project,
        project_id=project_id,
        status_field=status_field,
        status_field_id=status_field_id,
        values=tuple(values),
        resolved_values=resolved_values,
        source="metadata" if values or status_field_id else "fallback",
        diagnostic=diagnostic,
    )
    _CACHE[key] = _CacheEntry(now + _ttl_seconds(), descriptor)
    return descriptor
