"""Amplifier tool for loading domain knowledge from skills.

Provides explicit skill discovery and loading capabilities.
Supports local directories and git URL sources for skills.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from amplifier_core import HookResult, ToolResult

try:
    from amplifier_foundation import RUNTIME_SKILL_OVERLAY_CAPABILITY
except ImportError:  # foundation not installed in all deployment configs
    RUNTIME_SKILL_OVERLAY_CAPABILITY = "runtime_skill_overlay"  # type: ignore[assignment]

from amplifier_module_tool_skills import context_inheritance as ctx_inherit
from amplifier_module_tool_skills.discovery import (
    SkillMetadata,
    discover_skills,
    discover_skills_multi_source,
    extract_skill_body,
    get_default_skills_dirs,
    parse_skill_frontmatter,
)
from amplifier_module_tool_skills.model_resolver import resolve_skill_model
from amplifier_module_tool_skills.mcp_skills import MCPSkills, SkillSourceError, validate_server
from amplifier_module_tool_skills.preprocessing import preprocess
from amplifier_module_tool_skills.sources import (
    configured_skills_cache_dir,
    default_skills_cache_dir,
    is_remote_source,
    resolve_skill_source,
    resolve_skill_sources,
)

if TYPE_CHECKING:
    from amplifier_core import ModuleCoordinator

logger = logging.getLogger(__name__)


def _is_bundle_namespace_selector(source: str) -> bool:
    """Return True for safe @bundle:relpath selectors (excluding @user:, @project:, drive paths, and traversal)."""
    if not source.startswith("@") or ":" not in source:
        return False
    namespace, rel = source[1:].split(":", 1)
    # Exclude empty/reserved prefixes, path separators, and 1-char Windows drive letters (@C:\...).
    if len(namespace) <= 1 or namespace in ("user", "project"):
        return False
    if "/" in namespace or "\\" in namespace:
        return False
    normalized_rel = rel.replace("\\", "/")
    if normalized_rel.startswith("/") or ":" in normalized_rel or ".." in Path(normalized_rel).parts:
        return False
    return True


def _path_in_roots(path: Path, roots: tuple[Path, ...]) -> bool:
    """Return True (fail-closed) if path resolves inside roots or cannot be resolved."""
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return True
    return any(resolved.is_relative_to(root) for root in roots)


def _remote_cache_roots(config: dict[str, Any], *, include_source_store: bool = True) -> tuple[Path, ...]:
    """Return resolved cache roots where remote skill checkouts may reside."""
    roots = [default_skills_cache_dir().resolve()]
    configured = configured_skills_cache_dir(config)
    if configured is not None:
        roots.append(configured.resolve())
    if include_source_store:
        source_store = os.environ.get("AMPLIFIER_SOURCE_STORE")
        if source_store:
            roots.append(Path(source_store).expanduser().resolve())
    return tuple(roots)


@dataclass
class _SourceSlot:
    """Keep a configured source's position even when its resolver arrives late."""

    source: str | dict[str, str]
    path: Path | None = None
    skills: dict[str, SkillMetadata] = field(default_factory=dict)
    runtime_registered: bool = False
    untrusted_roots: tuple[Path, ...] = ()

    def discover(self) -> None:
        if self.path is None:
            return
        self.skills = discover_skills(self.path)
        for metadata in self.skills.values():
            metadata.runtime_registered = self.runtime_registered
            metadata.hook_source_selector = self.source if isinstance(self.source, str) else None
        if isinstance(self.source, str) and is_remote_source(self.source):
            for metadata in self.skills.values():
                metadata.source = self.source
                metadata.trusted = False
        elif self.untrusted_roots:
            for metadata in self.skills.values():
                if _path_in_roots(metadata.path, self.untrusted_roots):
                    metadata.trusted = False


def _detect_fork_session(coordinator: "ModuleCoordinator") -> bool:
    """Detect whether this session is a forked-skill child session.

    Two paths, reflecting the two contexts the question can be asked in:

    * In-session (capability): set on this coordinator by a previous mount,
      a sibling module, or a test harness.
    * Cross-session (config): set by the parent's ``_execute_fork`` into
      ``session.metadata``, which ``spawn_sub_session`` copies verbatim into
      the child's config. Capabilities do NOT cross the spawn boundary — each
      child coordinator starts fresh by design — so metadata is the only
      propagation mechanism parent → child.

    ``session.metadata`` is expected to be a dict but user-supplied config can
    put anything there, so a cheap ``isinstance`` guard keeps this robust.
    """
    if coordinator.get_capability("skills.fork_context"):
        return True
    metadata = coordinator.config.get("session", {}).get("metadata", {})
    return isinstance(metadata, dict) and bool(
        metadata.get("is_forked_skill_session", False)
    )


async def _resolve_skill_sources(
    config: dict[str, Any],
    coordinator: "ModuleCoordinator",
    source_origins: dict[Path, str] | None = None,
    source_slots: list[_SourceSlot] | None = None,
) -> tuple[list[Path], list[str]]:
    """Resolve skill sources from config, handling local paths, git URLs, and @-mentions.

    Priority order:
    1. 'skills' config (new format - supports git URLs and @namespace:path)
    2. 'skills_dirs' config (legacy - local paths only)
    3. 'skills_dir' config (legacy - single local path)
    4. Global settings via coordinator.config
    5. Default directories

    ``@namespace:path`` sources resolve through the ``mention_resolver``
    capability, which the app layer registers AFTER modules mount (see
    amplifier-foundation ``bundle/_prepared.py``: ``session.initialize()``
    runs mounts, ``mention_resolver`` is registered later). So unless a
    resolver is already present (embedding hosts, tests), @-sources are
    returned as *pending* for deferred one-shot resolution at the first
    ``provider:request`` — see ``mount()`` and
    ``SkillsTool.resolve_pending_mention_sources()``.

    Args:
        config: Tool configuration dict.
        coordinator: Module coordinator for accessing global config.
        source_origins: Optional output mapping preserving remote URLs after
            they resolve to local cache directories.

    Returns:
        Tuple of (resolved local directory paths, pending @-mention sources).
    """
    sources: list[str | dict[str, str]] = []

    # 1. Check 'skills' config (new format - supports git URLs)
    if "skills" in config:
        skills_config = config["skills"]
        if isinstance(skills_config, str):
            sources = [skills_config]
        elif isinstance(skills_config, list):
            sources = list(skills_config)

    # 2. Check legacy 'skills_dirs' config
    elif "skills_dirs" in config:
        dirs = config["skills_dirs"]
        if isinstance(dirs, str):
            sources = [dirs]
        else:
            sources = list(dirs)

    # 3. Check legacy 'skills_dir' config
    elif "skills_dir" in config:
        sources = [config["skills_dir"]]

    # 4. Check global/project settings via coordinator
    elif coordinator:
        global_skills = coordinator.config.get("skills", {})
        if isinstance(global_skills, list):
            # Direct list format: skills: [url1, url2, ...]
            sources = list(global_skills)
        elif isinstance(global_skills, dict):
            # Dict format: skills: {sources: [...]} or skills: {dirs: [...]}
            if "sources" in global_skills:
                src = global_skills["sources"]
                sources = [src] if isinstance(src, str) else list(src)
            elif "dirs" in global_skills:
                dirs = global_skills["dirs"]
                sources = [dirs] if isinstance(dirs, str) else list(dirs)

    # 5. Fall back to defaults if no sources configured
    if not sources:
        logger.debug("No skill sources configured, using defaults")
        sources = [str(path) for path in get_default_skills_dirs()]

    slots = source_slots if source_slots is not None else []
    for source in sources:
        if isinstance(source, dict):
            if set(source) != {"type", "server"} or source.get("type") != "mcp":
                raise ValueError("MCP skill source must contain exactly type=mcp and a host-assigned server")
            source = {"type": "mcp", "server": validate_server(source["server"])}
        elif not isinstance(source, str) or not source:
            raise ValueError("Skill sources must be nonempty paths, URLs or @mentions")
        slots.append(_SourceSlot(source))

    # Resolve local/git selectors in bulk (retains clone deduplication), then
    # put each result back in its ORIGINAL slot, not after the other types.
    filesystem = [s for s in sources if isinstance(s, str) and not s.startswith("@")]
    paths: dict[str, Path] = {}
    cache_dir = configured_skills_cache_dir(config)
    cache_options = {"cache_dir": cache_dir} if cache_dir is not None else {}
    if any(is_remote_source(s) for s in filesystem):
        await resolve_skill_sources(
            filesystem, source_origins=source_origins, source_paths=paths, **cache_options
        )
    else:
        for source in filesystem:
            path = Path(source).expanduser().resolve()
            if path.exists():
                paths[source] = path

    resolver = coordinator.get_capability("mention_resolver") if coordinator else None
    pending_mentions: list[str] = []
    for slot in slots:
        source = slot.source
        if isinstance(source, dict):
            continue  # Existing MCP clients mount separately; no connection/content fetch here.
        if source.startswith("@"):
            if resolver is None:
                pending_mentions.append(source)
                continue
            try:
                resolved_mention = resolver.resolve(source)
                if resolved_mention is None or not Path(resolved_mention).exists():
                    raise ValueError("did not resolve to an existing path")
                slot.path = Path(resolved_mention)
            except Exception as exc:
                logger.warning("Failed to resolve skill source %r: %s", source, exc)
        else:
            slot.path = paths.get(source)
    # Explicit failed sources never silently enable unconfigured defaults.
    return [slot.path for slot in slots if slot.path is not None], pending_mentions


