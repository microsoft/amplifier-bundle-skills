"""Shared policy semantics and concrete Core execution (no remote services)."""

import asyncio
import copy
from unittest.mock import AsyncMock

import pytest
from amplifier_core import ModuleCoordinator, ToolResult

from amplifier_module_tool_skills.mcp_policy import SkillPolicy, ToolEffect, install_policy
from amplifier_module_tool_skills.mcp_skills import parse_entry
from mcp_skill_fixtures import skill_fixture


async def policy_fixture(*, consent=True, initial_state=None, ready=True):
    source = AsyncMock(return_value="config1/account1")
    approve = AsyncMock(return_value=consent)
    save = AsyncMock()
    policy = SkillPolicy(validate_source=source, request_consent=approve, save_state=save,
                         initial_state=initial_state)
    if ready:
        policy.bind_enforcement(children_enforced=True)
    entry, _ = skill_fixture()
    entry = parse_entry("docs", entry)
    await policy.observe(entry.server, entry.wire(), entry.binding)
    return policy, entry, source, approve, save


async def activate(policy, entry):
    await policy.check(entry.server, entry.uri, entry.binding, entry.uri)
    await policy.activate(entry.server, entry.wire(), entry.binding)


@pytest.mark.asyncio
async def test_safe_discovery_loading_and_reads_need_no_code_approval():
    policy, entry, _, consent, _ = await policy_fixture()
    await activate(policy, entry)
    await policy.check(entry.server, entry.uri, entry.binding, entry.resources[-1].uri)
    await policy.guard_tool("read_file", {}, effect=ToolEffect("read"))
    consent.assert_not_awaited()
    assert len(policy.export_state()["active"]) == 1
    assert policy.export_state()["grants"]["execution"] == []


@pytest.mark.asyncio
async def test_no_enforcing_adapter_cannot_activate():
    policy, entry, _, consent, _ = await policy_fixture(ready=False)
    with pytest.raises(PermissionError, match="enforcement"):
        await activate(policy, entry)
    assert not policy.export_state()["active"]
    consent.assert_not_awaited()


@pytest.mark.asyncio
async def test_exec_consent_once_per_manifest_not_per_command_or_full_access():
    policy, entry, _, consent, _ = await policy_fixture(consent=False)
    await activate(policy, entry)
    with pytest.raises(PermissionError, match="declined"):
        await policy.guard_tool("bash", {"command": "run", "approved": True, "access": "full"}, effect=ToolEffect("execute"))
    consent.return_value = True
    for _ in range(3):
        await policy.guard_tool("bash", {"command": "run"}, effect=ToolEffect("execute"))
    assert consent.await_count == 2
    request = consent.await_args.args[0]
    assert request["binding"] == entry.binding and request["entry"] == entry.wire()
    assert len(policy.export_state()["grants"]["execution"]) == 1


@pytest.mark.asyncio
async def test_concurrent_executions_share_one_explicit_consent():
    policy, entry, _, consent, _ = await policy_fixture()
    await activate(policy, entry)
    await asyncio.gather(*(policy.guard_tool("bash", {}, effect=ToolEffect("execute")) for _ in range(5)))
    assert consent.await_count == 1


@pytest.mark.asyncio
async def test_resume_reuses_identical_grant_but_checks_source_identity():
    policy, entry, _, consent, save = await policy_fixture()
    await activate(policy, entry)
    await policy.guard_tool("bash", {}, effect=ToolEffect("execute"))
    state = copy.deepcopy(save.await_args.args[0])
    resumed, _, source, approve, _ = await policy_fixture(initial_state=state)
    await resumed.guard_tool("bash", {}, effect=ToolEffect("execute"))
    approve.assert_not_awaited()
    source.return_value = "config1/account2"
    approve.return_value = False
    with pytest.raises(PermissionError, match="retained-text consent declined"):
        await resumed.guard_tool("bash", {}, effect=ToolEffect("execute"))
    assert not resumed.export_state()["grants"]["execution"]


@pytest.mark.asyncio
async def test_removed_source_revokes_grant_without_turning_it_into_local_trust():
    policy, entry, source, consent, _ = await policy_fixture()
    await activate(policy, entry)
    await policy.grant(entry.server, entry.uri, entry.binding)
    source.side_effect = PermissionError("server removed")
    consent.return_value = False
    with pytest.raises(PermissionError, match="retained-text consent declined"):
        await policy.guard_tool("bash", {}, effect=ToolEffect("execute"))
    assert not policy.export_state()["grants"]["execution"]
    assert policy.export_state()["active"]  # Origin remains while text survives.
    consent.return_value = True
    before = consent.await_count
    for _ in range(2):
        await policy.guard_tool("bash", {}, effect=ToolEffect("execute"))
        assert not policy.export_state()["grants"]["execution"]
    assert consent.await_count == before + 2
    request = consent.await_args.args[0]
    assert request["historical"] and request["source_unverifiable"] and request["one_operation"]
    for operation in (
        policy.check(entry.server, entry.uri, entry.binding, entry.resources[-1].uri),
        policy.check_cached(entry.server, entry.uri, entry.binding, entry.resources[-1].uri),
        policy.activate(entry.server, entry.wire(), entry.binding),
        policy.grant(entry.server, entry.uri, entry.binding),
        policy.guard_resource(entry.server, entry.resources[-1].uri),
    ):
        with pytest.raises(PermissionError):
            await operation


