"""Ordered source and optional MCP text adapter contracts; no network/providers."""

import asyncio
import hashlib
from unittest.mock import AsyncMock

import pytest

from amplifier_module_tool_skills import mount
from amplifier_module_tool_skills.mcp_sources import (
    MAX_SKILL_BYTES,
    read_mcp_skill,
    validate_mcp_source,
)
from test_mention_config_sources import MockCoordinator, MockMentionResolver, _make_skill


TEXT = "---\nname: shared\ndescription: Remote text\nuser-invocable: true\n---\nReference body"


def _source(text=TEXT):
    return {
        "type": "mcp", "server": "approved-id", "uri": "skills://team/shared",
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
    }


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
async def test_interleaved_failed_sources_and_dynamic_append(tmp_path, monkeypatch):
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
@pytest.mark.parametrize("remote_first", [False, True])
@pytest.mark.parametrize("visibility", [False, True])
async def test_mcp_order_discovery_info_load_and_no_local_path(tmp_path, remote_first, visibility):
    local = _make_skill(tmp_path, "shared", "local")
    coordinator = MockCoordinator()
    sources = [_source(), str(local)] if remote_first else [str(local), _source()]
    await mount(coordinator, {"skills": sources, "visibility": {"enabled": visibility}})
    tool = coordinator.mounted_tools["load_skill"]
    reader = AsyncMock()
    reader.read_skill.return_value = TEXT
    coordinator.register_capability("skills.mcp_source", reader)
    await coordinator.hooks.emit("provider:request", {})
    assert tool.skills["shared"].description == ("Remote text" if remote_first else "local")
    assert coordinator.get_capability("skills_discovery").find("shared") is tool.skills["shared"]
    info = await tool.execute({"info": "shared"})
    loaded = await tool.execute({"skill_name": "shared"})
    assert info.success and loaded.success
    if remote_first:
        assert info.output["path"] is None
        assert loaded.output["skill_directory"] is None
        assert loaded.output["source"] == _source()
        assert loaded.output["trusted"] is False
        assert len(reader.read_skill.await_args_list) == 2
        assert not tool.loaded_skills  # No hook lifecycle activation
    else:
        assert len(reader.read_skill.await_args_list) == 1
    reader.read_skill.assert_awaited_with("approved-id", "skills://team/shared")


@pytest.mark.asyncio
async def test_mcp_missing_bridge_is_diagnostic_not_fallback(tmp_path):
    coordinator = MockCoordinator()
    await mount(coordinator, {"skills": [_source()]})
    result = await coordinator.mounted_tools["load_skill"].execute({"list": True})
    assert "skills.mcp_source" in result.output["source_errors"][0]["message"]
    assert not coordinator.mounted_tools["load_skill"].skills


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["changed", "removed", "denied"])
async def test_mcp_load_rechecks_integrity_and_host_authorization(change):
    coordinator = MockCoordinator()
    reader = AsyncMock()
    reader.read_skill.return_value = TEXT
    coordinator.register_capability("skills.mcp_source", reader)
    await mount(coordinator, {"skills": [_source()]})
    tool = coordinator.mounted_tools["load_skill"]
    assert (await tool.execute({"info": "shared"})).success
    if change == "changed":
        reader.read_skill.return_value = TEXT + "\nChanged"
    elif change == "removed":
        coordinator.capabilities.pop("skills.mcp_source")
    else:
        reader.read_skill.side_effect = RuntimeError("SECRET should not escape")
    result = await tool.execute({"skill_name": "shared"})
    assert not result.success
    assert "Reference body" not in str(result)
    assert "SECRET" not in str(result)