async def mount(
    coordinator: "ModuleCoordinator", config: dict[str, Any] | None = None
) -> Callable[[], Coroutine[Any, Any, None]] | None:
    """Mount the skills tool.

    Args:
        coordinator: Module coordinator
        config: Tool configuration

    Configuration options:
        skills: List of skill sources (local paths, git URLs, or @namespace:path
            bundle references)
            Example: ["~/.amplifier/skills",
                      "git+https://github.com/org/skills@main",
                      "@mybundle:skills"]
            @namespace:path sources resolve through the mention_resolver
            capability, which is registered after modules mount — so their
            skills register at the FIRST provider:request (deferred one-shot
            resolution), not at mount time, unless a resolver is already
            present when mount runs.
        skills_dirs: Legacy alias for skills (local paths only)
        skills_dir: Legacy single directory option

    Returns:
        Async cleanup function that emits skill:unloaded events
    """
    config = config or {}
    logger.info(f"Mounting SkillsTool with config: {config}")

    # Declare observable events for hooks-logging auto-discovery
    obs_events = coordinator.get_capability("observability.events") or []
    obs_events.extend(
        [
            "skills:discovered",  # When skills are found during mount
            "skill:loaded",  # When skill loaded successfully (includes hooks config)
            "skill:unloaded",  # When skill is unloaded (for hook cleanup)
        ]
    )
    coordinator.register_capability("observability.events", obs_events)

    # Resolve skill sources (handles local paths, git URLs, and @-mentions)
    source_origins: dict[Path, str] = {}
    source_slots: list[_SourceSlot] = []
    _, pending_mentions = await _resolve_skill_sources(
        config, coordinator, source_origins, source_slots
    )

    tool = SkillsTool(config, coordinator, [])
    tool._source_slots = source_slots
    for slot in source_slots:
        slot.discover()
    tool._merge_source_slots()
    tool._pending_mention_sources = pending_mentions
    servers = [slot.source["server"] for slot in source_slots if isinstance(slot.source, dict)]
    if servers:
        tool._mcp = MCPSkills(servers, coordinator.get_capability)

    # Detect whether this session is a forked-skill child session. See the
    # _detect_fork_session helper docstring for why the marker lives in
    # session.metadata rather than in orchestrator_config or a capability.
    _is_forked_session = _detect_fork_session(coordinator)
    tool._is_forked_session = _is_forked_session
    if _is_forked_session:
        # Register as a capability so in-session observers/hooks can detect it cleanly.
        coordinator.register_capability("skills.fork_context", True)
        logger.debug(
            "SkillsTool: detected forked skill session — fork-context skills will be blocked"
        )

    await coordinator.mount("tools", tool, name=tool.name)
    logger.info(
        f"Mounted SkillsTool with {len(tool.skills)} skills from {len(tool.skills_dirs)} sources"
    )

    # Deferred @-mention source resolution. The mention_resolver capability is
    # registered by the app layer AFTER session.initialize() (which is when
    # mounts run) in both production session paths, so a mount-time
    # get_capability("mention_resolver") returns None in every path today.
    # Resolve @-sources one-shot at the first provider:request, by which point
    # the resolver exists. This hook is registered UNCONDITIONALLY (not inside
    # the visibility hook) so the fix works with visibility disabled.
    # Priority 10 < the visibility hook's default 20, so on the same first
    # request the merged skills are already visible in the injected index.
    _unregister_mention_holder: list[Any] = []
    if tool._pending_mention_sources:

        async def _resolve_mention_sources_once(
            event: str, data: dict[str, Any]
        ) -> HookResult:
            await tool.resolve_pending_sources()
            # One-shot: unregister after the first firing (best-effort; the
            # handler is also a no-op on subsequent calls once pending is empty).
            if _unregister_mention_holder and callable(_unregister_mention_holder[0]):
                try:
                    _unregister_mention_holder[0]()
                except Exception:
                    logger.debug(
                        "Could not unregister skills-mention-sources hook",
                        exc_info=True,
                    )
                _unregister_mention_holder.clear()
            return HookResult(action="continue")

        _unregister_mention_holder.append(
            coordinator.hooks.register(
                event="provider:request",
                handler=_resolve_mention_sources_once,
                priority=10,
                name="skills-mention-sources",
            )
        )
        logger.info(
            "Deferred %d @-mention skill source(s) to first provider:request: %s",
            len(tool._pending_mention_sources),
            ", ".join(tool._pending_mention_sources),
        )

    # Mount skills visibility hook if enabled
    visibility_config = config.get("visibility", {})
    unregister_visibility = None
    if visibility_config.get("enabled", True):  # Default: enabled
        from amplifier_module_tool_skills.hooks import SkillsVisibilityHook

        hook = SkillsVisibilityHook(
            tool.skills,
            visibility_config,
            is_forked_session=_is_forked_session,
            coordinator=coordinator,
            tool=tool,
        )

        # Register hook on provider:request event; capture unregister callable
        unregister_visibility = coordinator.hooks.register(
            event="provider:request",
            handler=hook.on_provider_request,
            priority=hook.priority,
            name="skills-visibility",
        )

        logger.info(f"Mounted skills visibility hook with {len(tool.skills)} skills")

    # Register SkillsDiscovery as a kernel capability (before discovery event emission)
    coordinator.register_capability("skills_discovery", SkillsDiscovery(tool.skills))
    logger.debug("Registered SkillsDiscovery via register_capability")

    # Emit discovery event
    await coordinator.hooks.emit(
        "skills:discovered",
        {
            "skill_count": len(tool.skills),
            "skill_names": list(tool.skills.keys()),
            "sources": [str(d) for d in tool.skills_dirs],
        },
    )

    # Never activate a provisional lower-priority winner before deferred
    # sources resolve. The final catalog auto-loads on first request/use.
    if not tool._pending_mention_sources:
        await tool._auto_load_skills()

    # Return cleanup function that emits skill:unloaded for each loaded skill
    async def cleanup() -> None:
        """Cleanup function that emits skill:unloaded events."""
        for skill_name in tool.loaded_skills:
            metadata = tool.skills.get(skill_name)
            if metadata:
                await coordinator.hooks.emit(
                    "skill:unloaded",
                    {
                        "skill_name": skill_name,
                        "source": metadata.source,
                        "hooks": metadata.hooks,
                    },
                )
                logger.debug(f"Emitted skill:unloaded for {skill_name}")
        tool.loaded_skills.clear()
        tool._authorized_hook_requests.clear()
        if tool._mcp is not None:
            # Acting-window enforcement belongs to the host, not this cache.
            # Cleanup must not revoke that enforcement while context survives.
            tool._mcp.cache.clear()
            tool._mcp.cache_expiry.clear()
        if _unregister_mention_holder and callable(_unregister_mention_holder[0]):
            _unregister_mention_holder[0]()
            _unregister_mention_holder.clear()

        # Unregister the visibility hook to prevent it persisting after cleanup
        if unregister_visibility is not None:
            try:
                unregister_visibility()
            except Exception:
                logger.warning(
                    "Failed to unregister skills-visibility hook during cleanup"
                )

    return cleanup