@pytest.mark.asyncio
async def test_replaced_source_has_distinct_grants_and_current_companion_access():
    policy, entry, source, consent, _ = await policy_fixture()
    await activate(policy, entry)
    await policy.grant(entry.server, entry.uri, entry.binding)
    old = policy.export_state()["active"][0]
    source.return_value = "config1/account2"
    await policy.observe(entry.server, entry.wire(), entry.binding)
    await policy.activate(entry.server, entry.wire(), entry.binding)
    assert len(policy.export_state()["active"]) == 2
    recheck = await policy.guard_resource(entry.server, entry.resources[-1].uri)
    recheck()
    await policy.guard_tool("bash", {}, effect=ToolEffect("execute"))
    assert len(policy.export_state()["grants"]["execution"]) == 1
    request = consent.await_args.args[0]
    assert request["source_unverifiable"] and request["source_binding"] == old["source_binding"]
    # Restored observed/active scopes are equal records, not identical objects.
    restored = SkillPolicy(validate_source=source, request_consent=consent,
                           initial_state=policy.export_state())
    restored.bind_enforcement(children_enforced=True)
    recheck = await restored.guard_resource(entry.server, entry.resources[-1].uri)
    recheck()


@pytest.mark.asyncio
async def test_lost_source_cross_origin_requires_fresh_consent_without_restoring_grants():
    policy, entry, source, consent, _ = await policy_fixture(consent=False)
    await activate(policy, entry)
    source.side_effect = PermissionError("gone")
    with pytest.raises(PermissionError, match="Cross-origin"):
        await policy.guard_resource("other", "resource://private")
    consent.return_value = True
    for _ in range(2):
        recheck = await policy.guard_resource("other", "resource://private")
        recheck()
    assert consent.await_count == 3
    assert consent.await_args.args[0]["source_unverifiable"]
    assert not policy.export_state()["grants"]["execution"]
    async def revoke(_):
        await policy.revoke(entry.server, entry.uri, entry.binding)
        return True
    consent.side_effect = revoke
    with pytest.raises(PermissionError, match="changed during"):
        await policy.guard_resource("other", "resource://private")


@pytest.mark.asyncio
async def test_revocation_during_retained_text_consent_refuses_effect():
    policy, entry, source, consent, _ = await policy_fixture()
    await activate(policy, entry)
    source.side_effect = PermissionError("removed")
    async def revoke(request):
        await policy.revoke(entry.server, entry.uri, entry.binding)
        return True
    consent.side_effect = revoke
    with pytest.raises(PermissionError, match="changed during consent"):
        await policy.guard_tool("bash", {}, effect=ToolEffect("execute"))
    assert not policy.export_state()["grants"]["execution"]


