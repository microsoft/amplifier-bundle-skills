"""Ordered local/Git/namespace source contracts; no network or providers."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from amplifier_module_tool_skills import mount
from test_mention_config_sources import MockCoordinator, MockMentionResolver, _make_skill


@pytest.mark.asyncio
@pytest.mark.parametrize("eager", [False, True])
@pytest.mark.parametrize("first", ["mention", "local", "git"])
async def test_mixed_sources_keep_authored_precedence(tmp_path, monkeypatch, eager, first):
    roots = {
        kind: _make_skill(tmp_path / kind, "shared", kind)
        for kind in ("mention", "local", "git")
    }
    remote = "git+https://example.invalid/skills@main"
    selectors = {"mention": "@bundle:skills", "local": str(roots["local"]), "git": remote}
    monkeypatch.setattr(
        "amplifier_module_tool_skills.sources.resolve_skill_source",
        AsyncMock(return_value=roots["git"]),
    )
    coordinator = MockCoordinator()
    resolver = MockMentionResolver({"@bundle:skills": roots["mention"]})
    if eager:
        coordinator.register_capability("mention_resolver", resolver)
    order = [first] + [kind for kind in selectors if kind != first]
    await mount(coordinator, {"skills": [selectors[k] for k in order]})
    tool = coordinator.mounted_tools["load_skill"]
    catalog = tool.skills
    coordinator.register_capability("mention_resolver", resolver)
    await coordinator.hooks.emit("provider:request", {})
    assert tool.skills is catalog
    assert tool.skills["shared"].description == first
    assert tool.skills["shared"].trusted is (first != "git")
    assert tool.skills["shared"].source == (remote if first == "git" else str(roots[first]))
    assert tool.skills_dirs == [roots[k] for k in order]
    assert coordinator.get_capability("skills_discovery").find("shared") is tool.skills["shared"]
    assert (await tool.execute({"skill_name": "shared"})).success


@pytest.mark.asyncio
@pytest.mark.parametrize("eager", [False, True])
async def test_failed_explicit_mentions_do_not_enable_defaults(tmp_path, monkeypatch, eager):
    default = _make_skill(tmp_path, "unexpected", "Not configured")
    monkeypatch.setattr("amplifier_module_tool_skills.get_default_skills_dirs", lambda: [default])
    coordinator = MockCoordinator()
    if eager:
        coordinator.register_capability("mention_resolver", MockMentionResolver({}))
    await mount(coordinator, {"skills": ["@missing:skills"]})
    await coordinator.hooks.emit("provider:request", {})
    assert not coordinator.mounted_tools["load_skill"].skills


@pytest.mark.asyncio
async def test_interleaved_failed_sources_and_dynamic_append(tmp_path):
    local = _make_skill(tmp_path / "local", "shared", "local")
    mention = _make_skill(tmp_path / "mention", "shared", "mention")
    dynamic = _make_skill(tmp_path / "dynamic", "extra", "dynamic")
    coordinator = MockCoordinator()
    await mount(coordinator, {"skills": ["@missing:x", "@bundle:x", str(local)]})
    coordinator.register_capability("mention_resolver", MockMentionResolver({"@bundle:x": mention}))
    tool = coordinator.mounted_tools["load_skill"]
    assert (await tool.execute({"source": str(dynamic)})).success
    assert tool.skills["shared"].description == "mention"
    assert "extra" in tool.skills
    tool._merge_source_slots()
    assert "extra" in tool.skills


@pytest.mark.asyncio
async def test_concurrent_first_use_resolves_once(tmp_path):
    _make_skill(tmp_path, "shared", "mention")
    coordinator = MockCoordinator()
    await mount(coordinator, {"skills": ["@bundle:x"]})
    resolver = MockMentionResolver({"@bundle:x": tmp_path})
    coordinator.register_capability("mention_resolver", resolver)
    tool = coordinator.mounted_tools["load_skill"]
    entered, release = asyncio.Event(), asyncio.Event()

    async def on_discovery(event, data):
        entered.set()
        await release.wait()

    coordinator.hooks.on("skills:discovered", on_discovery)
    first = asyncio.create_task(tool.execute({"info": "shared"}))
    await entered.wait()
    second = await tool.execute({"info": "shared"})
    release.set()
    assert (await first).success and second.success
    assert resolver.calls == ["@bundle:x"]


@pytest.mark.asyncio
async def test_deferred_priority_does_not_autoload_shadowed_hooks(tmp_path):
    from test_auto_load import _make_skill as make_hook_skill

    local, mention = tmp_path / "local", tmp_path / "mention"
    make_hook_skill(local, "shared", "auto-load: true\nhooks:\n  tool:pre: []\n")
    _make_skill(mention, "shared", "higher priority without hooks")
    coordinator = MockCoordinator()
    await mount(coordinator, {"skills": ["@bundle:x", str(local)]})
    assert not [event for event, _ in coordinator.hooks.emitted_events if event == "skill:loaded"]
    coordinator.register_capability("mention_resolver", MockMentionResolver({"@bundle:x": mention}))
    await coordinator.hooks.emit("provider:request", {})
    assert not [event for event, _ in coordinator.hooks.emitted_events if event == "skill:loaded"]


@pytest.mark.asyncio
async def test_deferred_autoload_still_activates_final_winner_once(tmp_path):
    from test_auto_load import _make_skill as make_hook_skill

    make_hook_skill(tmp_path, "shared", "auto-load: true\nhooks:\n  tool:pre: []\n")
    coordinator = MockCoordinator()
    await mount(coordinator, {"skills": ["@bundle:x"]})
    coordinator.register_capability("mention_resolver", MockMentionResolver({"@bundle:x": tmp_path}))
    await coordinator.hooks.emit("provider:request", {})
    await coordinator.hooks.emit("provider:request", {})
    assert len([event for event, _ in coordinator.hooks.emitted_events if event == "skill:loaded"]) == 1


@pytest.mark.asyncio
async def test_cleanup_before_first_request_unregisters_deferred_sources(tmp_path):
    coordinator = MockCoordinator()
    cleanup = await mount(coordinator, {"skills": ["@bundle:x"]})
    resolver = MockMentionResolver({"@bundle:x": tmp_path})
    coordinator.register_capability("mention_resolver", resolver)
    await cleanup()
    await coordinator.hooks.emit("provider:request", {})
    assert not resolver.calls


@pytest.mark.asyncio
async def test_discovery_listener_can_load_without_resolution_deadlock(tmp_path):
    _make_skill(tmp_path, "shared", "mention")
    coordinator = MockCoordinator()
    await mount(coordinator, {"skills": ["@bundle:x"]})
    coordinator.register_capability("mention_resolver", MockMentionResolver({"@bundle:x": tmp_path}))
    tool = coordinator.mounted_tools["load_skill"]
    results = []

    async def on_discovery(event, data):
        results.append(await tool.execute({"skill_name": "shared"}))

    coordinator.hooks.on("skills:discovered", on_discovery)
    async with asyncio.timeout(1):
        await coordinator.hooks.emit("provider:request", {})
    assert len(results) == 1 and results[0].success