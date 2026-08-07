"""Safe project-schema and agile-board administration tools.

These tools intentionally default to ``dry_run=True``.  Project fields,
bundles, and board columns are shared YouTrack configuration, so an MCP
caller must explicitly opt in to the write after inspecting the plan.
"""

from __future__ import annotations

import json
import re
from typing import Any

from yt_mcp.errors import UserInputError


_FIELD_SPECS = {
    "enum": ("enum[1]", "EnumProjectCustomField", "EnumBundleElement"),
    "state": ("state[1]", "StateProjectCustomField", "StateBundleElement"),
    "string": ("string", "SimpleProjectCustomField", None),
    "text": ("text", "SimpleProjectCustomField", None),
    "integer": ("integer", "SimpleProjectCustomField", None),
    "date": ("date", "SimpleProjectCustomField", None),
    "period": ("period", "PeriodProjectCustomField", None),
}
_FIELD_TYPE_ALIASES = {
    "enum[1]": "enum",
    "state[1]": "state",
    "enum": "enum",
    "state": "state",
}
_PROJECT_FIELDS = (
    "id,field(id,name,fieldType(id,presentation,valueType,isMultiValue)),"
    "bundle(id,name,values(id,name,archived,isResolved)),canBeEmpty,isPublic"
)
_PROTOTYPES = (
    "id,name,fieldType(id,presentation,valueType,isMultiValue),"
    "isAutoAttached,isDisplayedInIssueList,isPublic"
)
_BOARD_FIELDS = (
    "id,name,projects(id,shortName),"
    "columnSettings(field(id,name),"
    "columns(id,presentation,ordinal,isResolved,fieldValues(id,name,isResolved)))"
)
_BOARD_URL_RE = re.compile(r"/agiles/([\d-]+)")
_BOARD_ID_RE = re.compile(r"^\d+-\d+$")


def _name_key(value: str) -> str:
    """Normalize names for matching without changing the stored display name."""
    return (
        str(value or "")
        .strip()
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .casefold()
    )


def _parse_names(raw: str, argument: str) -> list[str]:
    """Accept a comma-separated string or a JSON array for MCP clients."""
    if not raw or not raw.strip():
        return []
    text = raw.strip()
    if text.startswith("["):
        try:
            values = json.loads(text)
        except json.JSONDecodeError as exc:
            raise UserInputError(f"{argument} must be a JSON array or comma-separated names.") from exc
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise UserInputError(f"{argument} must contain only strings.")
        names = [v.strip() for v in values]
    else:
        names = [v.strip() for v in text.split(",")]
    names = [v for v in names if v]
    if len({_name_key(v) for v in names}) != len(names):
        raise UserInputError(f"{argument} contains duplicate names.")
    return names


def _require_text(value: str, argument: str) -> str:
    value = (value or "").strip()
    if not value:
        raise UserInputError(f"{argument} is required.")
    return value


def _field_spec(field_type: str) -> tuple[str, str, str | None, str]:
    key = (field_type or "").strip().casefold()
    key = _FIELD_TYPE_ALIASES.get(key, key)
    if key not in _FIELD_SPECS:
        choices = ", ".join(sorted(_FIELD_SPECS))
        raise UserInputError(f"Unsupported field_type '{field_type}'. Use one of: {choices}.")
    api_id, project_type, bundle_type = _FIELD_SPECS[key]
    return api_id, project_type, bundle_type, key


def _field_category(field: dict[str, Any]) -> str:
    field_info = field.get("field") or field
    type_info = field_info.get("fieldType") or {}
    type_id = str(type_info.get("id") or type_info.get("presentation") or "").casefold()
    if type_id.startswith("state") or "stateprojectcustomfield" in str(field.get("$type", "")).casefold():
        return "state"
    if type_id.startswith("enum") or "enumprojectcustomfield" in str(field.get("$type", "")).casefold():
        return "enum"
    return _FIELD_TYPE_ALIASES.get(type_id, type_id)


def _field_name(field: dict[str, Any]) -> str:
    return str((field.get("field") or field).get("name") or "")