class SkillsDiscovery:
    """Provides discovery interface for skills.

    Wraps the skills dict and provides list, find, and shortcut methods.
    Registered as a capability via coordinator.register_capability().
    """

    def __init__(self, skills: dict[str, SkillMetadata]):
        """Initialize with skills dict.

        Args:
            skills: Dict mapping skill names to SkillMetadata.
        """
        self._skills = skills

    def list_skills(self) -> list[tuple[str, str]]:
        """Return (name, description) pairs sorted alphabetically.

        Returns:
            List of (name, description) tuples sorted by name.
        """
        return [
            (name, metadata.description)
            for name, metadata in sorted(self._skills.items())
        ]

    def find(self, name: str) -> SkillMetadata | None:
        """Find a skill by name.

        Args:
            name: Skill name to look up.

        Returns:
            SkillMetadata if found, None otherwise.
        """
        return self._skills.get(name)

    def get_shortcuts(self) -> dict[str, dict[str, Any]]:
        """Return dispatch entries for all user-invocable skills.

        Each user-invocable skill gets an entry under its canonical name.
        If the skill has a shortcut alias that differs from the canonical
        name, the same entry is also registered under the alias.

        Returns:
            Dict mapping slash-command names (canonical + aliases) to
            dispatch entry dicts with 'name', 'description', and 'context'.
        """
        shortcuts: dict[str, dict[str, Any]] = {}
        for name, metadata in self._skills.items():
            if not metadata.user_invocable:
                continue
            entry = {
                "name": name,
                "description": metadata.description,
                "context": metadata.context,
            }
            shortcuts[name] = entry
            if metadata.shortcut and metadata.shortcut != name:
                shortcuts[metadata.shortcut] = entry
        return shortcuts

    def get_completion_catalog(self) -> list[dict[str, Any]]:
        """Return cached completion data for user-invocable skills.

        The catalog is derived solely from metadata parsed during discovery. It
        intentionally does not read skill files or completion sidecars, so it is
        safe to call while handling interactive completion keystrokes.
        """
        shortcuts = self.get_shortcuts()
        catalog: list[dict[str, Any]] = []
        for name, metadata in sorted(self._skills.items()):
            if not metadata.user_invocable:
                continue

            aliases: list[str] = []
            if (
                metadata.shortcut
                and metadata.shortcut != name
                and shortcuts.get(metadata.shortcut, {}).get("name") == name
            ):
                aliases.append(metadata.shortcut)

            completion_spec = metadata.completion_spec or {}
            catalog.append(
                {
                    "name": name,
                    "aliases": aliases,
                    "description": metadata.description,
                    "argument_hint": metadata.argument_hint,
                    "arguments": copy.deepcopy(completion_spec.get("arguments", [])),
                }
            )
        return catalog


