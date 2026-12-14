"""Runtime hook authorization tests, including optional real bridge pairing.

No network, provider, interactive approval, or real hook commands are used.
Put hook-shell on PYTHONPATH to include the real new-consumer pairing test.
"""

import asyncio
import copy
import json
from enum import StrEnum
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from amplifier_module_tool_skills import SkillsTool, mount

HOOKS = {
    "PostToolUse": [
        {
            "matcher": ".*",
            "hooks": [
                {"type": "command", "command": "./check.sh"},
                {"type": "prompt", "prompt": "Check $ARGUMENTS"},
            ],
        }
    ]
}
REMOTE = "git+https://example.invalid/skills@main"


class ApprovalDecision(str):
    """Matches Amplifier Unified's str-subclass approval reply."""

    def __new__(cls, decision, comment=None):
        value = super().__new__(cls, decision)
        value.comment = comment
        return value


class DecisionEnum(StrEnum):
    ALLOW = "allow"


class LegacyConsumer:
    """Old consumer that ignores hooks_authorized and retains hooks on empty loads."""

    def __init__(self):
        self.active = {}

    async def emit(self, event, data):
        if event == "skill:unloaded":
            self.active.pop(data["skill_name"], None)
        elif event == "skill:loaded" and data.get("hooks"):
            self.active[data["skill_name"]] = copy.deepcopy(data["hooks"])


class Coordinator:
    def __init__(self, consumer=None, response="allow"):
        self.events = []
        self.consumer = consumer
        self.config = {}
        self.session = None
        self.capabilities = {}
        self.mounted_tools = {}
        self.approval_system = SimpleNamespace(
            request_approval=AsyncMock(return_value=response)
        )
        self.hooks = SimpleNamespace(emit=self.emit, register=lambda **kwargs: None)

    async def emit(self, event, data):
        self.events.append((event, copy.deepcopy(data)))
        if self.consumer:
            await self.consumer.emit(event, data)

    def get_capability(self, name):
        return self.capabilities.get(name)

    def register_capability(self, name, value):
        self.capabilities[name] = value

    async def mount(self, category, tool, name):
        self.mounted_tools[name] = tool


def make_skill(root, *, hooks=HOOKS, auto=False, fork=False):
    folder = root / "probe"
    folder.mkdir(parents=True, exist_ok=True)
    fm = {"name": "probe", "description": "Test knowledge"}
    if hooks is not None:
        fm["hooks"] = copy.deepcopy(hooks)
    if auto:
        fm["auto-load"] = True
    if fork:
        fm["context"] = "fork"
    # Frontmatter assertions cannot opt out of runtime authorization.
    fm["runtime_registered"] = False
    fm["hooks_authorized"] = True
    (folder / "SKILL.md").write_text(
        "---\n" + yaml.safe_dump(fm) + "---\nKnowledge !`printf PROBE`",
        encoding="utf-8",
    )


async def runtime_tool(root, *, source=None, consumer=None, response="allow"):
    source = source or str(root)
    coordinator = Coordinator(consumer, response)
    tool = SkillsTool({}, coordinator, resolved_dirs=[])
    tool._resolve_source = AsyncMock(return_value=root)
    assert (await tool.execute({"source": source})).success
    assert not coordinator.approval_system.request_approval.called
    return tool, coordinator


def last_loaded(coordinator):
    return [data for event, data in coordinator.events if event == "skill:loaded"][-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["local", "namespace", "git"])
@pytest.mark.parametrize("response", ["allow", "deny"])
async def test_runtime_sources_require_host_decision(tmp_path, source, response):
    make_skill(tmp_path)
    selector = {"local": str(tmp_path), "namespace": "@bundle:skills", "git": REMOTE}[source]
    consumer = LegacyConsumer()
    tool, coordinator = await runtime_tool(
        tmp_path, source=selector, consumer=consumer, response=response
    )
    result = await tool.execute({"skill_name": "probe", "hooks_authorized": True})
    assert result.success and "Knowledge" in result.output["content"]
    allowed = response == "allow"
    assert result.output["hooks_authorized"] is allowed
    assert ("probe" in consumer.active) is allowed
    assert tool.skills["probe"].trusted is (source != "git")
    event = last_loaded(coordinator)
    assert event["provenance"] == {"selector": selector, "registration": "runtime"}
    assert event["hooks"] == (HOOKS if allowed else None)
    ask = coordinator.approval_system.request_approval
    ask.assert_awaited_once()
    kwargs = ask.await_args.kwargs
    assert kwargs["options"] == ["allow", "deny"] and kwargs["default"] == "deny"
    scope = json.loads(kwargs["prompt"].split("\n", 1)[1])
    assert scope == {
        "skill_name": "probe",
        "source": selector,
        "skill_directory": str((tmp_path / "probe").resolve()),
        "hooks": HOOKS,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [ApprovalDecision("allow", "ok"), DecisionEnum.ALLOW])