@pytest.mark.parametrize("source", [
    {"type": "mcp"},
    {**_source(), "sha256": "invalid"},
    {**_source(), "uri": "../local"},
    {**_source(), "uri": "https://user:secret@example.org/skill"},
    {**_source(), "server": "bad\nid"},
    {**_source(), "execution": True},
])
def test_mcp_config_invalid_before_read(source):
    with pytest.raises(ValueError):
        validate_mcp_source(source)


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [
    "context: fork", "hooks: {}", "auto-load: true", "auto_load: true",
    "allowed-tools: tool-bash", "agent: self", "model_role: fast",
    "metadata:\n  amplifier.completions: sidecar.json", "nested: true",
    "user-invocable: yes-please", "description: 42", "name: invalid/name",
])
async def test_mcp_rejects_unsupported_or_invalid_frontmatter(extra):
    text = f"---\nname: shared\ndescription: Text\n{extra}\n---\nBody"
    reader = AsyncMock()
    reader.read_skill.return_value = text
    with pytest.raises(ValueError):
        await read_mcp_skill(_source(text), reader)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "No frontmatter", "---\nname: shared\ndescription: Text\n---\n",
    "---\nname: shared\ndescription: Text\n---\n!`echo no`",
    "---\nname: shared\ndescription: Text\n---\n${SKILL_DIR}/companion",
    "x" * (MAX_SKILL_BYTES + 1),
])
async def test_mcp_rejects_nontext_semantics_and_oversize(text):
    reader = AsyncMock()
    reader.read_skill.return_value = text
    with pytest.raises(ValueError):
        await read_mcp_skill(_source(text), reader)


@pytest.mark.asyncio
async def test_mcp_never_interprets_body_includes_or_substitution():
    text = TEXT + "\n@other:skill $ARGUMENTS"
    coordinator = MockCoordinator()
    reader = AsyncMock()
    reader.read_skill.return_value = text
    coordinator.register_capability("skills.mcp_source", reader)
    await mount(coordinator, {"skills": [_source(text)]})
    result = await coordinator.mounted_tools["load_skill"].execute({"skill_name": "shared", "arguments": "REPLACE"})
    assert result.success
    assert "@other:skill $ARGUMENTS" in result.output["content"]
    assert "REPLACE" not in result.output["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ValueError("SECRET"), RuntimeError("SECRET"), TimeoutError("SECRET")])
async def test_bridge_errors_are_not_reflected(error):
    reader = AsyncMock()
    reader.read_skill.side_effect = error
    with pytest.raises(ValueError, match="Host MCP skill read failed") as exc:
        await read_mcp_skill(_source(), reader)
    assert "SECRET" not in str(exc.value)


@pytest.mark.asyncio
async def test_concurrent_first_use_waits_for_same_discovery():
    coordinator = MockCoordinator()
    entered, release = asyncio.Event(), asyncio.Event()

    async def read(server, uri):
        entered.set()
        await release.wait()
        return TEXT

    reader = AsyncMock()
    reader.read_skill.side_effect = read
    coordinator.register_capability("skills.mcp_source", reader)
    await mount(coordinator, {"skills": [_source()]})
    tool = coordinator.mounted_tools["load_skill"]
    first = asyncio.create_task(tool.execute({"info": "shared"}))
    await entered.wait()
    second = asyncio.create_task(tool.execute({"info": "shared"}))
    release.set()
    results = await asyncio.gather(first, second)
    assert all(result.success for result in results)
    assert reader.read_skill.await_count == 1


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
async def test_cleanup_before_first_request_unregisters_deferred_sources():
    coordinator = MockCoordinator()
    reader = AsyncMock()
    coordinator.register_capability("skills.mcp_source", reader)
    cleanup = await mount(coordinator, {"skills": [_source()]})
    await cleanup()
    await coordinator.hooks.emit("provider:request", {})
    reader.read_skill.assert_not_awaited()


@pytest.mark.asyncio
async def test_discovery_listener_can_load_without_resolution_deadlock():
    coordinator = MockCoordinator()
    reader = AsyncMock()
    reader.read_skill.return_value = TEXT
    coordinator.register_capability("skills.mcp_source", reader)
    await mount(coordinator, {"skills": [_source()]})
    tool = coordinator.mounted_tools["load_skill"]
    results = []

    async def on_discovery(event, data):
        results.append(await tool.execute({"skill_name": "shared"}))

    coordinator.hooks.on("skills:discovered", on_discovery)
    async with asyncio.timeout(1):
        await coordinator.hooks.emit("provider:request", {})
    assert len(results) == 1 and results[0].success


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [b"bytes", {"text": TEXT}, None])
async def test_mcp_rejects_binary_and_structured_reader_payloads(payload):
    reader = AsyncMock()
    reader.read_skill.return_value = payload
    with pytest.raises(ValueError, match="must be text"):
        await read_mcp_skill(_source(), reader)