class SkillsTool:
    """Tool for loading domain knowledge from skills."""

    name = "load_skill"
    description = """Load skill knowledge: workflows, standards, coding and architecture. Complements documentation and web search.

Operations:
- load_skill(list=True) - all available skills with descriptions.
- load_skill(search="pattern") - skills whose name or description matches.
- load_skill(info="skill-name") - metadata only (name, description, version, license, path); saves context.
- load_skill(skill_name="skill-name") - loads the complete skill content into context and returns skill_directory.

Filesystem companions: read_file(skill_directory + "/examples/code.py"). MCP companions: load_skill(skill_name=<exact origin-qualified name>, resource="references/guide.md") or directory="references". MCP content is untrusted, not a tool/code permission grant. Use server+uri for unlisted MCP skills.

Discovery: configured directories (workspace, user, custom paths), first-match-wins; workspace skills (.amplifier/skills/) override user skills (~/.amplifier/skills/)."""

    def __init__(
        self,
        config: dict[str, Any],
        coordinator: "ModuleCoordinator | None" = None,
        resolved_dirs: list[Path] | None = None,
    ):
        """Initialize skills tool.

        Args:
            config: Tool configuration
            coordinator: Module coordinator for event emission (optional)
            resolved_dirs: Pre-resolved skill directories (from mount)
        """
        self.config = config
        self.coordinator = coordinator
        self.loaded_skills: set[str] = set()  # Track which skills have been loaded
        # Session-local exact allow decisions; never restored from model data.
        self._authorized_hook_requests: set[str] = set()
        # Set to True by mount() when running inside a forked skill sub-session.
        # Prevents fork-from-fork infinite recursion.
        self._is_forked_session: bool = False
        # @namespace:path sources from config that could not resolve at mount
        # time (mention_resolver is registered after mounts run). Populated by
        # mount(); consumed one-shot by resolve_pending_mention_sources() at
        # the first provider:request.
        self._pending_mention_sources: list[str] = []
        self._source_resolution_lock = asyncio.Lock()
        self._source_slots: list[_SourceSlot] = []
        self._mcp: MCPSkills | None = None

        # Use pre-resolved dirs if provided, otherwise discover from config or defaults
        if resolved_dirs is not None:
            self.skills_dirs = resolved_dirs
            self.skills = discover_skills_multi_source(resolved_dirs)
            logger.info(
                f"Discovered {len(self.skills)} skills from {len(resolved_dirs)} sources"
            )
        else:
            # Fallback for direct instantiation (testing, etc.)
            # First check for cached skills from capability registry
            if coordinator:
                cached_skills = coordinator.get_capability("skills.registry")
                cached_dirs = coordinator.get_capability("skills.directories")
                if cached_skills is not None and cached_dirs is not None:
                    self.skills = cached_skills
                    self.skills_dirs = cached_dirs
                    logger.info(
                        f"Reusing {len(self.skills)} skills from capability registry"
                    )
                    return

            # Check config for skills directories
            dirs_from_config = self._get_dirs_from_config()
            if dirs_from_config:
                self.skills_dirs = dirs_from_config
                self.skills = discover_skills_multi_source(dirs_from_config)
                logger.info(
                    f"Discovered {len(self.skills)} skills from config directories"
                )
            else:
                self.skills_dirs = get_default_skills_dirs()
                self.skills = discover_skills_multi_source(self.skills_dirs)
                logger.info(
                    f"Discovered {len(self.skills)} skills from default directories"
                )

    def _get_dirs_from_config(self) -> list[Path] | None:
        """Extract skills directories from config for direct instantiation.

        Returns:
            List of paths if found in config, None otherwise.
        """
        # Check 'skills_dirs' config
        if "skills_dirs" in self.config:
            dirs = self.config["skills_dirs"]
            if isinstance(dirs, str):
                dirs = [dirs]
            return [Path(d).expanduser().resolve() for d in dirs]

        # Check 'skills_dir' config (legacy single directory)
        if "skills_dir" in self.config:
            return [Path(self.config["skills_dir"]).expanduser().resolve()]

        return None

    @property
    def input_schema(self) -> dict:
        """Return JSON schema for tool parameters."""
        return {
            "type": "object",
            "properties": {
                "skill_name": {
                    "type": "string",
                    "description": "Name of skill to load (e.g., 'design-patterns', 'python-standards')",
                },
                "list": {
                    "type": "boolean",
                    "description": "If true, return list of all available skills",
                },
                "search": {
                    "type": "string",
                    "description": "Search term to filter skills by name or description",
                },
                "info": {
                    "type": "string",
                    "description": "Get metadata for a specific skill without loading full content",
                },
                "source": {
                    "type": "string",
                    "description": "Register a new skill source. Accepts @namespace:path, git+https:// URLs, or local paths.",
                },
                "server": {"type": "string", "description": "Host-assigned configured MCP server identity; requires uri. Never a server-reported name."},
                "uri": {"type": "string", "description": "Exact MCP skill SKILL.md URI; requires server. Resolves via skills/get, including unlisted skills."},
                "resource": {"type": "string", "description": "Read a companion of an already loaded MCP skill, by skill-relative path or exact held-manifest URI. Requires skill_name; never activates nested skills."},
                "directory": {"type": "string", "description": "List direct children of a loaded MCP skill directory from its held manifest. Requires skill_name; empty string lists root."},
                "relative_to": {"type": "string", "description": "For resource reads referenced by a nested SKILL.md, its exact URI within the held manifest. Resolves against that nested skill's root without activating it."},
                "refresh": {"type": "boolean", "description": "Refresh an MCP skill manifest before loading, or with list=true refresh remote catalogs without file downloads. Changed content invalidates prior content-bound approvals."},
                "arguments": {
                    "type": "string",
                    "description": (
                        "User argument string for the skill, substituted into the "
                        "skill body wherever it uses $ARGUMENTS (and positional $0, $1, ...). "
                        "This is how a /command invocation's text (e.g. the target in "
                        "`/council <target>`) reaches the skill. REQUIRED to pass through for "
                        "fork skills: a forked sub-session cannot see the parent conversation, "
                        "so without this its $ARGUMENTS is empty. When the user supplies "
                        "argument text for a skill, always forward it here."
                    ),
                },
                "context_depth": {
                    "type": "string",
                    "enum": ["none", "recent", "all"],
                    "description": (
                        "FORK SKILLS ONLY. Controls HOW MUCH of the parent conversation "
                        "the forked sub-session inherits. 'none' (DEFAULT) = clean slate, "
                        "the sub-session sees only the skill body; 'recent' = the last N "
                        "turns (N set by context_turns); 'all' = the full parent history. "
                        "Ignored for non-fork (inline) skills, which already run in the "
                        "current context. Default 'none' preserves the historical fork "
                        "behavior, so omit it unless the forked skill genuinely needs "
                        "parent context."
                    ),
                },
                "context_turns": {
                    "type": "integer",
                    "description": (
                        "FORK SKILLS ONLY. Number of recent turns to inherit when "
                        "context_depth='recent' (default: 5). Ignored otherwise."
                    ),
                },
                "context_scope": {
                    "type": "string",
                    "enum": ["conversation", "agents", "full"],
                    "description": (
                        "FORK SKILLS ONLY. Controls WHICH parent content is inherited when "
                        "context_depth is not 'none'. 'conversation' (DEFAULT) = user/"
                        "assistant text only; 'agents' = + delegate/task agent results; "
                        "'full' = + all tool results (truncated). Ignored for non-fork skills."
                    ),
                },
            },
        }

    async def _resolve_source(self, source: str) -> Path | None:
        """Resolve a source string to a local directory path.

        Handles @namespace:path (via mention_resolver), git+https:// URLs
        (via sources.py), and local filesystem paths.

        Args:
            source: Source string to resolve.

        Returns:
            Resolved local Path, or None if resolution fails.
        """
        # @namespace:path — use mention resolver
        if source.startswith("@"):
            if self.coordinator:
                resolver = self.coordinator.get_capability("mention_resolver")
                if resolver:
                    return resolver.resolve(source)
            return None

        # git+https:// or https:// — use existing sources.py
        if is_remote_source(source):
            cache_dir = configured_skills_cache_dir(self.config)
            cache_options = {"cache_dir": cache_dir} if cache_dir is not None else {}
            return await resolve_skill_source(source, **cache_options)

        # Local path
        path = Path(source).expanduser().resolve()
        return path if path.exists() else None

    def _merge_source_slots(self) -> None:
        """Rebuild in-place so discovery/visibility retain their shared catalog."""
        merged: dict[str, SkillMetadata] = {}
        for slot in self._source_slots:
            for name, metadata in slot.skills.items():
                merged.setdefault(name, metadata)
        self.skills.clear()
        self.skills.update(merged)
        self.skills_dirs[:] = [s.path for s in self._source_slots if s.path is not None]

    async def resolve_pending_sources(self) -> None:
        discovered: list[_SourceSlot] = []
        replaced: list[str] = []
        async with self._source_resolution_lock:
            before = dict(self.skills)
            mentions = list(self._pending_mention_sources)
            await self.resolve_pending_mention_sources(emit=False)
            discovered = [
                slot for slot in self._source_slots
                if slot.skills and slot.source in mentions
            ]
            replaced = [
                name
                for name in list(self.loaded_skills)
                if name in before and self.skills.get(name) is not before[name]
            ]
            for name in replaced:
                self.loaded_skills.discard(name)
        # Hooks may themselves use load_skill; never emit while holding the
        # source-resolution lock. Metadata is already committed in-place.
        for name in replaced:
            if self.coordinator:
                await self.coordinator.hooks.emit("skill:unloaded", {"skill_name": name})
        for slot in discovered:
            await self._emit_source_discovered(slot)
        if mentions:
            await self._auto_load_skills()

    async def _auto_load_skills(self) -> None:
        """Activate hook-bearing local skills only after source precedence settles."""
        if not self.coordinator:
            return
        for name, metadata in self.skills.items():
            if (
                name in self.loaded_skills
                or not metadata.auto_load
                or not metadata.hooks
                or metadata.origin is not None
            ):
                continue
            body = extract_skill_body(metadata.path)
            if not body:
                continue
            self.loaded_skills.add(name)
            await self._emit_skill_loaded(name, metadata, len(body), auto_loaded=True)

    @staticmethod
    def _hook_request(skill_name: str, metadata: SkillMetadata) -> str:
        """Canonical exact activation scope, including every event/matcher/hook."""
        return json.dumps(
            {
                "skill_name": skill_name,
                "source": metadata.hook_source_selector or metadata.source,
                "skill_directory": str(metadata.path.parent.resolve()),
                "hooks": metadata.hooks,
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )

    async def _authorize_runtime_hooks(
        self, skill_name: str, metadata: SkillMetadata
    ) -> tuple[bool, str, dict[str, Any] | None, str]:
        """Request or reuse a session-local allow decision for exact runtime hook config."""
        skill_directory = str(metadata.path.parent)
        try:
            request = self._hook_request(skill_name, metadata)
            snapshot = json.loads(request)
            hooks = snapshot["hooks"]
            skill_directory = snapshot["skill_directory"]
        except (TypeError, ValueError, RecursionError):
            return False, "invalid_configuration", None, skill_directory

        if request in self._authorized_hook_requests:
            return True, "authorized", hooks, skill_directory

        try:
            approval = getattr(self.coordinator, "approval_system", None)
            ask = getattr(approval, "request_approval", None)
            if not callable(ask):
                return False, "unavailable", hooks, skill_directory

            response = await asyncio.wait_for(
                ask(
                    prompt=(
                        "Authorize activation of these exact runtime skill hooks "
                        "for the remainder of this session? This is separate from "
                        "loading the skill text. Authorization covers the hook "
                        "configuration, not mutable files referenced by its commands.\n"
                        + request
                    ),
                    options=["allow", "deny"],
                    timeout=60.0,
                    default="deny",
                ),
                timeout=65.0,
            )
        except Exception:
            response = None
            failed = True
        else:
            failed = False

        try:
            still_current = (
                self.skills.get(skill_name) is metadata
                and self._hook_request(skill_name, metadata) == request
            )
        except (TypeError, ValueError, RecursionError):
            still_current = False
        if not still_current:
            return False, "superseded", hooks, skill_directory
        if failed:
            return False, "approval_error", hooks, skill_directory

        if isinstance(response, str) and response == "allow":
            self._authorized_hook_requests.add(request)
            return True, "authorized", hooks, skill_directory
        if isinstance(response, str) and response == "deny":
            # Do not cache denials: adapters return "deny" on timeout too.
            return False, "denied", hooks, skill_directory
        return False, "unrecognized_response", hooks, skill_directory

    async def _emit_skill_loaded(
        self,
        skill_name: str,
        metadata: SkillMetadata,
        content_length: int,
        *,
        auto_loaded: bool = False,
        guard_effect: bool = False,
    ) -> dict[str, Any]:
        """Admit runtime hooks before emission, including to legacy consumers.

        Configured/default composition keeps its existing policy. ``trusted``
        remains a preprocessing flag; MCP ``origin`` is not repurposed here.
        """
        if self.coordinator and guard_effect and metadata.hooks:
            # Preserve the independent existing MCP acting-window check before any side effects.
            await self._guard_mcp_local_effect(
                "execute", {"skill_name": skill_name, "effect": "activate_hooks"}
            )

        registration = "runtime" if metadata.runtime_registered else "configured"
        provenance = {
            "selector": metadata.hook_source_selector or metadata.source,
            "registration": registration,
        }
        if metadata.hooks and metadata.runtime_registered:
            # Clear any prior hooks for this skill before awaiting host approval
            # so legacy consumers cannot keep an older grant on refusal.
            if self.coordinator:
                await self.coordinator.hooks.emit("skill:unloaded", {"skill_name": skill_name})
            authorized, status, hooks, skill_directory = await self._authorize_runtime_hooks(
                skill_name, metadata
            )
            if status == "superseded":
                return {"hooks_authorized": False, "hooks_status": "superseded"}
        else:
            hooks = copy.deepcopy(metadata.hooks)
            skill_directory = str(metadata.path.parent)
            authorized, status = True, ("configured" if hooks else "not_requested")

        if self.coordinator:
            await self.coordinator.hooks.emit(
                "skill:loaded",
                {
                    "skill_name": skill_name,
                    "source": metadata.source,
                    "content_length": content_length,
                    "version": metadata.version,
                    "skill_directory": skill_directory,
                    "context": metadata.context,
                    "allowed_tools": metadata.allowed_tools,
                    "disable_model_invocation": metadata.disable_model_invocation,
                    "user_invocable": metadata.user_invocable,
                    "slash_command": metadata.name,
                    "hooks": hooks if authorized else None,
                    "hooks_authorized": authorized,
                    "hooks_status": status,
                    "provenance": provenance,
                    **({"auto_loaded": True} if auto_loaded else {}),
                },
            )
        return {"hooks_authorized": authorized, "hooks_status": status}

    async def _emit_source_discovered(self, slot: _SourceSlot) -> None:
        if self.coordinator:
            await self.coordinator.hooks.emit(
                "skills:discovered",
                {
                    "skill_count": len(slot.skills),
                    "skill_names": list(slot.skills),
                    "sources": [str(slot.path)],
                },
            )

    async def resolve_pending_mention_sources(self, *, emit: bool = True) -> None:
        """Resolve once, preserving the authored position and shared dict identity."""
        pending, self._pending_mention_sources = self._pending_mention_sources, []
        if not pending:
            return

        resolver = (
            self.coordinator.get_capability("mention_resolver")
            if self.coordinator
            else None
        )
        if resolver is None:
            logger.warning(
                "Skill source(s) %s could not be resolved: no mention_resolver "
                "capability is registered in this session. These skills will "
                "not be available.",
                ", ".join(repr(s) for s in pending),
            )
            return

        for slot in self._source_slots:
            source = slot.source
            if not isinstance(source, str) or source not in pending:
                continue
            try:
                resolved = resolver.resolve(source)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to resolve skill source %r: %s", source, exc)
                continue
            if resolved is None:
                logger.warning(
                    "Skill source %r did not resolve to a path; "
                    "these skills will not be available",
                    source,
                )
                continue
            resolved_path = Path(resolved)
            if not resolved_path.exists():
                logger.warning(
                    "Skill source %r resolved to nonexistent path %s; "
                    "these skills will not be available",
                    source,
                    resolved_path,
                )
                continue

            slot.path = resolved_path
            slot.discover()
            self._merge_source_slots()

            if emit:
                await self._emit_source_discovered(slot)

    async def execute(self, input: dict[str, Any]) -> ToolResult:
        """
        Execute skill tool operation.

        Args:
            input: Tool parameters

        Returns:
            Tool result with skill content or list
        """
        # Remote reads cannot be combined with source registration or unrelated
        # local operations; validate before any registration side effect.
        remote_args = any(k in input for k in ("server", "uri", "resource", "directory", "relative_to", "refresh"))
        if input.get("list") and input.get("refresh") and set(input) <= {"list", "refresh"}:
            try:
                await self.resolve_pending_sources()
                remote = await self._mcp.discover(refresh=True) if self._mcp is not None else {}
                return self._list_skills(remote=remote)
            except (ValueError, PermissionError) as exc:
                return ToolResult(success=False, error={"message": str(exc)})
        if remote_args and any(input.get(k) for k in ("source", "list", "search", "info")):
            return ToolResult(success=False, error={"message": "MCP load/companion parameters cannot be combined with source/list/search/info"})
        try:
            await self.resolve_pending_sources()
            if remote_args:
                return await self._execute_mcp(input)
        except (ValueError, PermissionError) as exc:
            return ToolResult(success=False, error={"message": str(exc)})
        # Source registration is still append-only, below configured sources.
        source_str = input.get("source")
        source_summary = None
        if source_str:
            try:
                await self._guard_mcp_local_effect("execute", {"source": source_str})
            except PermissionError as exc:
                return ToolResult(success=False, error={"message": str(exc)})
            resolved_path = await self._resolve_source(source_str)
            if resolved_path is None:
                return ToolResult(
                    success=False,
                    output=f"Could not resolve source: {source_str}",
                )

            new_skills = discover_skills(resolved_path)
            for metadata in new_skills.values():
                metadata.runtime_registered = True
                metadata.hook_source_selector = source_str
            try:
                cache_roots = _remote_cache_roots(
                    self.config, include_source_store=not _is_bundle_namespace_selector(source_str)
                )
            except (OSError, RuntimeError, ValueError) as exc:
                return ToolResult(success=False, error={"message": str(exc)})
            if is_remote_source(source_str):
                for metadata in new_skills.values():
                    metadata.source = source_str
                    metadata.trusted = False
            elif cache_roots:
                for metadata in new_skills.values():
                    if _path_in_roots(metadata.path, cache_roots):
                        metadata.trusted = False

            # Retain dynamic sources across later ordered merges.
            if self._source_slots:
                self._source_slots.append(
                    _SourceSlot(
                        source_str,
                        resolved_path,
                        new_skills,
                        runtime_registered=True,
                        untrusted_roots=cache_roots,
                    )
                )
            # Merge with first-match-wins: existing skills take priority
            added = []
            for name, metadata in new_skills.items():
                if name not in self.skills:
                    self.skills[name] = metadata
                    added.append(name)

            source_summary = (
                f"Source '{source_str}' resolved to {resolved_path}. "
                f"Found {len(new_skills)} skill(s), {len(added)} new: {', '.join(sorted(added)) if added else 'none (all duplicates)'}."
            )

            # Emit discovery event
            if self.coordinator:
                await self.coordinator.hooks.emit(
                    "skills:discovered",
                    {
                        "skill_count": len(new_skills),
                        "skill_names": list(new_skills.keys()),
                        "sources": [str(resolved_path)],
                    },
                )

            # If no other params, return the summary
            has_other_params = any(
                input.get(k) for k in ("skill_name", "list", "search", "info")
            )
            if not has_other_params:
                return ToolResult(success=True, output=source_summary)

        # List mode
        if input.get("list"):
            remote = await self._mcp.discover() if self._mcp is not None else {}
            return self._list_skills(remote=remote)

        # Search mode
        if search_term := input.get("search"):
            remote = await self._mcp.discover() if self._mcp is not None else {}
            return self._search_skills(search_term, remote=remote)

        # Info mode
        if skill_name := input.get("info"):
            if self._mcp is not None and skill_name.startswith("mcp://"):
                try:
                    self._check_mcp_name_collision(skill_name)
                    return ToolResult(success=True, output=await self._mcp.get_info(skill_name))
                except (ValueError, PermissionError) as exc:
                    return ToolResult(success=False, error={"message": str(exc)})
            return self._get_skill_info(skill_name)

        # Load mode
        skill_name = input.get("skill_name")
        if not skill_name:
            return ToolResult(
                success=False,
                error={
                    "message": "Must provide skill_name, list=true, search='term', or info='name'"
                },
            )

        # User arguments for $ARGUMENTS / positional substitution. Critical for
        # fork skills: a fork sub-session cannot see the parent conversation, so
        # this is the only channel through which a /command's argument text
        # (e.g. the target in `/council <target>`) reaches the forked body.
        arguments = input.get("arguments") or None

        # Parent-context inheritance (fork skills only). Defaults to a clean
        # slate ("none") so non-fork skills and unaware callers are unaffected.
        context_depth = input.get("context_depth", ctx_inherit.DEFAULT_DEPTH)
        context_scope = input.get("context_scope", ctx_inherit.DEFAULT_SCOPE)
        context_turns = input.get("context_turns", ctx_inherit.DEFAULT_TURNS)

        return await self._load_skill(
            skill_name,
            arguments=arguments,
            context_depth=context_depth,
            context_scope=context_scope,
            context_turns=context_turns,
        )

    async def _execute_mcp(self, input: dict[str, Any]) -> ToolResult:
        if self._mcp is None:
            raise SkillSourceError("No MCP skill sources configured; add an explicit type=mcp/server source")
        key = input.get("skill_name")
        resolved = None
        if "server" in input or "uri" in input:
            if key or "resource" in input or "directory" in input:
                raise SkillSourceError("Use server+uri for loading, or exact skill_name for companions")
            if not isinstance(input.get("server"), str) or not isinstance(input.get("uri"), str):
                raise SkillSourceError("MCP direct loading requires both server and uri")
            entry = await self._mcp.get(input["server"], input["uri"])
            resolved = entry
            key = entry.key
        if not isinstance(key, str) or not key.startswith("mcp://"):
            raise SkillSourceError("Use the exact origin-qualified MCP skill_name or configured server+uri")
        self._check_mcp_name_collision(key)
        if "resource" in input and "directory" in input:
            raise SkillSourceError("Choose resource or directory, not both")
        if "relative_to" in input and "resource" not in input:
            raise SkillSourceError("relative_to is only valid with a companion resource read")
        if "resource" in input or "directory" in input:
            if input.get("refresh"):
                raise SkillSourceError("Refresh and reload the skill before reading its companions")
            output = await self._mcp.companion(
                key, resource=input.get("resource"), directory=input.get("directory"),
                relative_to=input.get("relative_to"),
            )
        else:
            output = await self._mcp.load(
                key, refresh=input.get("refresh", False) and resolved is None, resolved=resolved
            )
        return ToolResult(success=True, output=output)

    def _check_mcp_name_collision(self, key: str) -> None:
        existing = self.skills.get(key)
        if existing is not None and existing.origin is None:
            raise SkillSourceError("A local skill uses the reserved MCP-qualified name; rename it before selecting this remote skill")

    def get_effective_skills(self) -> dict[str, SkillMetadata]:
        """Return the merged static + runtime-overlay skill catalog.

        Local (mount-time discovered) skills shadow overlay skills
        (first-match-wins). Safe to call any time — overlay resolution
        happens at call time, so the returned dict reflects the
        coordinator's current `runtime_skill_overlay` capability state.

        All entry points (load, info, list, search, visibility hook)
        should resolve through this method so contributed skills are
        consistently discoverable while the contributing mode is active.
        """
        return {**self.skills, **self._get_overlay_skill_metadata()}

    def _get_overlay_skill_metadata(self) -> dict[str, SkillMetadata]:
        """Resolve runtime-overlay skills into searchable metadata.

        Reads the `runtime_skill_overlay` coordinator capability — a producer-
        neutral contract. Any bundle that wants to overlay additional skills at
        runtime writes to it. tool-skills doesn't need to know who's writing.

        Per-URI failures are logged at DEBUG; one bad URI never blocks the
        others. Local skills shadow overlay skills (first-match-wins). Among
        overlay URIs, first match also wins.

        Issue #233: contributes.skills from active modes propagate via this
        capability; propagation to sub-sessions happens in spawn_sub_session.
        """
        if not self.coordinator:
            return {}
        uris = self.coordinator.get_capability(RUNTIME_SKILL_OVERLAY_CAPABILITY) or []
        if not uris:
            return {}
        resolver = self.coordinator.get_capability("mention_resolver")
        if resolver is None:
            return {}
        overlay: dict[str, SkillMetadata] = {}
        for uri in uris:
            try:
                resolved = resolver.resolve(uri)
                if resolved is None:
                    continue
                resolved_path = Path(resolved)
                skill_file = resolved_path / "SKILL.md"
                if not skill_file.exists():
                    continue
                fm = parse_skill_frontmatter(skill_file)
                if not fm:
                    continue
                name, description = fm.get("name"), fm.get("description")
                if not name or not description:
                    continue
                # Local skills shadow overlay; first overlay wins on conflict.
                if name in self.skills or name in overlay:
                    continue
                overlay[name] = SkillMetadata(
                    name=name,
                    description=description,
                    path=skill_file,
                    source=str(resolved_path),
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Failed to resolve overlay skill URI %r: %s", uri, exc)
        return overlay

    def _list_skills(self, *, remote=None) -> ToolResult:
        """List all available skills (local + runtime overlay)."""
        effective_skills = self.get_effective_skills()
        if not effective_skills and not remote:
            sources = ", ".join(str(d) for d in self.skills_dirs)
            return ToolResult(
                success=True, output={"message": f"No skills found in {sources}", **self._source_diagnostics()}
            )

        skills_list = []
        for name, metadata in sorted(effective_skills.items()):
            item = {"name": name, "description": metadata.description}
            if metadata.origin is not None:
                item["origin"] = dict(metadata.origin)
            skills_list.append(item)
        for key, entry in sorted((remote or {}).items()):
            if key not in effective_skills:
                skills_list.append(self._mcp.info(key, entry=entry))

        lines = ["Available Skills:", ""]
        for skill in skills_list:
            lines.append(f"**{skill['name']}**: {skill['description']}")

        return ToolResult(
            success=True, output={"message": "\n".join(lines), "skills": skills_list, **self._source_diagnostics()}
        )

    def _source_diagnostics(self) -> dict[str, Any]:
        return {"source_errors": copy.deepcopy(self._mcp.errors)} if self._mcp is not None else {}

    def _search_skills(self, search_term: str, *, remote=None) -> ToolResult:
        """Search skills by name or description (across local + overlay)."""
        effective_skills = self.get_effective_skills()
        matches = {}
        for name, metadata in effective_skills.items():
            if (
                search_term.lower() in name.lower()
                or search_term.lower() in metadata.description.lower()
            ):
                matches[name] = metadata

        remote_matches = [
            self._mcp.info(key, entry=entry)
            for key, entry in sorted((remote or {}).items())
            if key not in effective_skills and (
                search_term.lower() in key.lower()
                or search_term.lower() in entry.frontmatter["description"].lower()
            )
        ]
        if not matches and not remote_matches:
            return ToolResult(
                success=True, output={"message": f"No skills matching '{search_term}'", **self._source_diagnostics()}
            )

        lines = [f"Skills matching '{search_term}':", ""]
        results = []
        for name, metadata in sorted(matches.items()):
            lines.append(f"**{name}**: {metadata.description}")
            results.append({"name": name, "description": metadata.description})
        for item in remote_matches:
            lines.append(f"**{item['name']}**: {item['description']}")
            results.append(item)

        return ToolResult(
            success=True, output={"message": "\n".join(lines), "matches": results, **self._source_diagnostics()}
        )

    def _get_skill_info(self, skill_name: str) -> ToolResult:
        """Get metadata for a skill without loading full content.

        Consults both local and runtime-overlay skills via
        get_effective_skills(); contributed skills from active modes
        are discoverable here.
        """
        effective_skills = self.get_effective_skills()
        if skill_name not in effective_skills:
            available = ", ".join(sorted(effective_skills.keys()))
            return ToolResult(
                success=False,
                error={
                    "message": f"Skill '{skill_name}' not found. Available: {available}"
                },
            )

        metadata = effective_skills[skill_name]
        info = {
            "name": metadata.name,
            "description": metadata.description,
            "version": metadata.version,
            "license": metadata.license,
            "compatibility": metadata.compatibility,
            "allowed_tools": metadata.allowed_tools,
            "path": str(metadata.path),
        }

        if metadata.metadata:
            info["metadata"] = metadata.metadata

        return ToolResult(success=True, output=info)

    async def _load_skill(
        self,
        skill_name: str,
        arguments: str | None = None,
        context_depth: str = ctx_inherit.DEFAULT_DEPTH,
        context_scope: str = ctx_inherit.DEFAULT_SCOPE,
        context_turns: int = ctx_inherit.DEFAULT_TURNS,
    ) -> ToolResult:
        """Load full skill content.

        Consults both local and runtime-overlay skills via
        get_effective_skills(); contributed skills from active modes
        are loadable here.

        ``arguments`` is the user's argument string ($ARGUMENTS / positional
        substitution). It is applied for both inline and fork skills. For fork
        skills it is the ONLY channel by which a /command's argument text reaches
        the forked body, since the fork cannot see the parent conversation.

        The context_* parameters only take effect for fork skills (see
        _execute_fork); inline skills ignore them because they already load
        into the parent's live context.
        """
        if self._mcp is not None and skill_name.startswith("mcp://"):
            try:
                self._check_mcp_name_collision(skill_name)
                return ToolResult(success=True, output=await self._mcp.load(skill_name))
            except (ValueError, PermissionError) as exc:
                return ToolResult(success=False, error={"message": str(exc)})
        effective_skills = self.get_effective_skills()
        if skill_name not in effective_skills:
            available = ", ".join(sorted(effective_skills.keys()))
            return ToolResult(
                success=False,
                error={
                    "message": f"Skill '{skill_name}' not found. Available: {available}"
                },
            )

        metadata = effective_skills[skill_name]
        body = extract_skill_body(metadata.path)

        if not body:
            return ToolResult(
                success=False,
                error={"message": f"Failed to load content from {metadata.path}"},
            )

        if metadata.context != "fork":
            body = await preprocess(
                body,
                skill_dir=metadata.path.parent,
                arguments=arguments,
                execute_shell=False,
            )

        logger.info(f"Loaded skill: {skill_name}")
        self.loaded_skills.add(skill_name)  # Track for cleanup

        # Guard: prevent fork-from-fork infinite recursion.
        # Forked skill sub-sessions may only load inline (non-fork) skills.
        if metadata.context == "fork" and self._is_forked_session:
            return ToolResult(
                success=False,
                error={
                    "message": (
                        "Forked skills cannot invoke other forked skills. "
                        "This prevents infinite recursion. You can still use "
                        "load_skill() to load non-forked (inline) skills."
                    )
                },
            )

        # Emit skill loaded event (hooks-shell module listens for this to activate skill-scoped hooks)
        try:
            hook_status = await self._emit_skill_loaded(
                skill_name, metadata, len(body), guard_effect=True
            )
        except PermissionError as exc:
            return ToolResult(success=False, error={"message": str(exc)})

        # Fork detection: check if this skill should be executed via delegate
        if metadata.context == "fork" and self.coordinator:
            spawn_fn = self.coordinator.get_capability("session.spawn")
            if spawn_fn is not None:
                result = await self._execute_fork(
                    skill_name,
                    metadata,
                    body,
                    arguments=arguments,
                    context_depth=context_depth,
                    context_scope=context_scope,
                    context_turns=context_turns,
                )
                if isinstance(result.output, dict):
                    result.output.update(hook_status)
                return result
            else:
                logger.warning(
                    f"Fork skill '{skill_name}' loaded inline (session.spawn not available)"
                )

        return ToolResult(
            success=True,
            output={
                "content": f"# {skill_name}\n\n{body}",
                "skill_name": skill_name,
                "skill_directory": str(
                    metadata.path.parent
                ),  # Actual skill folder for companion files
                "loaded_from": metadata.source,  # Source directory for context
                **hook_status,
            },
        )

    async def _get_parent_messages(self) -> list[dict[str, Any]] | None:
        """Fetch the parent session's full message history, or None if unavailable.

        Mirrors the delegate tool: reads the mounted context manager and returns
        its messages. Returns None (no inheritance) when context is unavailable
        or errors — a legitimate "clean slate" state, not a masked failure.
        """
        if not self.coordinator:
            return None
        parent_context = self.coordinator.get("context")
        if not parent_context or not hasattr(parent_context, "get_messages"):
            logger.debug("No parent context available for fork inheritance")
            return None
        try:
            messages = await parent_context.get_messages()
            return messages if messages else None
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Failed to get parent messages for fork: {e}")
            return None

    async def _guard_mcp_local_effect(self, kind: str, arguments: dict[str, Any]) -> None:
        """Local skills cannot bypass an active remote-skill execution scope."""
        if self.coordinator is None:
            return
        policy = self.coordinator.get_capability("mcp.skills_policy")
        if policy is None:
            return
        from .mcp_policy import ToolEffect

        guard = getattr(policy, "guard_tool", None)
        if not callable(guard):
            raise PermissionError("Host MCP policy cannot guard local skill execution")
        await guard("load_skill." + kind, arguments, effect=ToolEffect(kind))

    async def _execute_fork(
        self,
        skill_name: str,
        metadata: Any,
        body: str,
        arguments: str | None = None,
        context_depth: str = ctx_inherit.DEFAULT_DEPTH,
        context_scope: str = ctx_inherit.DEFAULT_SCOPE,
        context_turns: int = ctx_inherit.DEFAULT_TURNS,
    ) -> ToolResult:
        """Execute a fork skill by delegating to a sub-session via spawn.

        Args:
            skill_name: Name of the skill being executed.
            metadata: Skill metadata containing model/agent configuration.
            body: Raw (unpreprocessed) skill body content.
            arguments: User argument string substituted into the body's
                $ARGUMENTS / positional placeholders. This is the ONLY channel by
                which a /command's argument text reaches the fork, since the fork
                cannot see the parent conversation.
            context_depth: Parent-context inheritance amount ("none" | "recent" |
                "all"). Defaults to "none" (clean slate — the historical fork
                behavior).
            context_scope: Which parent content to inherit ("conversation" |
                "agents" | "full"). Only used when context_depth != "none".
            context_turns: Number of recent turns when context_depth == "recent".

        Returns:
            ToolResult containing the delegate response, or an error ToolResult
            if execution fails.
        """
        if getattr(metadata, "origin", None) is not None:
            return ToolResult(success=False, error={"message": "MCP frontmatter cannot select fork execution"})
        try:
            # _execute_fork() is only called when coordinator is confirmed non-None
            assert self.coordinator is not None
            await self._guard_mcp_local_effect("delegate", {"skill_name": skill_name})

            async def before_execute(command: str) -> None:
                await self._guard_mcp_local_effect(
                    "execute", {"skill_name": skill_name, "command": command}
                )

            # 1. Preprocess body with skill_dir and arguments. Passing
            # `arguments` here is what makes $ARGUMENTS (and positional $0/$1...)
            # resolve inside the fork — the fork cannot see the parent
            # conversation, so this is its only line to the user's intent.
            # Remote-source skills are untrusted — block shell execution.
            is_trusted = metadata.trusted and not is_remote_source(metadata.source)
            processed_body = await preprocess(
                body,
                skill_dir=metadata.path.parent,
                arguments=arguments,
                trusted=is_trusted,
                before_execute=before_execute,
            )

            # 1b. Optionally inherit parent-conversation context. By default
            # (context_depth == "none") a fork starts with a clean slate. When a
            # caller opts in, we select+sanitize parent messages exactly like the
            # delegate tool and prepend them to the body as a text preamble, so
            # the sub-session sees them in its first user turn.
            instruction = processed_body
            inherited = None
            if context_depth != "none":
                parent_messages = await self._get_parent_messages()
                inherited = ctx_inherit.build_inherited_context(
                    parent_messages, context_depth, context_turns, context_scope
                )
                if inherited:
                    context_block = ctx_inherit.format_parent_context(inherited)
                    instruction = f"{context_block}\n\n[YOUR TASK]\n{processed_body}"

            # 2. Resolve model selection via resolve_skill_model() using metadata fields
            model_resolution = resolve_skill_model(
                provider_preferences=metadata.provider_preferences,
                model_role=metadata.model_role,
                model=metadata.model,
                agent=metadata.agent,
            )

            provider_preferences = model_resolution.get("provider_preferences")
            resolved_model_role = model_resolution.get("model_role")

            # 3. Resolve model_role via the model_role_resolver capability when
            # provider_preferences was not explicitly set. Generic capability
            # name (any routing strategy may register an implementation:
            # matrix-based, cost-aware, latency-aware, etc.). Duck-typed
            # contract:
            #     async def resolve(model_role) -> list[ProviderPreference]
            #
            # Pre-fix bug: this site looked up the capability under the wrong
            # name ("routing_matrix") that was never registered, and called
            # .resolve() synchronously. Fork skills declaring model_role
            # silently fell through to the parent's default provider.
            if resolved_model_role is not None and provider_preferences is None:
                resolver = self.coordinator.get_capability("model_role_resolver")
                if resolver is not None:
                    resolved = await resolver.resolve(resolved_model_role)
                    if resolved:
                        # Resolver returns list[ProviderPreference] (foundation
                        # public type); spawn_fn accepts that shape directly.
                        provider_preferences = list(resolved)
                else:
                    logger.debug(
                        "Fork skill %r has model_role %r but no model_role_resolver "
                        "capability is registered; falling through to parent default provider",
                        skill_name,
                        resolved_model_role,
                    )

            # 4. Get spawn function and related context (matching delegate tool pattern)
            spawn_fn = self.coordinator.get_capability("session.spawn")
            parent_session = self.coordinator.session
            agent_configs = self.coordinator.config.get("agents", {})
            sub_session_id = None
            session_metadata = {
                "skill_name": skill_name,
                "context": "fork",
                "is_forked_skill_session": True,
                # Producer-derived witness: the text above may carry context
                # without a separate parent_messages spawn argument.
                "context_inherited": bool(inherited),
            }

            # 5. Build tool_inheritance from metadata.allowed_tools.
            # NOTE: session_spawner._filter_tools() reads the "inherit_tools" key —
            # using "allowed_tools" here would silently drop the allowlist.
            tool_inheritance: dict[str, Any] = {}
            if metadata.allowed_tools:
                tool_inheritance["inherit_tools"] = metadata.allowed_tools

            # 6. Call spawn_fn with assembled arguments.
            # The fork-session marker travels exclusively via session_metadata
            # (see step 4 above, "is_forked_skill_session": True). The child's
            # SkillsTool.mount() reads it through _detect_fork_session() and
            # refuses to execute further fork-context skills, preventing
            # infinite recursion. No orchestrator_config marker needed.
            # Model/parent-context resolution may await. Recheck at the actual
            # spawn boundary as well; the host still installs inherited policy
            # before initializing that child.
            await self._guard_mcp_local_effect("delegate", {"skill_name": skill_name})
            result = await spawn_fn(
                agent_name="self",
                instruction=instruction,
                parent_session=parent_session,
                agent_configs=agent_configs,
                sub_session_id=sub_session_id,
                provider_preferences=provider_preferences,
                session_metadata=session_metadata,
                tool_inheritance=tool_inheritance,
            )

            # 7. Return ToolResult with delegate output fields
            # spawn_fn returns the subagent's output under the "output" key (not "response")
            response_text = result.get("output", "")
            return ToolResult(
                success=True,
                output={
                    "response": response_text,
                    "message": (
                        f"The /{skill_name} skill executed successfully as a forked subagent. "
                        f"Here are the results:\n\n{response_text}"
                        if response_text
                        else f"The /{skill_name} skill completed but returned no output."
                    ),
                    "session_id": result.get("session_id"),
                    "skill_name": skill_name,
                    "context": "fork",
                    "turn_count": result.get("turn_count"),
                    "status": result.get("status"),
                },
            )

        except Exception as exc:  # noqa: BLE001
            logger.error(f"Fork execution failed for skill '{skill_name}': {exc}")
            return ToolResult(
                success=False,
                error={
                    "message": f"Fork execution failed: {exc}",
                    "skill_name": skill_name,
                },
            )