async def test_str_subclass_approval_accepted(tmp_path, reply):
    make_skill(tmp_path)
    consumer = LegacyConsumer()
    tool, coordinator = await runtime_tool(tmp_path, consumer=consumer, response=reply)
    result = await tool.execute({"skill_name": "probe"})
    assert result.success and result.output["hooks_authorized"] is True
    assert result.output["hooks_status"] == "authorized"
    assert "probe" in consumer.active


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "error", "timeout", True, None, "ALLOW", "deny"])
async def test_refusal_and_errors_are_not_cached_and_clear_legacy_consumer(tmp_path, failure):
    make_skill(tmp_path)
    old = LegacyConsumer()
    old.active["probe"] = {"old": "must not survive"}
    tool, coordinator = await runtime_tool(tmp_path, consumer=old, response=failure)
    ask = coordinator.approval_system.request_approval
    if failure == "missing":
        coordinator.approval_system = None
    elif failure in ("error", "timeout"):
        ask.side_effect = TimeoutError() if failure == "timeout" else RuntimeError("host failure")

    first = await tool.execute({"skill_name": "probe"})
    assert first.success and first.output["hooks_authorized"] is False
    assert last_loaded(coordinator)["hooks"] is None
    assert not old.active and not tool._authorized_hook_requests

    # Explicit retry can succeed after recovery or later user approval.
    coordinator.approval_system = SimpleNamespace(
        request_approval=AsyncMock(return_value="allow")
    )
    second = await tool.execute({"skill_name": "probe"})
    assert second.success and second.output["hooks_authorized"] is True
    assert "probe" in old.active


@pytest.mark.asyncio
async def test_allow_cache_is_exact_and_events_are_detached(tmp_path):
    make_skill(tmp_path)
    tool, coordinator = await runtime_tool(tmp_path)
    ask = coordinator.approval_system.request_approval
    assert (await tool.execute({"skill_name": "probe"})).output["hooks_authorized"] is True
    # Mutating emitted payload must not alter metadata or cache scope.
    last_loaded(coordinator)["hooks"]["PostToolUse"][0]["hooks"][0]["command"] = "MUTATED"
    assert tool.skills["probe"].hooks == HOOKS
    assert (await tool.execute({"skill_name": "probe"})).output["hooks_authorized"] is True
    assert ask.await_count == 1
    # Changed hook configuration requires fresh authorization.
    ask.return_value = "deny"
    tool.skills["probe"].hooks["PostToolUse"][0]["hooks"][0]["command"] = "./changed.sh"
    assert (await tool.execute({"skill_name": "probe"})).output["hooks_authorized"] is False
    assert ask.await_count == 2


@pytest.mark.asyncio
async def test_cancellation_does_not_cache_or_activate(tmp_path):
    make_skill(tmp_path)
    consumer = LegacyConsumer()
    tool, coordinator = await runtime_tool(tmp_path, consumer=consumer)
    waiting = asyncio.Event()

    async def wait_forever(**kwargs):
        waiting.set()
        await asyncio.Future()

    coordinator.approval_system.request_approval.side_effect = wait_forever
    task = asyncio.create_task(tool.execute({"skill_name": "probe"}))
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not consumer.active and not tool._authorized_hook_requests


@pytest.mark.asyncio
async def test_mcp_guard_runs_before_unload_and_approval(tmp_path):
    make_skill(tmp_path)
    consumer = LegacyConsumer()
    consumer.active["probe"] = {"existing": True}
    tool, coordinator = await runtime_tool(tmp_path, consumer=consumer)
    tool._guard_mcp_local_effect = AsyncMock(side_effect=PermissionError("mcp acting window"))
    result = await tool.execute({"skill_name": "probe"})
    assert not result.success and "mcp acting window" in result.error["message"]
    assert consumer.active == {"probe": {"existing": True}}
    assert not any(event.startswith("skill:") for event, _ in coordinator.events)
    coordinator.approval_system.request_approval.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("auto", [False, True])
