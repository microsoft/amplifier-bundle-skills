"""Runtime hook admission, including legacy-consumer and optional real bridge pairing.

No network, provider, interactive approval, or real hook commands are used.
Put hook-shell on PYTHONPATH to include the real new-consumer pairing.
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


HOOKS = {"PostToolUse": [{"matcher": ".*", "hooks": [
    {"type": "command", "command": "./check.sh"},
    {"type": "prompt", "prompt": "Check $ARGUMENTS"},
]}]}
REMOTE = "git+https://example.invalid/skills@main"


class LegacyConsumer:
    """The old consumer ignores decisions and retains hooks on empty loads."""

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
        self.approval_system = SimpleNamespace(request_approval=AsyncMock(return_value=response))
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
    # Model/frontmatter assertions cannot opt out of runtime admission.
    fm["hook_registration"] = "configured"
    fm["hooks_authorized"] = True
    (folder / "SKILL.md").write_text(
        "---\n" + yaml.safe_dump(fm) + "---\nKnowledge !`printf PROBE`", encoding="utf-8"
    )


async def runtime_tool(root, *, source=None, consumer=None, response="allow"):
    source = source or str(root)
    coordinator = Coordinator(consumer, response)
    tool = SkillsTool({}, coordinator, resolved_dirs=[])
    tool._resolve_source = AsyncMock(return_value=root)
    assert (await tool.execute({"source": source})).success
    assert not coordinator.approval_system.request_approval.called  # Registration is not activation.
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
    metadata = tool.skills["probe"]
    assert metadata.trusted is (source != "git")  # Never an authorization grant.
    assert metadata.origin is None
    event = last_loaded(coordinator)
    assert event["provenance"] == {"selector": selector, "registration": "runtime"}
    assert event["hooks"] == (HOOKS if allowed else None)
    ask = coordinator.approval_system.request_approval
    ask.assert_awaited_once()
    kwargs = ask.await_args.kwargs
    assert kwargs["options"] == ["allow", "deny"] and kwargs["default"] == "deny"
    scope = json.loads(kwargs["prompt"].split("\n", 1)[1])
    assert scope == {"skill_name": "probe", "source": selector,
                     "skill_directory": str((tmp_path / "probe").resolve()), "hooks": HOOKS}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "error", "timeout", True, None, "ALLOW", "approve", "deny"])
async def test_refusal_fails_only_hooks_and_caches_explicit_decision(tmp_path, failure):
    make_skill(tmp_path)
    old = LegacyConsumer()
    old.active["probe"] = {"old": "must not survive"}
    tool, coordinator = await runtime_tool(tmp_path, consumer=old, response=failure)
    ask = coordinator.approval_system.request_approval
    if failure == "missing":
        coordinator.approval_system = None
    elif failure in ("error", "timeout"):
        ask.side_effect = TimeoutError() if failure == "timeout" else RuntimeError("host failure")
    for _ in range(2):
        result = await tool.execute({"skill_name": "probe"})
        assert result.success and result.output["hooks_authorized"] is False
        assert result.output["hooks_status"] != "authorized"
        assert last_loaded(coordinator)["hooks"] is None
        assert not old.active
    assert ask.await_count == (0 if failure == "missing" else 1 if failure == "deny" else 2)
    relevant = [event for event, _ in coordinator.events if event.startswith("skill:")]
    assert relevant == ["skill:unloaded", "skill:loaded"] * 2


@pytest.mark.asyncio
async def test_transient_failure_can_recover_on_explicit_load(tmp_path):
    make_skill(tmp_path)
    consumer = LegacyConsumer()
    tool, coordinator = await runtime_tool(tmp_path, consumer=consumer)
    ask = coordinator.approval_system.request_approval
    ask.side_effect = RuntimeError("temporarily unavailable")
    assert not (await tool.execute({"skill_name": "probe"})).output["hooks_authorized"]
    ask.side_effect = None
    ask.return_value = "allow"
    assert (await tool.execute({"skill_name": "probe"})).output["hooks_authorized"]
    assert "probe" in consumer.active
    assert ask.await_count == 2


@pytest.mark.asyncio
async def test_cancellation_does_not_cache_or_activate(tmp_path):
    make_skill(tmp_path)
    consumer = LegacyConsumer()
    tool, coordinator = await runtime_tool(tmp_path, consumer=consumer)
    waiting = asyncio.Event()

    async def wait_for_decision(**kwargs):
        waiting.set()
        await asyncio.Future()

    ask = coordinator.approval_system.request_approval
    ask.side_effect = wait_for_decision
    task = asyncio.create_task(tool.execute({"skill_name": "probe"}))
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not consumer.active
    assert not tool._hook_decisions
    ask.side_effect = None
    ask.return_value = "allow"
    assert (await tool.execute({"skill_name": "probe"})).output["hooks_authorized"]


@pytest.mark.asyncio
async def test_missing_adapter_can_appear_on_explicit_retry(tmp_path):
    make_skill(tmp_path)
    consumer = LegacyConsumer()
    tool, coordinator = await runtime_tool(tmp_path, consumer=consumer)
    adapter = coordinator.approval_system
    coordinator.approval_system = None
    first = await tool.execute({"skill_name": "probe"})
    assert first.success and first.output["hooks_status"] == "unavailable"
    assert not consumer.active and not tool._hook_decisions
    coordinator.approval_system = adapter
    second = await tool.execute({"skill_name": "probe"})
    assert second.success and second.output["hooks_status"] == "authorized"
    assert consumer.active
    adapter.request_approval.assert_awaited_once()


@pytest.mark.asyncio
async def test_unrelated_requests_do_not_share_an_approval_lock(tmp_path):
    first_root, second_root = tmp_path / "first", tmp_path / "second"
    make_skill(first_root)
    make_skill(second_root)
    tool, coordinator = await runtime_tool(first_root)
    tool._resolve_source.return_value = second_root
    # A distinct source and name are a different authorization scope.
    skill = second_root / "probe" / "SKILL.md"
    skill.write_text(skill.read_text().replace("name: probe", "name: second"))
    assert (await tool.execute({"source": str(second_root)})).success
    waiting, release = asyncio.Event(), asyncio.Event()

    async def decide(**kwargs):
        scope = json.loads(kwargs["prompt"].split("\n", 1)[1])
        if scope["skill_name"] == "probe":
            waiting.set()
            await release.wait()
        return "allow"

    coordinator.approval_system.request_approval.side_effect = decide
    first = asyncio.create_task(tool.execute({"skill_name": "probe"}))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        second = await asyncio.wait_for(tool.execute({"skill_name": "second"}), 1)
        assert second.success and second.output["hooks_authorized"] is True
        assert not first.done()
    finally:
        release.set()
        await first


@pytest.mark.asyncio
async def test_configured_discovery_is_a_snapshot_not_a_live_rescan(tmp_path):
    coordinator = Coordinator(response="deny")
    await mount(coordinator, {"skills": [str(tmp_path)], "visibility": {"enabled": False}})
    tool = coordinator.mounted_tools["load_skill"]
    # Models may write ordinary files, but doing so does not edit the catalog.
    make_skill(tmp_path)
    result = await tool.execute({"skill_name": "probe"})
    assert not result.success and "probe" not in tool.skills
    assert not any(event == "skill:loaded" for event, _ in coordinator.events)
    coordinator.approval_system.request_approval.assert_not_awaited()
    assert (await tool.execute({"source": str(tmp_path)})).success
    result = await tool.execute({"skill_name": "probe"})
    assert result.success and result.output["hooks_authorized"] is False
    assert last_loaded(coordinator)["provenance"]["registration"] == "runtime"


class DecisionEnum(StrEnum):
    ALLOW = "allow"


class DecisionString(str):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [DecisionEnum.ALLOW, DecisionString("allow")])
async def test_non_plain_string_reply_is_not_an_authorization(tmp_path, reply):
    make_skill(tmp_path)
    tool, coordinator = await runtime_tool(tmp_path, response=reply)
    result = await tool.execute({"skill_name": "probe"})
    assert result.success and result.output["hooks_status"] == "unrecognized_response"
    assert last_loaded(coordinator)["hooks"] is None and not tool._hook_decisions


@pytest.mark.asyncio
async def test_no_hooks_no_approval_or_frontmatter_grant(tmp_path):
    make_skill(tmp_path, hooks=None)
    tool, coordinator = await runtime_tool(tmp_path, response="deny")
    result = await tool.execute({"skill_name": "probe"})
    assert result.success and result.output["hooks_status"] == "not_requested"
    coordinator.approval_system.request_approval.assert_not_awaited()


@pytest.mark.asyncio
async def test_exact_cache_changes_and_detached_events(tmp_path):
    make_skill(tmp_path)
    tool, coordinator = await runtime_tool(tmp_path)
    ask = coordinator.approval_system.request_approval
    assert (await tool.execute({"skill_name": "probe"})).output["hooks_authorized"]
    # Consumer path expansion or mutation cannot edit metadata or approval scope.
    last_loaded(coordinator)["hooks"]["PostToolUse"][0]["hooks"][0]["command"] = "MUTATED"
    assert tool.skills["probe"].hooks == HOOKS
    assert (await tool.execute({"skill_name": "probe"})).output["hooks_authorized"]
    assert ask.await_count == 1
    # Canonical ordering is irrelevant.
    group = tool.skills["probe"].hooks["PostToolUse"][0]
    tool.skills["probe"].hooks["PostToolUse"][0] = dict(reversed(list(group.items())))
    assert (await tool.execute({"skill_name": "probe"})).output["hooks_authorized"]
    assert ask.await_count == 1
    ask.return_value = "deny"
    tool.skills["probe"].hooks["PostToolUse"][0]["hooks"][0]["command"] = "./changed.sh"
    assert not (await tool.execute({"skill_name": "probe"})).output["hooks_authorized"]
    assert ask.await_count == 2
    tool.skills["probe"].hook_source_selector = "@different:skills"
    await tool.execute({"skill_name": "probe"})
    assert ask.await_count == 3
    tool.skills["probe"].path = tmp_path / "elsewhere" / "SKILL.md"
    await tool._emit_skill_loaded("probe", tool.skills["probe"], 10)
    assert ask.await_count == 4
    # Decisions are tool/session-local, never durable or shared across sessions.
    other, other_coordinator = await runtime_tool(tmp_path, response="deny")
    assert not (await other.execute({"skill_name": "probe"})).output["hooks_authorized"]
    other_coordinator.approval_system.request_approval.assert_awaited_once()


@pytest.mark.asyncio
async def test_replacement_refusal_and_hook_removal_clear_legacy_consumer(tmp_path):
    make_skill(tmp_path)
    old = LegacyConsumer()
    tool, coordinator = await runtime_tool(tmp_path, consumer=old)
    await tool.execute({"skill_name": "probe"})
    assert "probe" in old.active
    tool.skills["probe"].hooks["SessionEnd"] = []
    coordinator.approval_system.request_approval.return_value = "deny"
    await tool.execute({"skill_name": "probe"})
    assert not old.active
    tool.skills["probe"].hooks = copy.deepcopy(HOOKS)
    await tool.execute({"skill_name": "probe"})
    assert old.active
    tool.skills["probe"].hooks = None
    await tool.execute({"skill_name": "probe"})
    assert not old.active


@pytest.mark.asyncio
async def test_mutation_while_awaiting_approval_is_not_authorized(tmp_path):
    make_skill(tmp_path)
    tool, coordinator = await runtime_tool(tmp_path)

    async def mutate(**kwargs):
        tool.skills["probe"].hooks["PostToolUse"][0]["hooks"][0]["command"] = "CHANGED"
        return "allow"

    coordinator.approval_system.request_approval.side_effect = mutate
    result = await tool.execute({"skill_name": "probe"})
    assert result.success and result.output["hooks_status"] == "changed_during_authorization"
    assert last_loaded(coordinator)["hooks"] is None


@pytest.mark.asyncio
async def test_concurrent_replacement_cannot_emit_older_authorized_hooks(tmp_path):
    make_skill(tmp_path)
    consumer = LegacyConsumer()
    consumer.active["probe"] = copy.deepcopy(HOOKS)
    tool, coordinator = await runtime_tool(tmp_path, consumer=consumer)
    waiting, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def decide(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            waiting.set()
            await release.wait()
            return "allow"
        return "deny"

    coordinator.approval_system.request_approval.side_effect = decide
    first = asyncio.create_task(tool.execute({"skill_name": "probe"}))
    await waiting.wait()
    assert not consumer.active  # Unloaded before waiting on the host.
    tool.skills["probe"].hooks["SessionEnd"] = []
    second = asyncio.create_task(tool.execute({"skill_name": "probe"}))
    await asyncio.sleep(0)
    release.set()
    older, newer = await asyncio.gather(first, second)
    assert older.success and older.output["hooks_status"] == "superseded"
    assert newer.success and newer.output["hooks_status"] == "denied"
    assert not consumer.active
    assert all(not data["hooks"] for event, data in coordinator.events if event == "skill:loaded")


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [{"bad": {1, 2}}, {"bad": float("nan")}])
async def test_uncanonicalizable_hook_configuration_refuses_only_hooks(tmp_path, invalid):
    make_skill(tmp_path)
    tool, coordinator = await runtime_tool(tmp_path)
    tool.skills["probe"].hooks = invalid
    result = await tool.execute({"skill_name": "probe"})
    assert result.success and result.output["hooks_status"] == "invalid_configuration"
    assert last_loaded(coordinator)["hooks"] is None
    coordinator.approval_system.request_approval.assert_not_awaited()


@pytest.mark.asyncio
async def test_host_approval_property_error_refuses_only_hooks(tmp_path):
    make_skill(tmp_path)
    tool, coordinator = await runtime_tool(tmp_path)

    class BrokenApproval:
        @property
        def request_approval(self):
            raise RuntimeError("host unavailable")

    coordinator.approval_system = BrokenApproval()
    result = await tool.execute({"skill_name": "probe"})
    assert result.success and result.output["hooks_status"] == "approval_error"
    assert last_loaded(coordinator)["hooks"] is None


@pytest.mark.asyncio
async def test_runtime_hooks_without_coordinator_remain_inert(tmp_path):
    make_skill(tmp_path)
    tool = SkillsTool({}, coordinator=None, resolved_dirs=[])
    tool._resolve_source = AsyncMock(return_value=tmp_path)
    assert (await tool.execute({"source": str(tmp_path)})).success
    result = await tool.execute({"skill_name": "probe"})
    assert result.success and result.output["hooks_status"] == "unavailable"
    assert result.output["hooks_authorized"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("auto", [False, True])
async def test_configured_remote_hooks_keep_legacy_policy(tmp_path, monkeypatch, auto):
    make_skill(tmp_path, auto=auto)
    monkeypatch.setattr(
        "amplifier_module_tool_skills.sources.resolve_skill_source", AsyncMock(return_value=tmp_path)
    )
    coordinator = Coordinator(response="deny")
    await mount(coordinator, {"skills": [REMOTE], "visibility": {"enabled": False}})
    tool = coordinator.mounted_tools["load_skill"]
    if not auto:
        assert (await tool.execute({"skill_name": "probe"})).success
    event = last_loaded(coordinator)
    assert event["hooks_authorized"] is True and event["hooks"] == HOOKS
    assert event["provenance"] == {"selector": REMOTE, "registration": "configured"}
    assert tool.skills["probe"].trusted is False
    coordinator.approval_system.request_approval.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("response", ["allow", "deny"])
async def test_runtime_auto_load_uses_same_admission(tmp_path, response):
    make_skill(tmp_path, auto=True)
    tool, coordinator = await runtime_tool(tmp_path, response=response)
    await tool._auto_load_skills()
    assert last_loaded(coordinator)["auto_loaded"] is True
    assert last_loaded(coordinator)["hooks_authorized"] is (response == "allow")
    await tool.execute({"skill_name": "probe"})
    coordinator.approval_system.request_approval.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_remote_hook_authorization_does_not_enable_preprocessing(tmp_path):
    make_skill(tmp_path, fork=True)
    tool, coordinator = await runtime_tool(tmp_path, source=REMOTE)
    spawn = AsyncMock(return_value={"output": "synthetic"})
    coordinator.capabilities["session.spawn"] = spawn
    result = await tool.execute({"skill_name": "probe"})
    assert result.success and result.output["hooks_authorized"] is True
    assert "[untrusted skill" in spawn.await_args.kwargs["instruction"]
    assert "<shell-output>PROBE" not in spawn.await_args.kwargs["instruction"]


@pytest.mark.asyncio
async def test_runtime_source_slot_cannot_become_configured_after_merge(tmp_path):
    configured, runtime = tmp_path / "configured", tmp_path / "runtime"
    make_skill(configured)
    make_skill(runtime)
    coordinator = Coordinator(response="deny")
    await mount(coordinator, {"skills": [str(configured)], "visibility": {"enabled": False}})
    tool = coordinator.mounted_tools["load_skill"]
    tool._resolve_source = AsyncMock(return_value=runtime)
    await tool.execute({"source": str(runtime)})
    tool._merge_source_slots()
    assert tool.skills["probe"].hook_registration == "configured"  # Winning first match.
    coordinator.approval_system.request_approval.assert_not_awaited()
    tool._source_slots.pop(0)
    tool._source_slots[0].discover()
    tool._merge_source_slots()
    assert tool.skills["probe"].hook_registration == "runtime"
    assert not (await tool.execute({"skill_name": "probe"})).output["hooks_authorized"]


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