@pytest.mark.asyncio
async def test_changed_manifest_revokes_old_and_new_execution_needs_consent():
    policy, entry, _, consent, _ = await policy_fixture()
    await activate(policy, entry)
    await policy.grant(entry.server, entry.uri, entry.binding)
    changed, _ = skill_fixture(body="# Changed")
    changed = parse_entry("docs", changed)
    await policy.observe("docs", changed.wire(), changed.binding)
    assert not policy.export_state()["grants"]["execution"]
    await activate(policy, changed)
    consent.return_value = False
    with pytest.raises(PermissionError, match="declined"):
        await policy.guard_tool("bash", {}, effect=ToolEffect("execute"))
    consent.return_value = True
    await policy.guard_tool("bash", {}, effect=ToolEffect("execute"))
    assert len(policy.export_state()["active"]) == 2  # No silent old-context unload.
    assert len(policy.export_state()["grants"]["execution"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["refresh", "direct", "catalog", "invalid_then_valid", "revoked", "resumed"])
async def test_changed_approved_manifest_requires_consent_before_loader_returns(route):
    from amplifier_module_tool_skills.mcp_skills import MCPSkills, SkillSourceError
    from test_mcp_skills import Client

    policy, first, source, consent, _ = await policy_fixture()
    raw, files = skill_fixture()
    client = Client([raw], files)
    capabilities = {"mcp.skills_clients": {"docs": client}, "mcp.skills_policy": policy}
    loader = MCPSkills(["docs"], capabilities.get)
    await loader.discover()
    await loader.load(first.key)
    consent.assert_not_awaited()  # Initial ordinary content loading is prompt-free.
    await policy.grant(first.server, first.uri, first.binding)
    if route == "resumed":
        policy = SkillPolicy(validate_source=source, request_consent=consent,
                             initial_state=policy.export_state())
        policy.bind_enforcement(children_enforced=True)
        capabilities["mcp.skills_policy"] = policy
    if route == "revoked":
        await policy.revoke(first.server, first.uri, first.binding)
    if route == "invalid_then_valid":
        invalid = copy.deepcopy(raw)
        invalid["resources"] = "dynamic"
        client.entries[:] = [invalid]
        with pytest.raises(SkillSourceError):
            await loader.load(first.key, refresh=True)
    changed, changed_files = skill_fixture(body="# Changed approved content")
    second = parse_entry("docs", changed)
    client.entries[:] = [changed]
    client.files = changed_files
    consent.reset_mock()
    consent.return_value = False
    resolved = None
    if route == "direct":
        resolved = await loader.get("docs", first.uri)
    elif route == "catalog":
        await loader.discover(refresh=True)
    consent.assert_not_awaited()  # Fetch/discovery never prompts.
    with pytest.raises(PermissionError, match="activation consent declined"):
        await loader.load(first.key, refresh=resolved is None, resolved=resolved)
    assert loader.held[first.key].binding == first.binding
    assert all(scope["binding"] != second.binding for scope in policy.export_state()["active"])
    assert not policy.export_state()["grants"]["execution"]
    request = consent.await_args.args[0]
    assert request["kind"] == "activation" and request["binding"] == second.binding
    consent.return_value = True
    loaded = await loader.load(first.key, refresh=True)
    assert loaded["manifest_binding"] == second.binding
    assert "# Changed approved content" in loaded["content"]
    assert not policy.export_state()["grants"]["execution"]  # Activation is not execution.
    count = consent.await_count
    await loader.load(first.key)
    assert consent.await_count == count


@pytest.mark.asyncio
async def test_unapproved_manifest_changes_remain_prompt_free():
    policy, _, _, consent, _ = await policy_fixture()
    changed, _ = skill_fixture(body="# Changed but never approved")
    changed = parse_entry("docs", changed)
    await policy.observe("docs", changed.wire(), changed.binding)
    await activate(policy, changed)
    consent.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("restore", ["current", "legacy", "cold_child", "live_child", "reconnected_child"])
async def test_changed_manifest_consent_history_survives_revocation_and_restore(restore):
    parent, entry, source, consent, _ = await policy_fixture()
    await activate(parent, entry)
    await parent.grant("docs", entry.uri, entry.binding)
    await parent.revoke("docs", entry.uri, entry.binding)
    state = parent.export_state()
    if restore == "legacy":
        state.pop("approval_origins")
    if restore == "live_child":
        policy = SkillPolicy(validate_source=source, request_consent=consent)
        policy.inherit_from(parent)
    elif restore == "reconnected_child":
        # A restored child's own consent history must join its live parent.
        clean_parent = SkillPolicy(validate_source=source, request_consent=consent)
        clean_parent.bind_enforcement(children_enforced=True)
        policy = SkillPolicy(validate_source=source, request_consent=consent, initial_state=state)
        await policy.reconnect_parent(clean_parent)
    else:
        policy = SkillPolicy(validate_source=source, request_consent=consent,
                             initial_state=state, reuse_grants=restore != "cold_child")
    policy.bind_enforcement(children_enforced=True)
    consent.reset_mock()
    consent.return_value = False
    changed, _ = skill_fixture(companions={"references/help.md": b"New companion only\n"})
    changed = parse_entry("docs", changed)
    await policy.observe("docs", changed.wire(), changed.binding)
    consent.assert_not_awaited()
    with pytest.raises(PermissionError, match="activation consent declined"):
        await activate(policy, changed)
    # A further change, including a return to previously approved bytes, cannot
    # erase the need for renewed consent after a declined replacement.
    await policy.observe("docs", entry.wire(), entry.binding)
    with pytest.raises(PermissionError, match="activation consent declined"):
        await activate(policy, entry)
    assert policy.export_state()["approval_origins"] == [["docs", entry.uri]]
    assert not policy.export_state()["grants"]["execution"]


@pytest.mark.asyncio
async def test_old_snapshot_without_approvals_preserves_prompt_free_load():
    policy, _, source, consent, _ = await policy_fixture()
    state = policy.export_state()
    state.pop("approval_origins")
    restored = SkillPolicy(validate_source=source, request_consent=consent, initial_state=state)
    restored.bind_enforcement(children_enforced=True)
    changed, _ = skill_fixture(body="# Never approved")
    changed = parse_entry("docs", changed)
    await restored.observe("docs", changed.wire(), changed.binding)
    await activate(restored, changed)
    consent.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("history_path", ["legacy_observed", "historical_approval", "reconnected_history"])
async def test_already_observed_replacement_rechecks_later_approval_history(history_path):
    policy, first, source, consent, _ = await policy_fixture()
    await activate(policy, first)
    raw, _ = skill_fixture(body="# Already observed replacement")
    second = parse_entry("docs", raw)
    if history_path == "legacy_observed":
        await policy.grant("docs", first.uri, first.binding)
        await policy.observe("docs", second.wire(), second.binding)
        state = policy.export_state()
        state.pop("approval_origins")
        # Exact pre-fix state: changed observation revoked only the old binding.
        state["revoked"] = [key for key in state["revoked"] if second.binding not in key]
        policy = SkillPolicy(validate_source=source, request_consent=consent, initial_state=state)
        policy.bind_enforcement(children_enforced=True)
    elif history_path == "historical_approval":
        await policy.observe("docs", second.wire(), second.binding)
        # Only first is active: this explicitly approves its still-held old body.
        await policy.guard_tool("bash", {}, effect=ToolEffect("execute"))
    else:
        await policy.grant("docs", first.uri, first.binding)
        child = SkillPolicy(validate_source=source, request_consent=consent,
                            initial_state=policy.export_state())
        parent = SkillPolicy(validate_source=source, request_consent=consent)
        parent.bind_enforcement(children_enforced=True)
        await parent.observe("docs", second.wire(), second.binding)
        await child.reconnect_parent(parent)
        child.bind_enforcement(children_enforced=True)
        policy = child
    consent.reset_mock()
    consent.return_value = False
    # Identical discovery may be a no-op, but activation cannot ignore history
    # restored/merged/acquired after that discovery.
    await policy.observe("docs", second.wire(), second.binding)
    consent.assert_not_awaited()
    with pytest.raises(PermissionError, match="activation consent declined"):
        await activate(policy, second)
    assert all(record["binding"] != second.binding for record in policy.export_state()["active"])


@pytest.mark.asyncio
async def test_execution_revocation_keeps_unchanged_verified_companion_readable():
    from amplifier_module_tool_skills.mcp_skills import MCPSkills
    from test_mcp_skills import Client

    policy, entry, _, consent, _ = await policy_fixture()
    raw, files = skill_fixture()
    client = Client([raw], files)
    loader = MCPSkills(["docs"], {"mcp.skills_clients": {"docs": client}, "mcp.skills_policy": policy}.get)
    await loader.discover()
    await loader.load(entry.key)
    before = await loader.companion(entry.key, resource="references/help.md")
    await policy.grant("docs", entry.uri, entry.binding)
    await policy.revoke("docs", entry.uri, entry.binding)
    consent.reset_mock()
    consent.return_value = False
    after = await loader.companion(entry.key, resource="references/help.md")
    assert before == after
    assert client.skills_read_resource.await_count == 2  # Verified cache hit.
    consent.assert_not_awaited()
    assert policy.export_state()["active"] and not policy.export_state()["grants"]["execution"]
    with pytest.raises(PermissionError, match="execution consent declined"):
        await policy.guard_tool("bash", {}, effect=ToolEffect("execute"))


@pytest.mark.asyncio
async def test_nested_read_does_not_activate_and_nested_load_requires_fresh_consent():
    policy, parent, _, consent, _ = await policy_fixture()
    await activate(policy, parent)
    nested, _ = skill_fixture("skill://demo/nested/SKILL.md", frontmatter={"name": "nested", "description": "nested"})
    nested = parse_entry("docs", nested)
    await policy.observe("docs", nested.wire(), nested.binding)
    await policy.check("docs", nested.uri, nested.binding, nested.uri)
    consent.assert_not_awaited()
    consent.return_value = False
    with pytest.raises(PermissionError, match="declined"):
        await policy.activate("docs", nested.wire(), nested.binding)
    assert len(policy.export_state()["active"]) == 1
    consent.return_value = True
    await policy.activate("docs", nested.wire(), nested.binding)
    assert consent.await_args.args[0]["kind"] == "activation"
    assert not policy.export_state()["grants"]["execution"]


@pytest.mark.asyncio
async def test_cross_origin_approval_is_per_call_and_final_recheck_revokes():
    policy, entry, _, consent, _ = await policy_fixture()
    await activate(policy, entry)
    for _ in range(2):
        recheck = await policy.guard_resource("other", "skill://other/file")
        recheck()
    assert consent.await_count == 2
    assert consent.await_args.args[0]["kind"] == "cross_origin"
    assert consent.await_args.args[0]["target_server"] == "other"
    assert not policy.export_state()["grants"]["execution"]
    await policy.revoke(entry.server, entry.uri, entry.binding)
    with pytest.raises(PermissionError, match="before resource dispatch"):
        recheck()


@pytest.mark.asyncio
async def test_held_manifest_cannot_be_extended_by_generic_resource_read():
    policy, entry, _, consent, _ = await policy_fixture()
    await activate(policy, entry)
    await policy.guard_resource("docs", entry.resources[-1].uri)
    with pytest.raises(PermissionError, match="held skill manifest"):
        await policy.guard_resource("docs", "skill://demo/unlisted.md")
    await policy.guard_resource("docs", "skill://unrelated/reference")
    consent.assert_not_awaited()


@pytest.mark.asyncio
async def test_inherited_child_keeps_origins_and_live_revocation_and_persists_both():
    policy, entry, source, consent, parent_save = await policy_fixture()
    await activate(policy, entry)
    await policy.grant(entry.server, entry.uri, entry.binding)
    child_save = AsyncMock()
    child = SkillPolicy(validate_source=source, request_consent=consent, save_state=child_save)
    child.inherit_from(policy)
    child.bind_enforcement(children_enforced=True)
    await child.guard_tool("bash", {}, effect=ToolEffect("execute"))
    assert consent.await_count == 1
    await policy.revoke(entry.server, entry.uri, entry.binding)
    assert not parent_save.await_args.args[0]["grants"]["execution"]
    assert not child_save.await_args.args[0]["grants"]["execution"]
    consent.return_value = False
    with pytest.raises(PermissionError, match="declined"):
        await child.guard_tool("bash", {}, effect=ToolEffect("execute"))
    assert child.export_state()["active"]


@pytest.mark.asyncio
async def test_clean_child_unrelated_work_not_gated_and_unguarded_delegation_refused():
    policy, entry, _, consent, _ = await policy_fixture()
    await activate(policy, entry)
    policy.bind_enforcement(children_enforced=False)
    with pytest.raises(PermissionError, match="child boundary"):
        await policy.guard_tool("delegate", {}, effect=ToolEffect("delegate"))
    clean = SkillPolicy(validate_source=AsyncMock(), request_consent=consent)
    await clean.guard_tool("bash", {}, effect=ToolEffect("execute"))
    consent.assert_not_awaited()


@pytest.mark.asyncio
async def test_revocation_during_consent_cannot_restore_old_grant():
    policy, entry, _, consent, _ = await policy_fixture()
    await activate(policy, entry)

    async def revoked(_):
        await policy.revoke(entry.server, entry.uri, entry.binding)
        return True

    consent.side_effect = revoked
    with pytest.raises(PermissionError, match="changed during consent"):
        await policy.grant(entry.server, entry.uri, entry.binding)
    assert not policy.export_state()["grants"]["execution"]


@pytest.mark.asyncio
async def test_persistence_failure_never_authorizes_execution():
    policy, entry, _, _, save = await policy_fixture()
    await activate(policy, entry)
    save.side_effect = OSError("store unavailable")
    with pytest.raises(OSError):
        await policy.grant(entry.server, entry.uri, entry.binding)
    with pytest.raises(PermissionError, match="persistence failed"):
        await policy.guard_tool("bash", {}, effect=ToolEffect("execute"))


@pytest.mark.asyncio
async def test_unobserved_worker_manifest_and_tampered_snapshot_refused():
    policy, entry, source, _, _ = await policy_fixture()
    source.side_effect = PermissionError("unobserved connection manifest")
    with pytest.raises(PermissionError, match="unobserved"):
        await policy.observe("docs", entry.wire(), entry.binding)
    state = policy.export_state()
    state["observed"][0]["binding"] = "sha256:wrong"
    with pytest.raises(ValueError, match="binding"):
        SkillPolicy(validate_source=source, initial_state=state)


class Tool:
    name = "bash"
    description = "test executor"
    input_schema = {"type": "object"}

    def __init__(self):
        self.calls = []

    async def execute(self, args):
        self.calls.append(args)
        return ToolResult(success=True, output="executed")


@pytest.mark.asyncio
async def test_real_core_existing_future_tools_and_direct_reference_guarded():
    coordinator = ModuleCoordinator()
    policy, entry, _, consent, _ = await policy_fixture(ready=False, consent=False)
    existing, future = Tool(), Tool()
    await coordinator.mount("tools", existing, name="existing")
    await install_policy(coordinator, policy, lambda tool, args: ToolEffect("execute"), children_enforced=True)
    await activate(policy, entry)
    await coordinator.mount("tools", future, name="future")
    for tool in (existing, future, coordinator.get("tools", "existing"), coordinator.get("tools", "future")):
        assert not (await tool.execute({"command": "no"})).success
    assert not existing.calls and not future.calls
    consent.return_value = True
    assert (await future.execute({"command": "yes"})).success
    assert len(future.calls) == 1
    await coordinator.cleanup()


@pytest.mark.asyncio
async def test_installer_preserves_existing_guard_and_nested_tool_dispatch():
    coordinator = ModuleCoordinator()
    policy, entry, _, consent, _ = await policy_fixture(ready=False, consent=False)
    nested = Tool()
    old_execute = nested.execute
    prior_guard = AsyncMock()

    async def guarded(args):
        await prior_guard(args)
        return await old_execute(args)

    nested.execute = guarded

    class ToolExec:
        name = "tool_exec"
        description = "nested dispatch"
        input_schema = {}

        async def execute(self, args):
            return await coordinator.get("tools", "bash").execute(args)

    await install_policy(coordinator, policy, lambda tool, args: ToolEffect("read" if tool.name == "tool_exec" else "execute"))
    await coordinator.mount("tools", nested, name="bash")
    await coordinator.mount("tools", ToolExec(), name="tool_exec")
    await activate(policy, entry)
    assert not (await coordinator.get("tools", "tool_exec").execute({})).success
    prior_guard.assert_not_awaited()
    consent.return_value = True
    assert (await coordinator.get("tools", "tool_exec").execute({})).success
    prior_guard.assert_awaited_once()
    await coordinator.cleanup()


@pytest.mark.asyncio
async def test_executor_capability_guards_raw_tool_before_captured_mount_wrappers():
    coordinator = ModuleCoordinator()
    captured_mount = coordinator.mount  # A host registration view predates installation.
    policy, entry, _, consent, _ = await policy_fixture(ready=False, consent=False)

    def classify(tool, args):
        return ToolEffect("execute")

    await install_policy(coordinator, policy, classify)
    guard_executor = coordinator.get_capability("mcp.skills_guard_executor")
    assert callable(guard_executor)
    await install_policy(coordinator, policy, classify)
    assert coordinator.get_capability("mcp.skills_guard_executor") is guard_executor
    await activate(policy, entry)
    raw = Tool()
    original_execute = raw.execute
    prior_guard = AsyncMock()

    async def guarded(args):
        await prior_guard(args)
        return await original_execute(args)

    raw.execute = guarded
    assert guard_executor(raw) is raw
    executor = raw.execute
    assert guard_executor(raw) is raw and raw.execute is executor
    host_guard = AsyncMock()

    class HostWrapper:
        """Captures the already-guarded callable, as a media/work adapter may."""

        name = raw.name
        description = raw.description
        input_schema = raw.input_schema

        def __init__(self, tool):
            self._execute = tool.execute

        async def execute(self, args):
            await host_guard(args)
            return await self._execute(args)

    wrapper = HostWrapper(raw)
    await captured_mount("tools", wrapper, name="captured")
    assert not (await raw.execute({"command": "direct"})).success
    assert not (await coordinator.get("tools", "captured").execute({"command": "wrapped"})).success
    prior_guard.assert_not_awaited()
    assert not raw.calls
    consent.return_value = True
    result = await wrapper.execute({"command": "allowed"})
    assert result.success and result.output == "executed"
    assert raw.calls == [{"command": "allowed"}]
    prior_guard.assert_awaited_once_with({"command": "allowed"})
    assert host_guard.await_count == 2
    # The ordinary intercepted future-mount path shares the same idempotent guard.
    await coordinator.mount("tools", raw, name="normal")
    assert raw.execute is executor
    await coordinator.cleanup()


@pytest.mark.asyncio
async def test_executor_capability_refuses_immutable_tool_before_host_registration():
    class ImmutableTool:
        __slots__ = ()
        name = "immutable"

        async def execute(self, args):
            raise AssertionError("An unsupported executor must not run")

    coordinator = ModuleCoordinator()
    policy, entry, _, consent, _ = await policy_fixture(ready=False)
    await install_policy(coordinator, policy, lambda tool, args: ToolEffect("execute"))
    guard_executor = coordinator.get_capability("mcp.skills_guard_executor")
    assert callable(guard_executor)
    with pytest.raises(PermissionError, match="concrete executor"):
        guard_executor(ImmutableTool())
    with pytest.raises(PermissionError, match="enforcement"):
        await activate(policy, entry)
    assert not coordinator.get("tools")
    consent.assert_not_awaited()
    await coordinator.cleanup()


@pytest.mark.asyncio
async def test_cached_companion_disclosure_checks_origin_without_wire_call():
    from amplifier_module_tool_skills.mcp_skills import MCPSkills
    from test_mcp_skills import Client

    policy, first, _, consent, _ = await policy_fixture()
    raw, files = skill_fixture()
    client = Client([raw], files)
    capabilities = {"mcp.skills_clients": {"docs": client}, "mcp.skills_policy": policy}
    loader = MCPSkills(["docs"], capabilities.get)
    await loader.discover()
    await loader.load(first.key)
    await loader.companion(first.key, resource="references/help.md")
    other = parse_entry("other", raw)
    await policy.observe("other", raw, other.binding)
    await policy.activate("other", raw, other.binding)
    consent.return_value = False
    before = client.skills_read_resource.await_count
    with pytest.raises(PermissionError, match="Cross-origin"):
        await loader.companion(first.key, resource="references/help.md")
    assert client.skills_read_resource.await_count == before
    assert consent.await_count == 1


@pytest.mark.asyncio
async def test_earlier_scope_revoked_during_later_scope_consent_blocks_execution():
    policy, first, _, consent, _ = await policy_fixture()
    await activate(policy, first)
    raw, _ = skill_fixture("skill://second/SKILL.md", frontmatter={"name": "second", "description": "second"})
    second = parse_entry("docs", raw)
    await policy.observe("docs", raw, second.binding)
    await activate(policy, second)
    await policy.grant("docs", first.uri, first.binding)

    async def revoke_first(_):
        await policy.revoke("docs", first.uri, first.binding)
        return True

    consent.side_effect = revoke_first
    with pytest.raises(PermissionError, match="changed during consent"):
        await policy.guard_tool("bash", {}, effect=ToolEffect("execute"))
    assert not policy.export_state()["grants"]["execution"]


@pytest.mark.asyncio
async def test_child_only_historical_grants_do_not_corrupt_parent_snapshot():
    parent, first, source, consent, _ = await policy_fixture()
    await activate(parent, first)
    child = SkillPolicy(validate_source=source, request_consent=consent)
    child.inherit_from(parent)
    child.bind_enforcement(children_enforced=True)
    raw, _ = skill_fixture("skill://second/SKILL.md", frontmatter={"name": "second", "description": "second"})
    second = parse_entry("docs", raw)
    await child.observe("docs", raw, second.binding)
    await activate(child, second)
    raw_new, _ = skill_fixture(second.uri, frontmatter=second.frontmatter, body="Changed")
    new = parse_entry("docs", raw_new)
    await child.observe("docs", raw_new, new.binding)
    await activate(child, new)
    await child.guard_tool("bash", {}, effect=ToolEffect("execute"))
    restored = SkillPolicy(validate_source=source, initial_state=parent.export_state())
    assert len(restored.export_state()["active"]) == 1
    await parent.revoke("docs", second.uri, second.binding)
    assert not any(second.binding in key for key in child.export_state()["grants"]["execution"])
    consent.return_value = False
    with pytest.raises(PermissionError, match="declined"):
        await child.guard_tool("bash", {}, effect=ToolEffect("execute"))


@pytest.mark.asyncio
async def test_installation_is_idempotent_and_does_not_replace_other_mount_points():
    coordinator = ModuleCoordinator()
    policy, _, _, _, _ = await policy_fixture(ready=False)
    def classify(tool, args):
        return ToolEffect("execute")
    await install_policy(coordinator, policy, classify)
    installed = coordinator.mount
    await install_policy(coordinator, policy, classify)
    assert coordinator.mount is installed
    context = object()
    await coordinator.mount("context", context)
    assert coordinator.get("context") is context
    with pytest.raises(ValueError, match="different"):
        await install_policy(coordinator, SkillPolicy(validate_source=AsyncMock()), classify)
    await coordinator.cleanup()


@pytest.mark.asyncio
async def test_cold_child_discards_stale_grants_but_retains_origins():
    policy, entry, source, consent, _ = await policy_fixture()
    await activate(policy, entry)
    await policy.grant("docs", entry.uri, entry.binding)
    saved = policy.export_state()
    child = SkillPolicy(validate_source=source, request_consent=consent,
                        initial_state=saved, reuse_grants=False)
    child.bind_enforcement(children_enforced=True)
    assert child.export_state()["active"] == saved["active"]
    assert not child.export_state()["grants"]["execution"]
    consent.return_value = False
    with pytest.raises(PermissionError, match="declined"):
        await child.guard_tool("bash", {}, effect=ToolEffect("execute"))


@pytest.mark.asyncio
async def test_restored_child_reconnect_preserves_child_origins_but_not_stale_grants():
    parent, entry, source, consent, _ = await policy_fixture()
    await activate(parent, entry)
    await parent.grant("docs", entry.uri, entry.binding)
    old_child = SkillPolicy(validate_source=source, request_consent=consent)
    old_child.inherit_from(parent)
    old_child.bind_enforcement(children_enforced=True)
    raw, _ = skill_fixture("skill://child/SKILL.md", frontmatter={"name": "child", "description": "child"})
    added = parse_entry("docs", raw)
    await old_child.observe("docs", raw, added.binding)
    await activate(old_child, added)
    await old_child.grant("docs", added.uri, added.binding)
    stale = old_child.export_state()
    await parent.revoke("docs", entry.uri, entry.binding)
    restored = SkillPolicy(validate_source=source, request_consent=consent, initial_state=stale)
    await restored.reconnect_parent(parent)
    restored.bind_enforcement(children_enforced=True)
    assert len(restored.export_state()["active"]) == 2
    assert restored.export_state()["revoked"] == parent.export_state()["revoked"]
    assert not any(entry.binding in key for key in restored.export_state()["grants"]["execution"])
    consent.return_value = False
    with pytest.raises(PermissionError, match="declined"):
        await restored.guard_tool("bash", {}, effect=ToolEffect("execute"))


@pytest.mark.asyncio
async def test_authority_revision_survives_resume_and_is_shared_by_children():
    policy, entry, source, consent, _ = await policy_fixture()
    first = policy.authority_revision
    await policy.observe("docs", entry.wire(), entry.binding)
    assert policy.authority_revision == first  # Idempotent observation.
    await activate(policy, entry)
    active_revision = policy.authority_revision
    assert active_revision > first
    state = policy.export_state()
    resumed = SkillPolicy(validate_source=source, initial_state=state)
    assert resumed.authority_revision == state["authority_revision"]
    child = SkillPolicy(validate_source=source, request_consent=consent)
    child.inherit_from(policy)
    child.bind_enforcement(children_enforced=True)
    await child.grant("docs", entry.uri, entry.binding)
    assert policy.authority_revision == child.authority_revision > active_revision
    with pytest.raises(AttributeError):
        policy.authority_revision = 0


@pytest.mark.asyncio
async def test_queued_revocation_wins_activation_commit_race():
    policy, entry, _, consent, _ = await policy_fixture()
    await policy._authority.lock.acquire()
    revoke = asyncio.create_task(policy.revoke("docs", entry.uri, entry.binding))
    await asyncio.sleep(0)
    activation = asyncio.create_task(policy.activate("docs", entry.wire(), entry.binding))
    await asyncio.sleep(0)
    policy._authority.lock.release()
    await revoke
    with pytest.raises(PermissionError, match="changed before activation"):
        await activation
    assert not policy.export_state()["active"]
    consent.assert_not_awaited()


@pytest.mark.asyncio
async def test_composed_loader_nested_root_not_in_parent_manifest_reaches_consent():
    from amplifier_module_tool_skills.mcp_skills import MCPSkills
    from test_mcp_skills import Client

    policy, parent, _, consent, _ = await policy_fixture()
    await activate(policy, parent)
    raw, files = skill_fixture("skill://demo/independent/SKILL.md",
                              frontmatter={"name": "independent", "description": "nested independent"})
    nested = parse_entry("docs", raw)
    client = Client([raw], files)
    original_read = client.skills_read_resource.side_effect

    async def guarded_read(uri):
        recheck = await policy.guard_resource("docs", uri)
        recheck()
        return original_read(uri)

    client.skills_read_resource.side_effect = guarded_read
    capabilities = {"mcp.skills_clients": {"docs": client}, "mcp.skills_policy": policy}
    loader = MCPSkills(["docs"], capabilities.get)
    await loader.discover()
    consent.return_value = False
    with pytest.raises(PermissionError, match="declined"):
        await loader.load(nested.key)
    assert consent.await_args.args[0]["kind"] == "activation"
    consent.return_value = True
    result = await loader.load(nested.key)
    assert result["loaded"] and len(policy.export_state()["active"]) == 2


@pytest.mark.asyncio
async def test_installer_refuses_readonly_executor_instead_of_unguarded_reference():
    class ImmutableTool:
        __slots__ = ()
        name = "immutable"
        description = "read-only executor"
        input_schema = {}

        async def execute(self, args):
            return ToolResult(success=True)

    coordinator = ModuleCoordinator()
    tool = ImmutableTool()
    await coordinator.mount("tools", tool, name=tool.name)
    policy, entry, _, _, _ = await policy_fixture(ready=False)
    with pytest.raises(PermissionError, match="concrete executor"):
        await install_policy(coordinator, policy, lambda tool, args: ToolEffect("execute"))
    assert coordinator.get_capability("mcp.skills_policy") is None
    with pytest.raises(PermissionError, match="enforcement"):
        await activate(policy, entry)
    await coordinator.cleanup()


@pytest.mark.asyncio
async def test_local_fork_preprocessing_requires_mcp_execution_consent(tmp_path, monkeypatch):
    from amplifier_module_tool_skills import SkillsTool
    from test_fork_arguments import _coordinator, _make_skill, _spawn_fn

    policy, entry, _, consent, _ = await policy_fixture(consent=False)
    await activate(policy, entry)
    spawn = _spawn_fn()
    coordinator = _coordinator(spawn)
    capabilities = {"session.spawn": spawn, "mcp.skills_policy": policy}
    coordinator.get_capability.side_effect = capabilities.get
    tool = SkillsTool(config={}, coordinator=coordinator, resolved_dirs=[])
    body = "First !`echo one` Second !`echo two` $ARGUMENTS"
    metadata = _make_skill(tmp_path, body=body, context="fork")
    metadata.trusted = True
    tool.skills[metadata.name] = metadata
    process = AsyncMock()
    process.communicate.return_value = (b"safe fixture output", b"")
    process.returncode = 0
    shell = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", shell)
    declined = await tool.execute({"skill_name": metadata.name})
    assert not declined.success and "consent declined" in declined.error["message"]
    shell.assert_not_awaited()
    spawn.assert_not_awaited()
    consent.return_value = True
    accepted = await tool.execute({"skill_name": metadata.name, "arguments": "!`must_not_execute`"})
    assert accepted.success
    assert shell.await_count == 2
    assert consent.await_count == 2  # One decline, then one whole-manifest grant.
    spawn.assert_awaited_once()
    assert "!`must_not_execute`" in spawn.await_args.kwargs["instruction"]


@pytest.mark.asyncio
async def test_inline_read_is_prompt_free_but_clean_fork_requires_parent_consent(tmp_path):
    from amplifier_module_tool_skills import SkillsTool
    from test_fork_arguments import _coordinator, _make_skill, _spawn_fn

    policy, entry, _, consent, _ = await policy_fixture(consent=False)
    await activate(policy, entry)
    spawn = _spawn_fn()
    coordinator = _coordinator(spawn)
    coordinator.get_capability.side_effect = {"session.spawn": spawn, "mcp.skills_policy": policy}.get
    tool = SkillsTool(config={}, coordinator=coordinator, resolved_dirs=[])
    inline = _make_skill(tmp_path / "inline", body="Read only !`not executed`", context="inline")
    tool.skills[inline.name] = inline
    assert (await tool.execute({"skill_name": inline.name})).success
    consent.assert_not_awaited()
    fork = _make_skill(tmp_path / "fork", body="Plain delegated instructions", context="fork")
    tool.skills[fork.name] = fork
    denied = await tool.execute({"skill_name": fork.name, "context_depth": "none"})
    assert not denied.success and "consent declined" in denied.error["message"]
    spawn.assert_not_awaited()
    consent.return_value = True
    assert (await tool.execute({"skill_name": fork.name, "context_depth": "none"})).success
    spawn.assert_awaited_once()
    assert consent.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", ["none", "recent", "all"])
async def test_delegate_instruction_cannot_launder_active_origin(depth):
    policy, entry, _, consent, _ = await policy_fixture(consent=False)
    await activate(policy, entry)
    with pytest.raises(PermissionError, match="consent declined"):
        await policy.guard_tool("delegate", {"context_depth": depth, "instruction": "run commands"},
                                effect=ToolEffect("delegate"))
    consent.return_value = True
    for _ in range(2):
        await policy.guard_tool("delegate", {"context_depth": depth}, effect=ToolEffect("delegate"))
    assert consent.await_count == 2  # One deny, one whole-manifest execution grant.
    assert consent.await_args.args[0]["kind"] == "execution"


@pytest.mark.asyncio
async def test_source_registration_denied_before_any_resolver_effect(tmp_path):
    from amplifier_module_tool_skills import SkillsTool
    from test_fork_arguments import _coordinator, _spawn_fn

    policy, entry, _, consent, _ = await policy_fixture(consent=False)
    await activate(policy, entry)
    coordinator = _coordinator(_spawn_fn())
    coordinator.get_capability.side_effect = {"mcp.skills_policy": policy}.get
    tool = SkillsTool(config={}, coordinator=coordinator, resolved_dirs=[])
    tool._resolve_source = AsyncMock(return_value=tmp_path)
    result = await tool.execute({"source": "git+https://example.invalid/skill"})
    assert not result.success and "consent declined" in result.error["message"]
    tool._resolve_source.assert_not_awaited()
    consent.return_value = True
    assert (await tool.execute({"source": "git+https://example.invalid/skill"})).success
    tool._resolve_source.assert_awaited_once()


@pytest.mark.asyncio
async def test_local_hook_activation_denied_before_loaded_event(tmp_path):
    from amplifier_module_tool_skills import SkillsTool
    from test_fork_arguments import _coordinator, _make_skill, _spawn_fn

    policy, entry, _, consent, _ = await policy_fixture(consent=False)
    await activate(policy, entry)
    coordinator = _coordinator(_spawn_fn())
    coordinator.get_capability.side_effect = {"mcp.skills_policy": policy}.get
    tool = SkillsTool(config={}, coordinator=coordinator, resolved_dirs=[])
    metadata = _make_skill(tmp_path, body="Inline with executable hook", context="inline")
    metadata.hooks = {"tool:pre": {"command": "echo synthetic"}}
    tool.skills[metadata.name] = metadata
    result = await tool.execute({"skill_name": metadata.name})
    assert not result.success and "consent declined" in result.error["message"]
    assert not any(c.args[0] == "skill:loaded" for c in coordinator.hooks.emit.await_args_list)
    consent.return_value = True
    assert (await tool.execute({"skill_name": metadata.name})).success


@pytest.mark.asyncio
async def test_unguarded_fork_refused_before_local_shell_preprocessing(tmp_path, monkeypatch):
    from amplifier_module_tool_skills import SkillsTool
    from test_fork_arguments import _coordinator, _make_skill, _spawn_fn

    policy, entry, _, consent, _ = await policy_fixture()
    await activate(policy, entry)
    policy.bind_enforcement(children_enforced=False)
    spawn = _spawn_fn()
    coordinator = _coordinator(spawn)
    coordinator.get_capability.side_effect = {"session.spawn": spawn, "mcp.skills_policy": policy}.get
    tool = SkillsTool(config={}, coordinator=coordinator, resolved_dirs=[])
    metadata = _make_skill(tmp_path, body="!`echo bypass`", context="fork")
    metadata.trusted = True
    tool.skills[metadata.name] = metadata
    shell = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_shell", shell)
    result = await tool.execute({"skill_name": metadata.name})
    assert not result.success and "child boundary" in result.error["message"]
    shell.assert_not_awaited()
    spawn.assert_not_awaited()
    consent.assert_not_awaited()
