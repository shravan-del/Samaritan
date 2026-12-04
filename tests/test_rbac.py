"""
RBAC: which role may call which skill.

The expected matrix below is written out by hand on purpose: it is the
policy, and the test checks that config/permissions.yaml + rbac.py
actually produce it. The agent enforces RBAC twice (when it builds the
tool list it offers Nova, and again when Nova asks to run a tool), so
both layers are tested, plus the scripted demo path in ui/server.py.
"""

import asyncio
import copy
from pathlib import Path

import pytest
import yaml

import samaritan.security.rbac as rbac_module
from samaritan.core.agent import VeritasAgent
from samaritan.core.session import Session
from samaritan.security.audit import AuditLog
from samaritan.security.rbac import RBAC

PERMISSIONS = Path(__file__).resolve().parents[1] / "samaritan" / "config" / "permissions.yaml"

ALL_SKILLS = {
    "case_lookup", "conflict_check", "calendar", "document_search", "draft_motion",
    "billing", "web_search", "browser", "mcp",
}

EXPECTED_ALLOWED = {
    "admin":     ALL_SKILLS,
    "attorney":  {"case_lookup", "conflict_check", "calendar", "document_search",
                  "draft_motion", "billing", "web_search"},
    "paralegal": {"case_lookup", "calendar", "document_search", "billing", "web_search"},
    "analyst":   {"case_lookup", "document_search", "billing", "web_search"},
    "clinician": {"case_lookup", "document_search"},
    "reviewer":  {"case_lookup", "document_search"},
}


@pytest.fixture(autouse=True)
def isolate_default_roles(monkeypatch):
    # RBAC() merges config INTO the module-level DEFAULT_ROLES dicts (see the
    # xfail test below), so give every test its own copy.
    monkeypatch.setattr(rbac_module, "DEFAULT_ROLES", copy.deepcopy(rbac_module.DEFAULT_ROLES))


@pytest.fixture
def rbac():
    """RBAC built exactly the way main.py builds it."""
    return RBAC(roles_config=yaml.safe_load(PERMISSIONS.read_text())["roles"])


# --------------------------------------------------------------------------- #
#  The policy matrix                                                           #
# --------------------------------------------------------------------------- #

def test_config_defines_exactly_the_expected_roles(rbac):
    assert set(rbac.list_roles()) == set(EXPECTED_ALLOWED)


@pytest.mark.parametrize("role,skill", [(r, s) for r, skills in EXPECTED_ALLOWED.items() for s in sorted(skills)])
def test_role_can_use_allowed_skill(rbac, role, skill):
    assert rbac.can_use_skill(role, skill)
    rbac.enforce(role, skill)  # does not raise


@pytest.mark.parametrize("role,skill", [(r, s) for r, skills in EXPECTED_ALLOWED.items() for s in sorted(ALL_SKILLS - skills)])
def test_role_is_denied_other_skills(rbac, role, skill):
    assert not rbac.can_use_skill(role, skill)
    with pytest.raises(PermissionError):
        rbac.enforce(role, skill)


def test_unknown_role_is_denied_everything(rbac):
    assert not any(rbac.can_use_skill("intern", s) for s in ALL_SKILLS)
    assert rbac.get_allowed_skills("intern") == []
    assert rbac.requires_confirmation("intern", "case_lookup")  # unknown role: fail closed


def test_unknown_skill_is_denied(rbac):
    assert not rbac.can_use_skill("admin", "shell_exec")


def test_confirmation_flags(rbac):
    assert rbac.requires_confirmation("attorney", "draft_motion")
    assert rbac.requires_confirmation("attorney", "billing")
    assert not rbac.requires_confirmation("attorney", "case_lookup")
    assert rbac.requires_confirmation("admin", "mcp")


@pytest.mark.xfail(reason="BUG: {**DEFAULT_ROLES} is a shallow copy, so _merge_config's .update() rewrites the module-level defaults")
def test_config_does_not_leak_into_later_instances():
    RBAC(roles_config={"attorney": {"allowed_skills": ["case_lookup"]}})
    assert "draft_motion" in RBAC().get_allowed_skills("attorney")