def _value_map(field: dict[str, Any]) -> dict[str, dict[str, Any]]:
    values = ((field.get("bundle") or {}).get("values") or [])
    return {_name_key(str(v.get("name", ""))): v for v in values if v.get("name")}


def _json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


async def _project_id(client, project: str) -> str:
    project_id = await client.resolve_project_id(project)
    if not project_id:
        raise UserInputError(f"Project '{project}' not found.")
    return project_id


async def _project_fields(client, project_id: str) -> list[dict[str, Any]]:
    return await client.get(
        f"/api/admin/projects/{project_id}/customFields",
        params={"fields": _PROJECT_FIELDS, "$top": "500"},
    )


async def _find_project_field(client, project_id: str, name: str) -> dict[str, Any] | None:
    wanted = name.casefold()
    for field in await _project_fields(client, project_id):
        if _field_name(field).casefold() == wanted:
            return field
    return None


async def _find_prototype(client, name: str, api_type: str) -> dict[str, Any] | None:
    prototypes = await client.get(
        "/api/admin/customFieldSettings/customFields",
        params={"fields": _PROTOTYPES, "$top": "500"},
    )
    wanted = name.casefold()
    for prototype in prototypes:
        if str(prototype.get("name", "")).casefold() != wanted:
            continue
        type_info = prototype.get("fieldType") or {}
        current_type = type_info.get("id") or type_info.get("presentation")
        if current_type == api_type:
            return prototype
        raise UserInputError(
            f"Custom field prototype '{name}' already exists with type '{current_type}', "
            f"not '{api_type}'."
        )
    return None


def _bundle_value_type(field: dict[str, Any]) -> str:
    category = _field_category(field)
    if category == "state":
        return "StateBundleElement"
    if category == "enum":
        return "EnumBundleElement"
    raise UserInputError(
        f"Field '{_field_name(field)}' does not have an enum/state bundle."
    )


async def _update_bundle(
    client,
    project_id: str,
    field: dict[str, Any],
    add_values: list[str],
    resolved_values: list[str],
    dry_run: bool,
) -> dict[str, Any]:
    field_id = field.get("id")
    if not field_id:
        raise UserInputError(f"Field '{_field_name(field)}' has no project field ID.")
    value_type = _bundle_value_type(field)
    current = _value_map(field)
    requested = {_name_key(name): name for name in add_values}
    resolved = {_name_key(name): name for name in resolved_values}
    missing_resolved = [name for key, name in resolved.items() if key not in current and key not in requested]
    if missing_resolved:
        raise UserInputError(
            f"Cannot mark unknown values resolved in '{_field_name(field)}': "
            + ", ".join(missing_resolved)
        )

    to_add = [name for key, name in requested.items() if key not in current]
    operations: list[dict[str, Any]] = []
    for name in to_add:
        body: dict[str, Any] = {"name": name, "$type": value_type}
        if value_type == "StateBundleElement" and _name_key(name) in resolved:
            body["isResolved"] = True
        operations.append({
            "action": "add_value",
            "name": name,
            "path": f"/api/admin/projects/{project_id}/customFields/{field_id}/bundle/values",
            "body": body,
        })

    # YouTrack exposes isResolved on a state value, not as a board-column
    # setting. Existing state values are updated through the documented
    # state-bundle value endpoint.
    bundle_id = (field.get("bundle") or {}).get("id")
    if value_type == "StateBundleElement":
        if resolved and not bundle_id:
            raise UserInputError(
                f"State field '{_field_name(field)}' has no bundle ID; cannot update resolved flags."
            )
        for key, name in resolved.items():
            existing = current.get(key)
            if existing and existing.get("isResolved") is not True:
                operations.append({
                    "action": "mark_resolved",
                    "name": name,
                    "path": f"/api/admin/customFieldSettings/bundles/state/{bundle_id}/values/{existing.get('id')}",
                    "body": {"isResolved": True},
                })
    elif resolved:
        raise UserInputError("resolved_values is supported only for state fields.")

    if not dry_run:
        for operation in operations:
            await client.post(operation["path"], json=operation["body"])
    return {
        "field": _field_name(field),
        "dry_run": dry_run,
        "added": to_add,
        "resolved": list(resolved.values()),
        "operations": operations,
    }


