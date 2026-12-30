"""/projects add and /task priority: findings left open by the PR #69 review."""

import asyncio

import pytest

import chat_commands
from brain_db import project_list

# ─── /projects add on a tracked project ───────────────────────────


class TestProjectsAddKeepsSettings:
    @pytest.fixture(autouse=True)
    def _tracked(self, brain_db):
        brain_db.upsert_project(
            "tool", "acme", "tool", ["mcp"], ["ClaudeAI"], ["mcp server"], "helpful"
        )

    def _add(self, brain_db, args: str) -> dict:
        asyncio.run(
            chat_commands._handle_projects_command("add", args, brain_db=brain_db)
        )
        return brain_db.get_project("tool")

    def test_settings_not_retyped_are_kept(self, brain_db):
        project = self._add(brain_db, "tool acme/renamed")
        assert project["repo"] == "renamed"
        assert project_list(project, "topics") == ["mcp"]
        assert project_list(project, "subreddits") == ["ClaudeAI"]
        assert project_list(project, "search_terms") == ["mcp server"]
        assert project["posture"] == "helpful"

    def test_only_the_supplied_setting_changes(self, brain_db):
        project = self._add(brain_db, "tool acme/tool --subs Python,LocalLLaMA")
        assert project_list(project, "subreddits") == ["Python", "LocalLLaMA"]
        assert project_list(project, "topics") == ["mcp"]
        assert project_list(project, "search_terms") == ["mcp server"]
        assert project["posture"] == "helpful"

    def test_an_empty_value_clears_a_setting(self, brain_db):
        project = self._add(brain_db, 'tool acme/tool --subs "" --posture ""')
        assert project_list(project, "subreddits") == []
        assert project["posture"] == ""
        assert project_list(project, "topics") == ["mcp"]


# ─── /task priority ───────────────────────────────────────────────


@pytest.mark.parametrize("value", ["²", "①", "x"])
def test_priority_that_int_rejects_gets_the_usage_line(brain_db, value):
    task = brain_db.create_task("Write the notes", 3, "user")
    reply = chat_commands._handle_task_action(
        "priority", f"{task['id']} {value}", brain_db
    )
    assert reply == f"Usage: /task priority {task['id']} <1-5>"
    assert brain_db.get_task(task["id"])["priority"] == 3