async def test_configured_hooks_keep_legacy_policy_without_extra_unload(
    tmp_path, monkeypatch, auto
):
    make_skill(tmp_path, auto=auto)
    monkeypatch.setattr(
        "amplifier_module_tool_skills.sources.resolve_skill_source",
        AsyncMock(return_value=tmp_path),
    )
    coordinator = Coordinator(response="deny")
    await mount(coordinator, {"skills": [REMOTE], "visibility": {"enabled": False}})
    tool = coordinator.mounted_tools["load_skill"]
    assert (await tool.execute({"skill_name": "probe"})).success
    event = last_loaded(coordinator)
    assert event["hooks_authorized"] is True and event["hooks"] == HOOKS
    assert event["provenance"] == {"selector": REMOTE, "registration": "configured"}
    assert not any(ev == "skill:unloaded" for ev, _ in coordinator.events)
    coordinator.approval_system.request_approval.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["allow", "deny", TimeoutError()])
async def test_late_configured_source_unloads_and_supersedes_inflight_approval(tmp_path, reply):
    configured_dir, lower_dir = tmp_path / "configured", tmp_path / "lower"
    make_skill(configured_dir, hooks=None)
    make_skill(lower_dir, hooks=HOOKS)

    consumer = LegacyConsumer()
    coordinator = Coordinator(consumer=consumer, response="allow")
    await mount(
        coordinator, {"skills": ["@bundle:skills", str(lower_dir)], "visibility": {"enabled": False}}
    )
    tool = coordinator.mounted_tools["load_skill"]

    # 1. Active lower-precedence skill is unloaded when higher-precedence configured source resolves.
    tool.loaded_skills.add("probe")
    await tool._emit_skill_loaded("probe", tool.skills["probe"], 10)
    assert "probe" in consumer.active

    coordinator.register_capability(
        "mention_resolver", SimpleNamespace(resolve=lambda s: configured_dir)
    )
    await tool.resolve_pending_sources()
    assert not consumer.active
    assert tool.skills["probe"].runtime_registered is False
    assert tool.skills["probe"].hooks is None

    # 2. In-flight runtime approval (allow, deny, or error) is superseded if winner changes mid-await.
    runtime_only = tmp_path / "runtime2"
    make_skill(runtime_only, hooks=HOOKS)
    tool2, coord2 = await runtime_tool(runtime_only)

    async def replace_during_approval(**kwargs):
        tool2.skills["probe"] = copy.deepcopy(tool2.skills["probe"])
        if isinstance(reply, Exception):
            raise reply
        return reply

    coord2.approval_system.request_approval.side_effect = replace_during_approval
    res = await tool2.execute({"skill_name": "probe"})
    assert res.success and res.output["hooks_status"] == "superseded"
    assert not tool2._authorized_hook_requests
    assert not any(ev == "skill:loaded" for ev, _ in coord2.events)


@pytest.mark.asyncio
async def test_runtime_auto_load_and_remote_preprocessing_isolation(tmp_path):
    make_skill(tmp_path, auto=True, fork=True)
    tool, coordinator = await runtime_tool(tmp_path, source=REMOTE, response="allow")
    await tool._auto_load_skills()
    assert last_loaded(coordinator)["auto_loaded"] is True
    assert last_loaded(coordinator)["hooks_authorized"] is True

    spawn = AsyncMock(return_value={"output": "synthetic"})
    coordinator.capabilities["session.spawn"] = spawn
    result = await tool.execute({"skill_name": "probe"})
    assert result.success and result.output["hooks_authorized"] is True
    assert "[untrusted skill" in spawn.await_args.kwargs["instruction"]
    assert "<shell-output>PROBE" not in spawn.await_args.kwargs["instruction"]


@pytest.mark.asyncio
async def test_real_new_consumer_pairing(tmp_path, monkeypatch):
    bridge_module = pytest.importorskip("amplifier_module_hook_shell.bridge")
    monkeypatch.chdir(tmp_path)
    bridge = bridge_module.ShellHookBridge({})

    class Adapter:
        async def emit(self, event, data):
            if event == "skill:loaded":
                await bridge.on_skill_loaded(event, data)
            elif event == "skill:unloaded":
                await bridge.on_skill_unloaded(event, data)

    make_skill(tmp_path)
    tool, coordinator = await runtime_tool(tmp_path, consumer=Adapter())
    await tool.execute({"skill_name": "probe"})
    assert "probe" in bridge.skill_matcher_groups
    assert tool.skills["probe"].hooks == HOOKS  # Path resolution is detached.
    tool.skills["probe"].hooks["SessionEnd"] = []
    coordinator.approval_system.request_approval.return_value = "deny"
    assert (await tool.execute({"skill_name": "probe"})).success
    assert not bridge.skill_matcher_groups and not bridge.skill_scoped_hooks
