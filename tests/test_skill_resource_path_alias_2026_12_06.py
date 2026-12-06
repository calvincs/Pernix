"""read_skill_resource refused `path`, and use_tool passed nested arguments on (2026-12-06).

One session called read_skill_resource four times with `path` instead of
`resource_path` (once with the arguments wrapped a second time inside
use_tool). All four failed and the agent fell back to cat on the skill
folder. `path` is now an alias, and unwrap_arguments peels the extra layers
a model puts around a use_tool target's arguments.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from core.tools.builtin.lookup_tools import unwrap_arguments


@pytest.fixture()
def skill(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.skills_dir", str(tmp_path))
    d = tmp_path / "res-alias"
    (d / "references").mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: res-alias\ndescription: alias probe\n---\n# Body\n")
    (d / "references" / "guide.md").write_text("guide body")
    from core.skills.registry import SkillRegistry

    reg = SkillRegistry()
    reg.scan(tmp_path)
    monkeypatch.setattr("core.skills.registry._skill_registry", reg)
    return "res-alias"


def test_path_reads_like_resource_path(skill):
    from core.tools.builtin.skill_tools import read_skill_resource

    assert read_skill_resource(skill, path="references/guide.md") == "guide body"
    assert read_skill_resource(skill, resource_path="references/guide.md") == "guide body"
    assert read_skill_resource(skill, "references/guide.md") == "guide body"


def test_no_path_names_the_argument(skill):
    from core.tools.builtin.skill_tools import read_skill_resource

    out = read_skill_resource(skill)
    assert out.startswith("Error:") and "resource_path" in out


def test_schema_accepts_path_and_requires_only_name():
    from core.tools.builtin import skill_tools

    reg = MagicMock()
    skill_tools.register(reg)
    spec = next(c.kwargs for c in reg.register.call_args_list if c.kwargs["name"] == "read_skill_resource")
    assert "path" in spec["parameters"]["properties"]
    assert spec["parameters"]["required"] == ["name"]


GOAL = {"name": "res-alias", "path": "references/guide.md"}


@pytest.mark.parametrize(
    "wrapped",
    [
        GOAL,
        json.dumps(GOAL),
        json.dumps(json.dumps(GOAL)),
        {"arguments": GOAL},
        {"arguments": json.dumps(GOAL)},
        {"name": "read_skill_resource", "arguments": GOAL},
        json.dumps({"name": "read_skill_resource", "arguments": json.dumps(GOAL)}),
    ],
)
def test_use_tool_arguments_are_unwrapped(wrapped):
    assert unwrap_arguments("read_skill_resource", wrapped) == GOAL


def test_unwrap_leaves_real_arguments_and_rejects_non_objects():
    assert unwrap_arguments("x", None) == {}
    assert unwrap_arguments("x", "") == {}
    assert unwrap_arguments("x", "not json") is None
    assert unwrap_arguments("x", [1, 2]) is None
    # A different tool named inside is not a wrapper of this call.
    other = {"name": "other_tool", "arguments": {"a": 1}}
    assert unwrap_arguments("x", other) == other
    # Arguments with other keys beside `arguments` are the tool's own.
    mixed = {"arguments": "v", "mode": "fast"}
    assert unwrap_arguments("x", mixed) == mixed