async def _get_board(client, board_name: str) -> dict[str, Any]:
    url_match = _BOARD_URL_RE.search(board_name)
    board_id = url_match.group(1) if url_match else None
    if not board_id and _BOARD_ID_RE.match(board_name.strip()):
        board_id = board_name.strip()
    if board_id:
        try:
            return await client.get(f"/api/agiles/{board_id}", params={"fields": _BOARD_FIELDS})
        except ValueError as exc:
            raise UserInputError(f"Agile board '{board_name}' not found.") from exc

    boards = await client.get("/api/agiles", params={"fields": _BOARD_FIELDS, "$top": "500"})
    matches = [b for b in boards if board_name.casefold() in str(b.get("name", "")).casefold()]
    if not matches:
        raise UserInputError(f"Agile board '{board_name}' not found.")
    if len(matches) > 1:
        names = ", ".join(str(b.get("name", "?")) for b in matches)
        raise UserInputError(f"Multiple agile boards match '{board_name}': {names}.")
    return matches[0]


def _board_column_value_ids(board: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    for column in ((board.get("columnSettings") or {}).get("columns") or []):
        for value in column.get("fieldValues") or []:
            if value.get("name") and value.get("id"):
                result[str(value["name"]).casefold()] = str(value["id"])
    return result


def _ordered_columns(columns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return board columns in their persisted ordinal order.

    YouTrack does not guarantee collection order in every response. Missing
    ordinals remain stable at the end in their original response order.
    """
    indexed = list(enumerate(columns))

    def sort_key(item: tuple[int, dict[str, Any]]) -> tuple[int, float, int]:
        index, column = item
        ordinal = column.get("ordinal")
        try:
            return (0, float(ordinal), index)
        except (TypeError, ValueError):
            return (1, 0.0, index)

    return [column for _, column in sorted(indexed, key=sort_key)]


def register(mcp, resolver):
    @mcp.tool()
    async def create_project_field(
        project: str,
        field_name: str,
        field_type: str = "enum",
        values: str = "",
        resolved_values: str = "",
        required: bool | None = None,
        default_value: str = "",
        is_public: bool = True,
        dry_run: bool = True,
        instance: str = "",
    ) -> str:
        """Create and attach a YouTrack custom field, optionally with bundle values.

        ``values`` and ``resolved_values`` accept comma-separated names or a
        JSON string array. The operation is idempotent and defaults to a plan;
        pass ``dry_run=false`` to apply it. Existing fields are never deleted
        or replaced.
        """
        project = _require_text(project, "project")
        field_name = _require_text(field_name, "field_name")
        api_type, project_type, bundle_type, category = _field_spec(field_type)
        value_names = _parse_names(values, "values")
        resolved_names = _parse_names(resolved_values, "resolved_values")
        if category not in {"enum", "state"} and (value_names or resolved_names or default_value.strip()):
            raise UserInputError("values, resolved_values, and default_value require enum or state fields.")
        if resolved_names and category != "state":
            raise UserInputError("resolved_values requires field_type='state'.")
        if default_value.strip() and category not in {"enum", "state"}:
            raise UserInputError("default_value currently requires an enum or state field.")
        if default_value.strip() and _name_key(default_value) not in {_name_key(v) for v in value_names}:
            value_names.append(default_value.strip())

        client = resolver.resolve(instance)
        project_id = await _project_id(client, project)
        existing = await _find_project_field(client, project_id, field_name)
        plan: dict[str, Any] = {
            "tool": "create_project_field",
            "project": project,
            "project_id": project_id,
            "field_name": field_name,
            "field_type": api_type,
            "dry_run": dry_run,
            "actions": [],
            "warnings": [],
        }

        if existing:
            if _field_category(existing) != category:
                raise UserInputError(
                    f"Project field '{field_name}' already exists as {_field_category(existing)}, "
                    f"not {category}."
                )
            plan["project_field_id"] = existing.get("id")
            plan["actions"].append("field_already_attached")
            if value_names or resolved_names:
                plan["bundle"] = await _update_bundle(
                    client, project_id, existing, value_names, resolved_names, dry_run
                )
            if required is not None or not is_public:
                settings = {}
                if required is not None:
                    settings["canBeEmpty"] = not required
                settings["isPublic"] = is_public
                plan["actions"].append({
                    "action": "update_project_field_settings",
                    "path": f"/api/admin/projects/{project_id}/customFields/{existing.get('id')}",
                    "body": settings,
                })
                if not dry_run:
                    await client.post(
                        f"/api/admin/projects/{project_id}/customFields/{existing.get('id')}",
                        json=settings,
                    )
            if default_value.strip():
                plan["warnings"].append(
                    "default_value was not changed because the existing prototype may be shared by other projects."
                )
        else:
            prototype = await _find_prototype(client, field_name, api_type)
            if prototype:
                prototype_id = prototype.get("id")
                plan["prototype_id"] = prototype_id
                plan["actions"].append("reuse_existing_prototype")
                if default_value.strip():
                    plan["warnings"].append(
                        "default_value was not changed because the existing prototype may be shared by other projects."
                    )
            else:
                prototype_id = None
                body = {
                    "fieldType": {"id": api_type},
                    "name": field_name,
                    "isDisplayedInIssueList": True,
                    "isAutoAttached": False,
                    "isPublic": is_public,
                }
                plan["actions"].append({
                    "action": "create_prototype",
                    "path": "/api/admin/customFieldSettings/customFields",
                    "body": body,
                })
                if not dry_run:
                    created = await client.post(
                        "/api/admin/customFieldSettings/customFields",
                        json=body,
                    )
                    prototype_id = created.get("id")
                    if not prototype_id:
                        raise UserInputError("YouTrack created the prototype without returning its ID.")
                    if default_value.strip():
                        await client.post(
                            f"/api/admin/customFieldSettings/customFields/{prototype_id}/fieldDefaults",
                            json={
                                "canBeEmpty": required is not True,
                                "defaultValues": [{"name": default_value.strip(), "$type": bundle_type}],
                            },
                        )
                elif default_value.strip():
                    plan["actions"].append({
                        "action": "configure_prototype_defaults",
                        "path": "/api/admin/customFieldSettings/customFields/{prototype_id}/fieldDefaults",
                        "body": {
                            "canBeEmpty": required is not True,
                            "defaultValues": [{"name": default_value.strip(), "$type": bundle_type}],
                        },
                    })

            attach_body = {"field": {"id": prototype_id, "$type": "CustomField"}, "$type": project_type}
            plan["actions"].append({
                "action": "attach_to_project",
                "path": f"/api/admin/projects/{project_id}/customFields",
                "body": attach_body,
            })
            if dry_run:
                plan["prototype_id"] = prototype_id
                plan["project_field_id"] = None
            else:
                attached = await client.post(
                    f"/api/admin/projects/{project_id}/customFields?fields={_PROJECT_FIELDS}",
                    json=attach_body,
                )
                project_field_id = attached.get("id")
                if not project_field_id:
                    refreshed = await _find_project_field(client, project_id, field_name)
                    project_field_id = refreshed.get("id") if refreshed else None
                if not project_field_id:
                    raise UserInputError("YouTrack attached the field without returning its project field ID.")
                plan["project_field_id"] = project_field_id
                refreshed = await _find_project_field(client, project_id, field_name)
                if not refreshed:
                    raise UserInputError(f"Attached field '{field_name}' could not be verified.")
                if value_names or resolved_names:
                    plan["bundle"] = await _update_bundle(
                        client, project_id, refreshed, value_names, resolved_names, False
                    )
                if required is not None or not is_public:
                    settings = {"isPublic": is_public}
                    if required is not None:
                        settings["canBeEmpty"] = not required
                    await client.post(
                        f"/api/admin/projects/{project_id}/customFields/{project_field_id}",
                        json=settings,
                    )

        if not dry_run:
            verified = await _find_project_field(client, project_id, field_name)
            plan["verified"] = {
                "exists": bool(verified),
                "project_field_id": verified.get("id") if verified else None,
                "values": sorted(_value_map(verified)) if verified else [],
            }
        return _json(plan)

    @mcp.tool()
    async def update_project_field_bundle(
        project: str,
        field_name: str,
        add_values: str = "",
        resolved_values: str = "",
        dry_run: bool = True,
        instance: str = "",
    ) -> str:
        """Add enum/state values and mark existing state values resolved.

        Values are never deleted or archived by this tool. Use
        ``dry_run=false`` only after reviewing the returned operation plan.
        """
        project = _require_text(project, "project")
        field_name = _require_text(field_name, "field_name")
        add_names = _parse_names(add_values, "add_values")
        resolved_names = _parse_names(resolved_values, "resolved_values")
        client = resolver.resolve(instance)
        project_id = await _project_id(client, project)
        field = await _find_project_field(client, project_id, field_name)
        if not field:
            raise UserInputError(f"Project field '{field_name}' not found in project '{project}'.")
        result = await _update_bundle(client, project_id, field, add_names, resolved_names, dry_run)
        result.update({"tool": "update_project_field_bundle", "project": project, "project_id": project_id})
        if not dry_run:
            verified = await _find_project_field(client, project_id, field_name)
            result["verified_values"] = sorted(_value_map(verified)) if verified else []
            result["verified"] = bool(verified)
        return _json(result)

    @mcp.tool()
    async def update_agile_board(
        board_name: str,
        columns: str,
        column_field: str = "",
        hidden_states: str = "",
        dry_run: bool = True,
        instance: str = "",
    ) -> str:
        """Set an agile board's ordered columns using existing field-value IDs.

        ``columns`` is an ordered comma-separated list or JSON string array.
        ``hidden_states`` documents valid terminal states that should remain
        out of the visible columns; they are validated but not deleted.
        """
        board_name = _require_text(board_name, "board_name")
        column_names = _parse_names(columns, "columns")
        if not column_names:
            raise UserInputError("columns must contain at least one column name.")
        hidden_names = _parse_names(hidden_states, "hidden_states")
        overlap = {_name_key(n) for n in column_names} & {_name_key(n) for n in hidden_names}
        if overlap:
            raise UserInputError("hidden_states cannot also be visible board columns.")
        client = resolver.resolve(instance, board_name)
        board = await _get_board(client, board_name)
        board_id = board.get("id")
        if not board_id:
            raise UserInputError(f"Agile board '{board_name}' has no ID.")
        settings = board.get("columnSettings") or {}
        current_field = (settings.get("field") or {}).get("name") or ""
        requested_field = column_field.strip() or current_field
        if not requested_field:
            raise UserInputError(f"Agile board '{board_name}' has no column field.")
        if column_field.strip() and current_field and column_field.casefold() != current_field.casefold():
            raise UserInputError(
                f"Board '{board.get('name', board_name)}' currently uses column field '{current_field}', "
                f"not '{column_field}'. Change the board field separately before changing its columns."
            )

        projects = board.get("projects") or []
        if not projects:
            raise UserInputError(f"Agile board '{board_name}' has no associated project.")
        project = projects[0].get("shortName") or ""
        project_id = await _project_id(client, project)
        field = await _find_project_field(client, project_id, requested_field)
        if not field:
            raise UserInputError(f"Column field '{requested_field}' not found in project '{project}'.")
        if _field_category(field) not in {"enum", "state"}:
            raise UserInputError(f"Column field '{requested_field}' is not an enum/state field.")
        values = _value_map(field)
        unknown = [name for name in column_names + hidden_names if _name_key(name) not in values]
        if unknown:
            raise UserInputError(
                f"Unknown values for column field '{requested_field}': " + ", ".join(unknown)
            )

        existing_columns = _ordered_columns(settings.get("columns") or [])
        if len(column_names) < len(existing_columns):
            existing_names = [
                str(column.get("presentation") or "?")
                for column in existing_columns
            ]
            raise UserInputError(
                "YouTrack may delete omitted board columns, but referenced columns cannot be deleted. "
                f"Requested {len(column_names)} columns while the board has {len(existing_columns)} "
                f"({', '.join(existing_names)}). Preserve or reuse every existing column."
            )

        # YouTrack treats omitted columns as deletions. Some columns are
        # referenced by sprints/cards and cannot be deleted. Match exact
        # names first, then reuse every remaining existing column for an
        # unmatched requested value. Only values beyond the current column
        # count are sent as genuinely new columns.
        assignments: list[tuple[dict[str, Any] | None, dict[str, Any] | None]] = []
        used_columns: set[str] = set()
        for name in column_names:
            key = _name_key(name)
            exact = next(
                (
                    column for column in existing_columns
                    if str(column.get("id", "")) not in used_columns
                    and any(_name_key(str(v.get("name", ""))) == key for v in column.get("fieldValues") or [])
                ),
                None,
            )
            if exact:
                used_columns.add(str(exact.get("id", "")))
            assignments.append((exact, None))

        remaining = [
            column for column in existing_columns
            if str(column.get("id", "")) not in used_columns
        ]
        for index, (existing, _) in enumerate(assignments):
            if existing is None and remaining:
                replacement = remaining.pop(0)
                used_columns.add(str(replacement.get("id", "")))
                assignments[index] = (replacement, replacement)

        plan_columns: list[dict[str, Any]] = []
        reused_columns: list[dict[str, str]] = []
        created_columns: list[str] = []
        for ordinal, (name, assignment) in enumerate(zip(column_names, assignments)):
            key = _name_key(name)
            existing, replacement = assignment
            board_value = next(
                (
                    value for value in (existing.get("fieldValues") or [])
                    if _name_key(str(value.get("name", ""))) == key
                ),
                None,
            ) if existing else None
            # AgileColumnFieldValue IDs are board-local IDs. They are not the
            # same IDs as the project's bundle values, even when they refer
            # to the same named Stage value. Reusing a project bundle ID here
            # makes YouTrack return 400 "Invalid entity type". For a value
            # that is not yet a board column, send its name and let YouTrack
            # create the board-local field-value reference.
            canonical_name = str((values.get(key) or {}).get("name") or name)
            field_value: dict[str, Any] = {
                "$type": "AgileColumnFieldValue",
                "id": board_value["id"],
            } if board_value and board_value.get("id") else {
                "$type": "AgileColumnFieldValue",
                "name": canonical_name,
            }
            column_body: dict[str, Any] = {
                "$type": "AgileColumn",
                "ordinal": ordinal,
                "fieldValues": [field_value],
            }
            if existing and existing.get("id"):
                column_body["id"] = existing["id"]
                if replacement:
                    reused_columns.append({
                        "column_id": str(existing["id"]),
                        "from": str(existing.get("presentation") or ""),
                        "to": name,
                    })
            else:
                created_columns.append(name)
            plan_columns.append(column_body)

        body = {
            "columnSettings": {
                "$type": "ColumnSettings",
                "columns": plan_columns,
            }
        }
        result: dict[str, Any] = {
            "tool": "update_agile_board",
            "board": board.get("name", board_name),
            "board_id": board_id,
            "project": project,
            "column_field": requested_field,
            "columns": column_names,
            "hidden_states": hidden_names,
            "reused_columns": reused_columns,
            "created_columns": created_columns,
            "dry_run": dry_run,
            "request": {"path": f"/api/agiles/{board_id}", "body": body},
        }
        if not dry_run:
            await client.post(f"/api/agiles/{board_id}?fields={_BOARD_FIELDS}", json=body)
            verified = await client.get(f"/api/agiles/{board_id}", params={"fields": _BOARD_FIELDS})
            verified_settings = verified.get("columnSettings") or {}
            verified_columns = _ordered_columns(verified_settings.get("columns") or [])
            verified_names = [
                str(c.get("presentation", ""))
                for c in verified_columns
            ]
            result["verified_columns"] = verified_names
            result["verified"] = [_name_key(n) for n in verified_names] == [_name_key(n) for n in column_names]
            if not result["verified"]:
                raise UserInputError(
                    "YouTrack returned a board configuration that does not match the requested column order."
                )
        return _json(result)