# --------------------------------------------------------------------------- #
#  Enforcement inside the agent                                                #
# --------------------------------------------------------------------------- #

class SpySkill:
    def __init__(self, name):
        self.name, self.description, self.calls = name, f"{name} skill", []
        self.parameters_schema = {"type": "object", "properties": {}}

    def execute(self, params, session=None):
        self.calls.append(params)
        return f"{self.name} ran"


class AlwaysCallsTool:
    """Fake LLM that ignores the tool list it was given and requests one tool anyway."""

    def __init__(self, tool):
        self.tool, self.calls = tool, 0

    def chat(self, messages, tools=None, tool_choice=None):
        self.calls += 1
        if self.calls == 1:
            return {"text": "", "tool_calls": [{"id": "t1", "name": self.tool, "input": {}}],
                    "stop_reason": "tool_use"}
        return {"text": "done", "tool_calls": [], "stop_reason": "end_turn"}


def make_agent(rbac, llm, audit=None):
    skills = {name: SpySkill(name) for name in ("case_lookup", "draft_motion", "conflict_check",
                                                "calendar", "document_search")}
    return VeritasAgent(nova_llm=llm, rbac=rbac, skill_registry=skills, audit=audit), skills


def test_tools_offered_to_the_model_are_filtered_by_role(rbac):
    agent, _ = make_agent(rbac, llm=None)
    offered = {t["toolSpec"]["name"] for t in agent._get_tool_definitions("paralegal")}
    assert offered == {"case_lookup", "calendar", "document_search"}


def test_tool_the_role_was_not_offered_is_still_denied_at_dispatch(rbac):
    # Defense in depth: even if the model asks for a tool it was never shown
    # (hallucination or injected instructions), the second check stops it.
    audit = AuditLog()
    agent, skills = make_agent(rbac, AlwaysCallsTool("draft_motion"), audit)
    session = Session(session_id="s", user_role="paralegal", case_id="CASE-001")

    agent.run("Draft a motion to dismiss", session)

    assert skills["draft_motion"].calls == []
    tool_msgs = [m.content for m in session.messages if m.role == "tool"]
    assert tool_msgs == ["Access denied: role 'paralegal' cannot use skill 'draft_motion'."]
    denied = audit.get_entries(action_filter="skill_denied")
    assert [(e["role"], e["details"]["skill"]) for e in denied] == [("paralegal", "draft_motion")]


# --------------------------------------------------------------------------- #
#  The scripted demo path (ui/server.py)                                       #
# --------------------------------------------------------------------------- #

class FakeWebSocket:
    def __init__(self):
        self.frames = []

    async def send_json(self, frame):
        self.frames.append(frame)


class SummaryOnlyLLM:
    def chat(self, messages, tools=None, tool_choice=None):
        return {"text": "summary", "tool_calls": [], "stop_reason": "end_turn"}


def run_demo(monkeypatch, rbac, role, audit=None):
    server = pytest.importorskip("samaritan.ui.server")
    agent, skills = make_agent(rbac, SummaryOnlyLLM(), audit)
    monkeypatch.setattr(server, "_agent", agent)
    session = Session(session_id="s", user_role=role, case_id="CASE-001")
    asyncio.run(server.run_demo_sequence(FakeWebSocket(), session, role))
    return skills


def test_demo_runs_all_five_skills_for_an_attorney(monkeypatch, rbac):
    skills = run_demo(monkeypatch, rbac, "attorney")
    assert all(len(s.calls) == 1 for s in skills.values())


def test_demo_respects_rbac_for_a_reviewer(monkeypatch, rbac):
    # Regression: the scripted demo used to call every skill without an RBAC check.
    audit = AuditLog()
    skills = run_demo(monkeypatch, rbac, "reviewer", audit)

    ran = {name for name, s in skills.items() if s.calls}
    assert ran == {"case_lookup", "document_search"}
    denied = {e["details"]["skill"] for e in audit.get_entries(action_filter="skill_denied")}
    assert denied == {"conflict_check", "calendar", "draft_motion"}
