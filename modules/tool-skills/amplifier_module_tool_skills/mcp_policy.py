"""Shared MCP skill acting-window policy; hosts supply identity, consent and storage.

No network, filesystem store, UI or generic permission framework lives here. The
host validates its actual observed manifests and source/account binding. Concrete
execution adapters call guard_tool/guard_resource; advisory hooks are insufficient.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import weakref
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from .mcp_skills import SkillEntry, SkillSourceError, _uri, _within, parse_entry, validate_server

POLICY_CAPABILITY = "mcp.skills_policy"
RESOURCE_GUARD_CAPABILITY = "mcp.skills_resource_guard"
EXECUTOR_GUARD_CAPABILITY = "mcp.skills_guard_executor"
INSTALLATION_CAPABILITY = "mcp.skills_enforcement"


class SourceUnavailable(PermissionError):
    """The held text survives, but its live source cannot be verified."""


@dataclass(frozen=True)
class ToolEffect:
    """Trusted host classification, NEVER read from model-supplied effect flags.

    Unknown/custom tools should be classified as execute unless the host can
    positively identify a safe read or an independently guarded remote resource.
    delegate requires the host's context-propagating child installer.
    """

    kind: Literal["read", "execute", "delegate", "resource"]
    server: str | None = None
    uri: str | None = None


@dataclass(frozen=True)
class _Scope:
    entry: SkillEntry
    source_binding: str

    @property
    def key(self) -> str:
        return json.dumps([self.entry.server, self.entry.uri, self.entry.binding, self.source_binding], separators=(",", ":"))

    def record(self) -> dict[str, Any]:
        return {"server": self.entry.server, "entry": self.entry.wire(),
                "binding": self.entry.binding, "source_binding": self.source_binding}


@dataclass
class _Authority:
    """Shared across context-inheriting children so revocation is not a copy."""

    observed: dict[tuple[str, str], _Scope] = field(default_factory=dict)
    # Remembers that this origin had explicit consent, never grants permission.
    # Keep it after revocation so replacement manifests cannot look like first loads.
    approval_origins: set[tuple[str, str]] = field(default_factory=set)
    revoked: set[str] = field(default_factory=set)
    grants: dict[str, set[str]] = field(default_factory=lambda: {"execution": set(), "activation": set()})
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    consent_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    participants: Any = field(default_factory=weakref.WeakSet)
    revision: int = 0
    persistence_failed: bool = False


async def _await(value):
    return await value if inspect.isawaitable(value) else value


class SkillPolicy:
    """Host-neutral policy for one context, optionally sharing a parent's authority.

    validate_source(server, entry, binding) returns the host's opaque current
    configuration/account identity after checking that this exact manifest was
    observed from that connection. It must not trust worker/model fields alone.
    request_consent(request) returns literal True only after explicit user consent
    for this named skill/content/action; source inclusion or Full access is not it.
    save_state(snapshot) persists to the existing host session state. initial_state
    must come from that trusted store, never session metadata supplied by a model.
    """

    def __init__(
        self, *, validate_source: Callable[..., str | Awaitable[str]],
        request_consent: Callable[[dict[str, Any]], bool | Awaitable[bool]] | None = None,
        save_state: Callable[[dict[str, Any]], Any] | None = None,
        initial_state: Mapping[str, Any] | None = None,
        reuse_grants: bool = True,
    ):
        self.validate_source = validate_source
        self.request_consent = request_consent
        self.save_state = save_state
        self._authority = _Authority()
        self._authority.participants.add(self)
        self._active: dict[str, _Scope] = {}
        self._enforced = False
        self._children_enforced = False
        if initial_state is not None:
            self._restore(initial_state)
            if not reuse_grants:
                for grants in self._authority.grants.values():
                    grants.clear()
                self._authority.revision += 1

    @property
    def authority_revision(self) -> int:
        """Monotonic host-only dispatch witness, not a grant or remote token."""
        return self._authority.revision

    def bind_enforcement(self, *, children_enforced: bool = False) -> None:
        """Trusted adapter calls AFTER installing concrete execution interception.

        children_enforced means context inheritance is installed BEFORE child
        initialization. Otherwise delegation while acting fails actionable.
        """
        self._enforced = True
        self._children_enforced = children_enforced

    def inherit_from(self, parent: SkillPolicy) -> None:
        """Before initialization, inherit context origins AND shared revocation.

        Only call when context is actually inherited. Clean children use a fresh
        policy. This transfers no permission to roots outside the host's scope.
        """
        if self._active or self._authority.observed:
            raise ValueError("Skill policy inheritance must precede child initialization")
        self._authority = parent._authority
        self._authority.participants.add(self)
        self._active = dict(parent._active)

    async def reconnect_parent(self, parent: SkillPolicy) -> None:
        """Rejoin a restored in-process child without importing stale grants.

        Before installing enforcement, union child-added and currently inherited
        origins, adopt live parent authority, and conservatively merge revocation.
        An independently resumed cold child must use reuse_grants=False unless
        its host has an authoritative family store/arbiter.
        """
        if self._enforced or len(self._authority.participants) > 1:
            raise ValueError("Reconnect a restored child before initialization or sharing it")
        old = self._authority
        async with parent._authority.lock:
            self._authority = parent._authority
            self._authority.participants.add(self)
            for identity, scope in old.observed.items():
                self._authority.observed.setdefault(identity, scope)
            self._authority.revoked.update(old.revoked)
            self._authority.approval_origins.update(old.approval_origins)
            for grants in self._authority.grants.values():
                grants.difference_update(self._authority.revoked)
            self._authority.persistence_failed |= old.persistence_failed
            self._active.update(parent._active)
            self._authority.revision = max(self._authority.revision, old.revision) + 1
            await self._persist()

    def export_state(self) -> dict[str, Any]:
        authority = self._authority
        known = {scope.key for scope in authority.observed.values()} | set(self._active)
        return {
            "version": 1,
            "authority_revision": authority.revision,
            "observed": [scope.record() for _, scope in sorted(authority.observed.items())],
            "active": [scope.record() for _, scope in sorted(self._active.items())],
            "approval_origins": [list(identity) for identity in sorted(authority.approval_origins)],
            "revoked": sorted(authority.revoked),
            "grants": {kind: sorted(keys & known) for kind, keys in authority.grants.items()},
        }

    def _restore(self, state: Mapping[str, Any]) -> None:
        if state.get("version") != 1:
            raise ValueError("Unsupported MCP skill policy state version")
        revision = state.get("authority_revision", 0)
        if type(revision) is not int or revision < 0:
            raise ValueError("Invalid persisted MCP authority revision")
        self._authority.revision = revision
        known: set[str] = set()
        for field_name in ("observed", "active"):
            records = state.get(field_name)
            if not isinstance(records, list):
                raise ValueError("Invalid MCP skill policy state")
            for record in records:
                if not isinstance(record, dict):
                    raise ValueError("Invalid MCP skill scope")
                entry = parse_entry(record.get("server"), record.get("entry"))
                if record.get("binding") != entry.binding:
                    raise ValueError("Persisted MCP manifest binding changed")
                source_binding = record.get("source_binding")
                if not isinstance(source_binding, str) or not source_binding:
                    raise ValueError("Persisted MCP source binding missing")
                scope = _Scope(entry, source_binding)
                known.add(scope.key)
                if field_name == "observed":
                    identity = (entry.server, entry.uri)
                    if identity in self._authority.observed:
                        raise ValueError("Duplicate persisted MCP origin")
                    self._authority.observed[identity] = scope
                else:
                    self._active[scope.key] = scope
        revoked, grants = state.get("revoked"), state.get("grants")
        if not isinstance(revoked, list) or not all(isinstance(k, str) for k in revoked):
            raise ValueError("Invalid persisted MCP revocation set")
        if not isinstance(grants, dict) or set(grants) != {"execution", "activation"}:
            raise ValueError("Invalid persisted MCP skill grants")
        self._authority.revoked = set(revoked)
        for kind, values in grants.items():
            if not isinstance(values, list) or any(not isinstance(k, str) or k not in known for k in values):
                raise ValueError("MCP grant has no matching persisted manifest")
            self._authority.grants[kind] = set(values) - self._authority.revoked
        origins = state.get("approval_origins")
        if origins is None:
            # Version-1 snapshots predate this consent-history marker. Existing
            # grants prove prior consent; revoked keys conservatively require
            # renewal because old snapshots did not retain the revocation cause.
            origins = []
            for key in set(revoked).union(*grants.values()):
                try:
                    parts = json.loads(key)
                except (ValueError, TypeError):
                    continue
                if isinstance(parts, list) and len(parts) == 4:
                    origins.append(parts[:2])
        if not isinstance(origins, list):
            raise ValueError("Invalid persisted MCP approval origins")
        for identity in origins:
            if not isinstance(identity, list) or len(identity) != 2:
                raise ValueError("Invalid persisted MCP approval origin")
            server, uri = identity
            validate_server(server)
            _uri(uri)
            self._authority.approval_origins.add((server, uri))

    async def _persist(self) -> None:
        try:
            for participant in tuple(self._authority.participants):
                if participant.save_state is not None:
                    await _await(participant.save_state(participant.export_state()))
        except BaseException:
            # No permission may be used after an uncertain durable grant write.
            self._authority.persistence_failed = True
            raise

    def _ready(self) -> None:
        if not self._enforced:
            raise PermissionError("MCP skill execution enforcement is unavailable in this host; install its concrete tool and child adapters")
        if self._authority.persistence_failed:
            raise PermissionError("MCP skill permission persistence failed; restore verified host state before continuing")

    async def _source(self, entry: SkillEntry) -> str:
        result = await _await(self.validate_source(entry.server, entry.wire(), entry.binding))
        if not isinstance(result, str) or not result:
            raise PermissionError("MCP skill source is not currently admitted under its observed connection/account")
        return result

    def _revoke(self, scope: _Scope) -> None:
        authority = self._authority
        changed = scope.key not in authority.revoked or any(
            scope.key in keys for keys in authority.grants.values())
        authority.revoked.add(scope.key)
        for keys in authority.grants.values():
            keys.discard(scope.key)
        authority.revision += int(changed)

    async def observe(self, server: str, entry: dict[str, Any], binding: str) -> None:
        parsed = parse_entry(server, entry)
        if parsed.binding != binding:
            raise PermissionError("MCP skill manifest binding does not match its content")
        source_binding = await self._source(parsed)
        async with self._authority.lock:
            identity = (server, parsed.uri)
            scope = _Scope(parsed, source_binding)
            prior = self._authority.observed.get(identity)
            if prior is not None and prior.key == scope.key:
                return
            if prior is not None and prior.key != scope.key:
                self._revoke(prior)
            if identity in self._authority.approval_origins:
                # Re-prompt before loading a replacement for previously approved
                # content, not merely before its eventual code execution.
                # Discovery still never prompts, and unapproved origins remain
                # prompt-free. The marker survives invalidation and restart.
                self._revoke(scope)
            self._authority.observed[identity] = scope
            self._authority.revision += 1
            await self._persist()

    def _observed(self, server: str, uri: str, binding: str) -> _Scope:
        scope = self._authority.observed.get((server, uri))
        if scope is None or scope.entry.binding != binding:
            raise PermissionError("MCP skill was not observed at this manifest; refresh it through the configured source")
        return scope

    async def _current(self, scope: _Scope, *, allow_revoked: bool = False, historical: bool = False) -> None:
        self._ready()
        current = self._authority.observed.get((scope.entry.server, scope.entry.uri))
        if current is None or (current.key != scope.key and not historical) or (not allow_revoked and scope.key in self._authority.revoked):
            raise PermissionError("MCP skill changed or its grant was revoked; refresh and explicitly approve the current skill")
        try:
            source_binding = await self._source(scope.entry)
        except (PermissionError, ValueError) as exc:
            async with self._authority.lock:
                self._revoke(scope)
                await self._persist()
            raise SourceUnavailable("MCP skill source is no longer verifiable; retained text has no current grant") from exc
        if source_binding != scope.source_binding:
            async with self._authority.lock:
                self._revoke(scope)
                await self._persist()
            raise SourceUnavailable("MCP skill connection/account changed; refresh it and approve its current origin")
        current = self._authority.observed.get((scope.entry.server, scope.entry.uri))
        if current is None or (not historical and current.key != scope.key) or (not allow_revoked and scope.key in self._authority.revoked):
            raise PermissionError("MCP skill permissions changed while validating its source")

    async def check(self, server: str, skill_uri: str, binding: str, resource_uri: str) -> None:
        scope = self._observed(server, skill_uri, binding)
        # An observed entry is enough for initial verified content retrieval;
        # activation happens only after that read. No execution consent here.
        await self._current(scope, allow_revoked=True)
        scope.entry.file(resource_uri)
        # The module's final wire dispatch enforces cross-origin access. This
        # callback checks exact manifest admission, not execution permission.

    async def check_cached(self, server: str, skill_uri: str, binding: str, resource_uri: str) -> None:
        """A cached disclosure has no transport guard; enforce its origin here."""
        await self.check(server, skill_uri, binding, resource_uri)
        recheck = await self.guard_resource(server, resource_uri)
        recheck()

    async def _consent(self, kind: str, scope: _Scope, **extra) -> bool:
        if self.request_consent is None:
            raise PermissionError(
                f"MCP skill {scope.entry.key} requires explicit {kind} consent; this host has no consent handler"
            )
        request = {"kind": kind, "server": scope.entry.server, "uri": scope.entry.uri,
                   "binding": scope.entry.binding, "source_binding": scope.source_binding,
                   "entry": scope.entry.wire(), **copy.deepcopy(extra)}
        return await _await(self.request_consent(request)) is True

    async def _approve(self, kind: str, scope: _Scope, **extra) -> None:
        # Serialize consent dialogs only, never hold the mutation lock while a
        # human answers. Revocation during the dialog remains immediately live.
        async with self._authority.consent_lock:
            await self._approve_once(kind, scope, **extra)

    async def _approve_once(self, kind: str, scope: _Scope, **extra) -> None:
        historical = scope.key in self._active and kind == "execution"
        await self._current(scope, allow_revoked=True, historical=historical)
        async with self._authority.lock:
            if scope.key in self._authority.grants[kind] and scope.key not in self._authority.revoked:
                return
            revision = self._authority.revision
        current = self._authority.observed[(scope.entry.server, scope.entry.uri)]
        accepted = await self._consent(kind, scope, historical=current.key != scope.key, **extra)
        await self._current(scope, allow_revoked=True, historical=historical)
        async with self._authority.lock:
            if revision != self._authority.revision:
                raise PermissionError("MCP skill permissions changed during consent; try again with current state")
            if not accepted:
                raise PermissionError(f"MCP skill {kind} consent declined; no tool execution or nested activation occurred")
            self._authority.revoked.discard(scope.key)
            self._authority.grants[kind].add(scope.key)
            self._authority.approval_origins.add((scope.entry.server, scope.entry.uri))
            self._authority.revision += 1
            await self._persist()

    async def activate(self, server: str, entry: dict[str, Any], binding: str) -> None:
        parsed = parse_entry(server, entry)
        if parsed.binding != binding:
            raise PermissionError("MCP activation manifest does not match its binding")
        scope = self._observed(server, parsed.uri, binding)
        await self._current(scope, allow_revoked=True)
        # Nesting is structural, including when direct get bypasses listing. An
        # existing ancestor approval never substitutes for nested-skill consent.
        nested = False
        for other in self._authority.observed.values():
            if other.entry.server != server or other.entry.uri == parsed.uri:
                continue
            try:
                _within(other.entry.uri, parsed.uri)
                nested = True
                break
            except SkillSourceError:
                pass
        # History can arrive after this entry was observed (legacy restore,
        # resumed-child reconciliation, or consent for a still-active old entry).
        # Check it at activation too, not only when observing a replacement.
        renewal = (
            (server, parsed.uri) in self._authority.approval_origins
            and not any(scope.key in grants for grants in self._authority.grants.values())
        )
        if nested or scope.key in self._authority.revoked or renewal:
            await self._approve("activation", scope)
        revision = self._authority.revision
        async with self._authority.lock:
            if revision != self._authority.revision:
                raise PermissionError("MCP skill permissions changed before activation; load it again under current state")
            self._active[scope.key] = scope
            self._authority.revision += 1
            await self._persist()

    async def invalidate(self, server: str, skill_uri: str, binding: str) -> None:
        async with self._authority.lock:
            # An explicit invalidation is itself a new authority decision, even
            # when a previous source check already removed the same grant.
            self._authority.revision += 1
            scopes = {scope.key: scope for scope in self._authority.observed.values()}
            for participant in tuple(self._authority.participants):
                scopes.update(participant._active)
            for scope in scopes.values():
                if (scope.entry.server, scope.entry.uri, scope.entry.binding) == (server, skill_uri, binding):
                    self._revoke(scope)
            # A departed child can leave a shared historical grant; revoke by
            # its exact internal identity even without a live participant.
            keys = set().union(*self._authority.grants.values())
            for key in keys:
                if json.loads(key)[:3] == [server, skill_uri, binding]:
                    self._authority.revoked.add(key)
                    for grants in self._authority.grants.values():
                        grants.discard(key)
                    self._authority.revision += 1
            await self._persist()

    async def revoke(self, server: str, skill_uri: str, binding: str) -> None:
        """Trusted host UI entry point. Never remove the origin from context."""
        await self.invalidate(server, skill_uri, binding)

    async def grant(self, server: str, skill_uri: str, binding: str, *, kind: str = "execution") -> None:
        """Host UI may request consent; this method never bypasses that callback."""
        if kind not in {"execution", "activation"}:
            raise ValueError("Only content-bound execution/activation grants can persist")
        scope = self._observed(server, skill_uri, binding)
        await self._approve(kind, scope)

    async def guard_tool(self, tool_name: str, arguments: Mapping[str, Any], *, effect: ToolEffect) -> None:
        if not self._active:
            return
        self._ready()
        if not isinstance(effect, ToolEffect) or effect.kind not in {"read", "execute", "delegate", "resource"}:
            raise PermissionError("Host must classify this tool at its concrete execution boundary")
        if effect.kind == "read":
            return
        if effect.kind == "resource":
            if effect.server is None or effect.uri is None:
                raise PermissionError("Resource dispatch lacks its actual server and URI")
            await self.guard_resource(effect.server, effect.uri)
            return
        if effect.kind == "delegate":
            if not self._children_enforced:
                raise PermissionError("MCP skill origin cannot cross an unguarded child boundary; install the host's child adapter")
            # Even a clean child receives model-authored instructions which can
            # relay active skill text. Authorize that delegation here; do not
            # falsify the host's separate actual context-transfer witness.
        # No reliable model-command attribution exists: while skill text is in
        # context, execution requires explicit skill consent. This does NOT
        # disable unrelated tools or add per-command prompts once granted.
        scopes = tuple(self._active.values())
        unverifiable = []
        for scope in scopes:
            try:
                await self._approve("execution", scope, tool_name=tool_name)
            except SourceUnavailable:
                unverifiable.append(scope)
        # Historical text cannot be erased from context, but a departed source
        # need not permanently disable unrelated work. Explicit human consent
        # covers only this guarded operation, never persisted source authority.
        one_operation = set()
        async with self._authority.consent_lock:
            revision = self._authority.revision
            for scope in unverifiable:
                if scope.key not in self._active:
                    raise PermissionError("MCP skill context changed before retained-text consent")
                accepted = await self._consent(
                    "execution", scope, tool_name=tool_name, historical=True,
                    source_unverifiable=True, one_operation=True,
                )
                self._ready()
                if revision != self._authority.revision:
                    raise PermissionError("MCP skill permissions changed during consent")
                if not accepted:
                    raise PermissionError("MCP skill retained-text consent declined; no execution occurred")
                one_operation.add(scope.key)
        if {scope.key for scope in scopes} != set(self._active) or any(
            scope.key not in one_operation and (
                scope.key not in self._authority.grants["execution"]
                or scope.key in self._authority.revoked) for scope in scopes
        ):
            raise PermissionError("MCP skill permissions changed before tool execution")
        self._ready()

    async def guard_resource(self, server: str, uri: str) -> Callable[[], None]:
        """Final module dispatch guard; server identity comes from actual client.

        No token goes to a remote server. Cross-origin approvals are per call,
        never persisted. For same-origin held skill files, membership is exact.
        """
        validate_server(server)
        if not isinstance(uri, str) or not uri:
            raise PermissionError("Resource dispatch must identify its URI")
        revision = self._authority.revision

        def recheck():
            if revision != self._authority.revision:
                raise PermissionError("MCP skill scope changed before resource dispatch")
            if self._active:
                self._ready()

        if not self._active:
            return recheck
        self._ready()
        cross_origins = []
        for scope in tuple(self._active.values()):
            if scope.entry.server == server:
                continue
            unavailable = False
            try:
                await self._current(scope, allow_revoked=True, historical=True)
            except SourceUnavailable:
                unavailable = True
            cross_origins.append((scope, unavailable))
        # All automatic source-loss revocations settle before any human answer.
        # No subsequent await may silently absorb a newer authority decision.
        revision = self._authority.revision
        for scope, unavailable in cross_origins:
            if not await self._consent(
                "cross_origin", scope, target_server=server, resource_uri=uri,
                source_unverifiable=unavailable, one_operation=True,
            ):
                raise PermissionError("Cross-origin MCP resource consent declined")
            if not unavailable:
                await self._current(scope, allow_revoked=True, historical=True)
            if revision != self._authority.revision:
                raise PermissionError("MCP origins changed during cross-origin consent")
        same_origin_scopes = []
        for scope in tuple(self._active.values()):
            entry = scope.entry
            if entry.server != server:
                continue
            try:
                _within(entry.uri, uri)
            except SkillSourceError:
                continue  # Other same-server resources remain ordinary reads.
            same_origin_scopes.append(scope)
        if same_origin_scopes:
            # Root refresh is ordinary content retrieval, never activation. A
            # separately observed nested root must reach fresh activation
            # consent even when absent from the parent's held manifest.
            observed_root = self._authority.observed.get((server, uri))
            if observed_root is not None:
                await self._current(observed_root, allow_revoked=True)
                recheck()
                return recheck
            # Prefer the currently observed origin to an old held scope with
            # the same companion URI. Never substitute it for an old cached
            # disclosure: check/check_cached still require their exact scope.
            current = self._authority.observed
            ordered = sorted(same_origin_scopes, key=lambda s:
                             getattr(current.get((s.entry.server, s.entry.uri)), "key", None) != s.key)
            for scope in ordered:
                if any(resource.uri == uri for resource in scope.entry.resources):
                    await self._current(scope, allow_revoked=True, historical=True)
                    recheck()
                    return recheck
            raise PermissionError("Resource is not in an active held skill manifest; refresh and load the skill first")
        recheck()
        return recheck


async def install_policy(coordinator, policy: SkillPolicy, classify_tool: Callable[..., ToolEffect], *, children_enforced: bool = False):
    """Wrap already-mounted and future tools, without removing other wrappers.

    Call before initialize. The host must pass trusted classification of every
    concrete tool (unknown/effectful => execute), and install context inheritance
    before allowing delegation. Cleanup is host-lifecycle only, not model-callable.
    After installation, the synchronous mcp.skills_guard_executor(tool) capability
    applies this same idempotent guard to a raw tool before host/media wrappers
    capture its executor, including registration paths with an older mount handle.
    """
    existing = coordinator.get_capability(INSTALLATION_CAPABILITY)
    if existing is not None:
        if existing is not policy:
            raise ValueError("A different MCP skill policy is already installed")
        return
    original_mount = coordinator.mount
    tools = coordinator.get("tools") or {}
    wrapped_tools = {}

    def wrap(tool):
        if id(tool) in wrapped_tools:
            return wrapped_tools[id(tool)]
        original_execute = tool.execute

        async def execute(arguments):
            from amplifier_core import ToolResult
            try:
                effect = await _await(classify_tool(tool, arguments))
                await policy.guard_tool(tool.name, arguments, effect=effect)
            except PermissionError as exc:
                return ToolResult(success=False, error={"message": str(exc)})
            return await original_execute(arguments)

        try:
            tool.execute = execute
            result = tool
        except (AttributeError, TypeError) as exc:
            # A registry-only proxy leaves retained references unguarded.
            # Hosts with immutable executors need their own real dispatch
            # adapter; do not silently claim this installation succeeded.
            policy._enforced = False
            raise PermissionError("Cannot guard this tool's concrete executor; install a host execution adapter") from exc
        wrapped_tools[id(tool)] = result
        return result

    async def mount(kind, module, *args, **kwargs):
        if kind == "tools":
            module = wrap(module)
        return await original_mount(kind, module, *args, **kwargs)

    # Supported host-side coordinator facade. If it cannot be wrapped, fail
    # before publishing a policy capability or allowing remote activation.
    try:
        coordinator.mount = mount
    except (AttributeError, TypeError) as exc:
        raise PermissionError("This coordinator cannot install concrete future-tool enforcement") from exc
    for name, tool in list(tools.items()):
        await original_mount("tools", wrap(tool), name=name)
    policy.bind_enforcement(children_enforced=children_enforced)
    coordinator.register_capability(POLICY_CAPABILITY, policy)
    coordinator.register_capability(RESOURCE_GUARD_CAPABILITY, policy.guard_resource)
    coordinator.register_capability(EXECUTOR_GUARD_CAPABILITY, wrap)
    coordinator.register_capability(INSTALLATION_CAPABILITY, policy)
