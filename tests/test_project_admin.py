import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp.server.fastmcp import FastMCP

from yt_mcp.errors import UserInputError
from yt_mcp.tools import project_admin


def _setup(get_side_effect):
    client = MagicMock()
    client.get = AsyncMock(side_effect=get_side_effect)
    client.post = AsyncMock(return_value={})
    client.resolve_project_id = AsyncMock(return_value="0-2")
    resolver = MagicMock()
    resolver.resolve.return_value = client
    mcp = FastMCP("test")
    project_admin.register(mcp, resolver)
    return client, mcp._tool_manager._tools


def _state_field():
    return {
        "id": "82-3",
        "$type": "StateProjectCustomField",
        "field": {
            "id": "58-3",
            "name": "Stage",
            "fieldType": {"id": "state[1]"},
        },
        "bundle": {
            "id": "68-3",
            "values": [
                {"id": "69-1", "name": "Backlog", "isResolved": False},
                {"id": "69-3", "name": "Ready", "isResolved": False},
                {"id": "69-2", "name": "Done", "isResolved": False},
                {"id": "69-4", "name": "Won't Do", "isResolved": True},
                {"id": "69-5", "name": "Duplicate", "isResolved": True},
            ],
        },
    }


class TestProjectAdminTools:
    async def test_create_field_dry_run_never_posts(self):
        client, tools = _setup([[], []])

        result = json.loads(await tools["create_project_field"].fn(
            project="AIC",
            field_name="Component",
            field_type="enum",
            values="Backend,Frontend",
            dry_run=True,
        ))

        assert result["dry_run"] is True
        assert any(a["action"] == "create_prototype" for a in result["actions"])
        assert any(a["action"] == "attach_to_project" for a in result["actions"])
        client.post.assert_not_awaited()

    async def test_bundle_plan_uses_state_value_endpoint_and_ids(self):
        client, tools = _setup([[_state_field()]])

        result = json.loads(await tools["update_project_field_bundle"].fn(
            project="AIC",
            field_name="Stage",
            add_values="Review",
            resolved_values="Done",
            dry_run=True,
        ))

        assert result["added"] == ["Review"]
        assert len(result["operations"]) == 2
        add = result["operations"][0]
        resolved = result["operations"][1]
        assert add["body"] == {
            "name": "Review",
            "$type": "StateBundleElement",
        }
        assert resolved["path"].endswith("/bundles/state/68-3/values/69-2")
        assert resolved["body"] == {"isResolved": True}
        client.post.assert_not_awaited()

    async def test_board_plan_reuses_existing_column_ids_and_hides_terminal_states(self):
        board = {
            "id": "108-4",
            "name": "AIC Board",
            "projects": [{"id": "0-2", "shortName": "AIC"}],
            "columnSettings": {
                "field": {"id": "58-3", "name": "Stage"},
                "columns": [
                    {"id": "110-1", "fieldValues": [{"id": "board-1", "name": "Backlog"}]},
                    {"id": "110-2", "fieldValues": [{"id": "board-2", "name": "Done"}]},
                ],
            },
        }
        client, tools = _setup([board, [_state_field()]])

        result = json.loads(await tools["update_agile_board"].fn(
            board_name="108-4",
            column_field="Stage",
            columns="Backlog,Ready,Done",
            hidden_states="Won’t Do,Duplicate",
            dry_run=True,
        ))

        columns = result["request"]["body"]["columnSettings"]["columns"]
        assert [c["fieldValues"][0].get("id") for c in columns] == ["board-1", None, "board-2"]
        assert columns[1]["fieldValues"][0]["name"] == "Ready"
        assert result["request"]["body"]["columnSettings"]["$type"] == "ColumnSettings"
        assert all(c["$type"] == "AgileColumn" for c in columns)
        assert all(
            c["fieldValues"][0]["$type"] == "AgileColumnFieldValue"
            for c in columns
        )
        assert columns[0]["id"] == "110-1"
        assert "id" not in columns[1]
        assert columns[2]["id"] == "110-2"
        assert result["hidden_states"] == ["Won’t Do", "Duplicate"]
        client.post.assert_not_awaited()

    async def test_unknown_resolved_value_is_rejected(self):
        client, tools = _setup([[_state_field()]])

        with pytest.raises(UserInputError, match="unknown values resolved"):
            await tools["update_project_field_bundle"].fn(
                project="AIC",
                field_name="Stage",
                resolved_values="Not a stage",
                dry_run=True,
            )

    async def test_board_reuses_unmatched_existing_column_instead_of_deleting_it(self):
        board = {
            "id": "108-4",
            "name": "AIC Board",
            "projects": [{"id": "0-2", "shortName": "AIC"}],
            "columnSettings": {
                "field": {"id": "58-3", "name": "Stage"},
                "columns": [
                    {"id": "110-1", "presentation": "Backlog", "fieldValues": [{"id": "board-1", "name": "Backlog"}]},
                    {"id": "110-2", "presentation": "Develop", "fieldValues": [{"id": "board-2", "name": "Develop"}]},
                    {"id": "110-3", "presentation": "Done", "fieldValues": [{"id": "board-3", "name": "Done"}]},
                ],
            },
        }
        client, tools = _setup([board, [_state_field()]])

        result = json.loads(await tools["update_agile_board"].fn(
            board_name="108-4",
            column_field="Stage",
            columns="Backlog,Ready,Done",
            dry_run=True,
        ))

        columns = result["request"]["body"]["columnSettings"]["columns"]
        assert [column["id"] for column in columns] == ["110-1", "110-2", "110-3"]
        assert columns[1]["fieldValues"] == [{
            "$type": "AgileColumnFieldValue",
            "name": "Ready",
        }]
        assert result["reused_columns"] == [{
            "column_id": "110-2",
            "from": "Develop",
            "to": "Ready",
        }]

    async def test_board_rejects_unsafe_column_removal(self):
        board = {
            "id": "108-4",
            "name": "AIC Board",
            "projects": [{"id": "0-2", "shortName": "AIC"}],
            "columnSettings": {
                "field": {"id": "58-3", "name": "Stage"},
                "columns": [
                    {"id": "110-1", "presentation": "Backlog", "fieldValues": [{"id": "board-1", "name": "Backlog"}]},
                    {"id": "110-2", "presentation": "Done", "fieldValues": [{"id": "board-2", "name": "Done"}]},
                ],
            },
        }
        client, tools = _setup([board, [_state_field()]])

        with pytest.raises(UserInputError, match="referenced columns cannot be deleted"):
            await tools["update_agile_board"].fn(
                board_name="108-4",
                column_field="Stage",
                columns="Backlog",
                dry_run=True,
            )

    async def test_board_verification_compares_persisted_ordinal_order(self):
        board = {
            "id": "108-4",
            "name": "AIC Board",
            "projects": [{"id": "0-2", "shortName": "AIC"}],
            "columnSettings": {
                "field": {"id": "58-3", "name": "Stage"},
                "columns": [
                    {"id": "110-1", "presentation": "Backlog", "ordinal": 0,
                     "fieldValues": [{"id": "board-1", "name": "Backlog"}]},
                    {"id": "110-2", "presentation": "Done", "ordinal": 1,
                     "fieldValues": [{"id": "board-2", "name": "Done"}]},
                ],
            },
        }
        verified = {
            **board,
            "columnSettings": {
                **board["columnSettings"],
                "columns": [
                    {"id": "110-2", "presentation": "Done", "ordinal": 1,
                     "fieldValues": [{"id": "board-2", "name": "Done"}]},
                    {"id": "110-1", "presentation": "Backlog", "ordinal": 0,
                     "fieldValues": [{"id": "board-1", "name": "Backlog"}]},
                ],
            },
        }
        client, tools = _setup([board, [_state_field()], verified])

        result = json.loads(await tools["update_agile_board"].fn(
            board_name="108-4",
            column_field="Stage",
            columns="Backlog,Done",
            dry_run=False,
        ))

        assert result["verified"] is True
        assert result["verified_columns"] == ["Backlog", "Done"]
