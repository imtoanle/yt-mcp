import pytest

from yt_mcp.workflow import (
    describe_workflow,
    invalidate_workflow_cache,
    is_resolved,
    project_from_query,
    status_value,
)
from yt_mcp.tools.monitoring import _compute_health_score
from yt_mcp.formatters import normalize_issue


class FakeClient:
    def __init__(self):
        self.project_calls = 0
        self.get_calls = 0

    async def resolve_project_id(self, project):
        self.project_calls += 1
        return "0-1"

    async def get(self, path, params=None):
        self.get_calls += 1
        return [{
            "field": {"id": "field-1", "name": "Stage", "fieldType": {"id": "State"}},
            "bundle": {"values": [
                {"id": "v1", "name": "Backlog"},
                {"id": "v2", "name": "Done", "isResolved": True},
            ]},
        }]


class PriorityBeforeStageClient(FakeClient):
    async def get(self, path, params=None):
        self.get_calls += 1
        return [
            {
                "field": {"id": "priority", "name": "Priority", "fieldType": {"id": "enum"}},
                "bundle": {"values": [{"id": "p1", "name": "Show-stopper"}]},
            },
            {
                "field": {"id": "stage", "name": "Stage", "fieldType": {"id": "State"}},
                "bundle": {"values": [
                    {"id": "s1", "name": "Backlog"},
                    {"id": "s2", "name": "Ready"},
                ]},
            },
        ]


@pytest.mark.asyncio
async def test_metadata_resolves_stage_and_resolved_values(monkeypatch):
    invalidate_workflow_cache()
    descriptor = await describe_workflow(FakeClient(), "AIC")
    assert descriptor.status_field == "Stage"
    assert descriptor.resolved_values == ("Done",)
    assert descriptor.status_clause(["Review", "Done"]) == "Stage: {Review}, {Done}"


@pytest.mark.asyncio
async def test_metadata_is_cached_and_resolved_values_come_from_server(monkeypatch):
    invalidate_workflow_cache()
    client = FakeClient()
    first = await describe_workflow(client, "AIC")
    second = await describe_workflow(client, "AIC")
    assert first.status_field == "Stage"
    assert first.resolved_values == ("Done",)
    assert "resolved value" not in first.diagnostic
    assert first == second
    assert client.project_calls == 1
    assert client.get_calls == 1


@pytest.mark.asyncio
async def test_priority_never_wins_over_named_stage_field():
    invalidate_workflow_cache()
    descriptor = await describe_workflow(PriorityBeforeStageClient(), "AIC")
    assert descriptor.status_field == "Stage"
    assert descriptor.value_names == ("Backlog", "Ready")


def test_status_accessor_and_query_project():
    issue = {"customFields": [
        {"name": "Priority", "value": {"name": "Show-stopper"}},
        {"name": "Stage", "value": {"name": "Done"}},
    ]}
    descriptor = type("D", (), {"status_field": "Stage", "resolved_values": ("Done",)})()
    assert status_value(issue, "Stage") == "Done"
    assert status_value(issue) == "Done"
    assert normalize_issue({**issue, "idReadable": "AIC-1"})["state"] == "Done"
    assert is_resolved(issue, descriptor)
    assert project_from_query("project: AIC #Unresolved") == "AIC"


def test_missing_estimates_cannot_produce_perfect_health_score():
    risks = {"unestimated": [{"idReadable": "AIC-1"}]}
    assert _compute_health_score(15, risks) < 100
