# Amplifier Skills Tool Module

> **Note:** This module is now maintained inside [amplifier-bundle-skills](https://github.com/microsoft/amplifier-bundle-skills) at `modules/tool-skills/`. The [standalone amplifier-module-tool-skills repo](https://github.com/microsoft/amplifier-module-tool-skills) is deprecated. All URLs below reference this bundle repository.

Modular capability that adds skill-based domain knowledge loading to Amplifier bundles.

## Overview

This module provides a progressive disclosure knowledge system for Amplifier agents. Skills are reusable knowledge packages that provide specialized expertise, workflows, and best practices following the [Agent Skills](https://agentskills.io) open standard.

**What You Get:**
- 🛠️ **load_skill tool** - Load domain knowledge from skill packages
- 👁️ **Visibility hook** - Skills automatically shown to agent (no need to list first)
- 📚 **Multi-source support** - Load skills from multiple directories
- 🔄 **Progressive disclosure** - Three levels of knowledge depth
- 🔀 **Fork execution** (`context: fork`) - Skills run as isolated subagents with their own conversation
- ⚡ **Shell preprocessing** (`` !`command` ``) - Dynamic content injection with security hardening
- 🎯 **Model resolution** - 5-level precedence chain for semantic model selection
- 🪝 **Auto-load hooks** (`auto_load`) - Skills activate at mount time for always-on quality gates
- 🔍 **SkillsDiscovery** - Capability interface for CLI integration (slash commands)
- 🚫 **Invocation control** (`disable-model-invocation`, `user-invocable`) - Fine-grained skill activation

**Progressive Disclosure Levels:**
- **Level 1 (Metadata)**: Name + description (~100 tokens) - Always visible
- **Level 2 (Content)**: Full markdown body (~1-5k tokens) - Loaded on demand
- **Level 3 (References)**: Additional files (0 tokens until accessed)

## Prerequisites

- **Python 3.11+**
- **[UV](https://github.com/astral-sh/uv)** - Fast Python package manager

### Installing UV

```bash
# macOS/Linux/WSL
curl -LsSf https://astral.sh/uv/install.sh | sh

# Windows
powershell -c "irm https://astral.sh/uv/install.ps1 | iex"
```

## Installation

### Recommended: Add the Behavior to an Existing Host

Add this entry to the existing complete host's `includes:` list. This is a YAML
fragment, not a standalone root; the host keeps ownership of its base/root and
system instruction:

```yaml
  - bundle: git+https://github.com/microsoft/amplifier-bundle-skills@main#subdirectory=behaviors/skills.yaml
```

**What this gives you:**
- ✅ Tool + hook configured correctly together
- ✅ Default skills directories (`.amplifier/skills/`, `~/.amplifier/skills/`)
- ✅ Visibility enabled (skills shown automatically to agent)
- ✅ Clean dependency chain (no redundant includes)

**Why this pattern?**
- You retain your chosen base version
- Explicit about what capabilities you're adding
- Gets both tool + hook working together

### Supporting legacy root

You can deliberately select the complete skills root for quick experimentation:

```bash
# Add the bundle
amplifier bundle add git+https://github.com/microsoft/amplifier-bundle-skills@main

# Use it
amplifier bundle use skills
amplifier run "List available skills"
```

**Note:** This supporting legacy root includes Foundation and composes the
skills behavior. It is useful for testing or quick experimentation; use the
behavior inclusion pattern when adding skills capability to another host.

## Quick Start

### 1. Add Skills to an Existing Host

```bash
amplifier bundle add git+https://github.com/microsoft/amplifier-bundle-skills@main#subdirectory=behaviors/skills.yaml --app
```

### 2. Create Skills Directory

```bash
mkdir -p .amplifier/skills
```

### 3. Start Amplifier

```bash
amplifier run "What skills are available?"
```

The agent will see available skills automatically - no need to call `load_skill(list=true)` first!

### New complete host: use Anchors

If you are creating a complete host rather than adding a capability, use the
lean Anchors base and compose the behavior explicitly:

```yaml
---
bundle:
  name: my-complete-host
  version: 1.0.0
  description: A complete host with skills support

includes:
  - bundle: git+https://github.com/microsoft/amplifier-foundation@main#subdirectory=bundles/anchors/bundle.md
  - bundle: git+https://github.com/microsoft/amplifier-bundle-skills@main#subdirectory=behaviors/skills.yaml
---

@anchors:context/system.md
```

Anchors is leaner than the legacy Foundation root. Add other behaviors
explicitly when the host needs them.

### Optional: Add Community Skills

```bash
# Clone example skills repository
git clone https://github.com/anthropics/skills ~/community-skills

# Configure in settings.yaml (see Configuration section)
```

## Configuration

### Global Configuration (Recommended)

Add to `~/.amplifier/settings.yaml` to make skills available to **all bundles**:

```yaml
# Module source
sources:
  tool-skills: git+https://github.com/microsoft/amplifier-bundle-skills@main#subdirectory=modules/tool-skills

# Skills directories - applies to all bundles
skills:
  dirs:
    - ~/community-skills/skills   # Optional: Community skills collection
    - ~/.amplifier/skills         # User-specific skills
```

### Project-Specific Configuration

Add to `.amplifier/settings.local.yaml` for project-only skills:

```yaml
skills:
  dirs:
    - .amplifier/skills  # Project-specific skills (merged with global)
```

### Bundle-Level Override

Override skills directories in your bundle (if needed):

```yaml
# In your bundle YAML frontmatter
tools:
  - module: tool-skills
    config:
      skills_dirs:
        - .amplifier/skills          # Project skills
        - ~/community-skills/skills   # Community library
        - ~/my-custom-skills         # Your skills
      visibility:
        enabled: true                # Show skills automatically (default: true)
        visibility_token_budget: 2500 # Complete wrapped catalog budget (default)
        # max_skills_visible: 50     # Legacy count cap; use only without budget
        visibility_line_char_cap: 180  # Per-skill description ceiling (default: 180, 0 = off)
        placement: prefix            # Where the index lands (default: prefix)
```

#### `visibility.visibility_token_budget` and `visibility.max_skills_visible`

Budget mode is the default and is selected by `visibility_token_budget` (or by
omitting both keys). Its default is 2500 estimated tokens. The budget covers the
**complete wrapped catalog block**: its XML wrapper, both section headers, every
visible skill name, and routing detail. Every effective, non-fork-filtered skill
is retained at least by name. Model-invocable skills receive deterministic
priority-ranked summary/full detail where room permits; skills with
`disable-model-invocation: true` are name-only under `Manual skills (load by
name; /name when user-invocable):`. The heading is literal: only
`user-invocable: true` registers `/name`; every manual skill remains available
to `load_skill` by exact name. If all names plus the fixed block skeleton
exceed the budget, the block retains every name and reports the calculated
floor and budget, directing the agent to `load_skill(list=true)` or
`load_skill(search="…")`.

For compatibility, configuring `max_skills_visible` **without**
`visibility_token_budget` selects the legacy count-cap renderer. It retains the
prior alphabetical regular-skill cap and separate, condensed user-invoked
section. When both keys are set, the budget renderer wins.

#### `visibility.visibility_line_char_cap`

The catalog is a routing **list**, not a teaching surface: one line per skill,
enough to decide whether to load it, with the skill body carrying the rest.
This cap bounds the description text a single line may spend wherever a
description is rendered: both legacy sections and budget-mode
model-invocable entries. It prevents one verbose skill from dominating a block
injected into **every** session's head.

- A description already within the cap is rendered **verbatim** — zero loss.
- Whitespace (including embedded newlines) always collapses, so a
  multi-paragraph description still occupies exactly one line.
- When a description must be condensed, its **routing trigger** ("Use when …",
  "Triggers on …") is reserved *before* the opening sentence may spend the cap.
  Descriptions in the wild put the trigger last, so head-truncation would drop
  the one sentence the catalog exists to carry. Elided runs are marked `…`.

Set to `0` to disable condensing (whitespace is still collapsed).

**If a skill's line is being condensed, that is the signal to tighten the
skill's own `description`** — the renderer lists, it does not edit.

#### `visibility.placement`

- `prefix` (default) — place the index in the **system prompt** by wrapping
  the context module's system-prompt factory (the surface
  `amplifier-foundation` registers via `context.set_system_prompt_factory`).
  Providers hoist system-role content into their cached prefix (Anthropic:
  single system content block carrying the first cache breakpoint), so the
  index is billed once and cache-read afterwards. **Why this is the
  default:** measured 32–39% root-session cost reduction with identical
  quality and 100% skill recall in controlled ablation. The wrapper
  re-renders from the CURRENT effective skill catalog on every request
  (cheap catalog hash; re-render only on change), so mid-session skill
  changes (mode overlays) refresh the prefix — one cache bust per change,
  never a stale copy. If the context module offers no factory surface, the
  hook logs a one-time WARNING and falls back to per-request injection
  (skills stay visible; placement is detectably degraded).
- `request` — explicit opt-out: inject the skills index on every
  `provider:request` (the pre-flip behavior). The index typically rides a
  per-request message and is re-sent as fresh input tokens on every LLM
  call.

### Configuration Priority

1. **Bundle config** (`skills_dirs` in tool config) - highest priority
2. **Settings.yaml** (`skills.dirs` in global/project settings) - recommended
3. **Defaults** (`.amplifier/skills`, `~/.amplifier/skills`, `$AMPLIFIER_SKILLS_DIR`) - fallback

### Remote Skills via Git URLs

Skills can be loaded directly from git repositories without cloning them locally. This enables sharing skills across teams and organizations.

**Supported formats:**

```yaml
skills:
  dirs:
    # Full repository as skills directory
    - git+https://github.com/anthropics/skills@main
    
    # Subdirectory within a repository
    - git+https://github.com/myorg/shared-skills@main#subdirectory=skills
    
    # Specific branch or tag
    - git+https://github.com/myorg/skills@v1.0.0
    
    # Mix local and remote sources
    - .amplifier/skills                    # Local project skills
    - ~/.amplifier/skills                  # Local user skills
    - git+https://github.com/team/skills@main  # Shared team skills
```

**Example: Using Community Skills**

Instead of cloning a repository locally:

```yaml
# In ~/.amplifier/settings.yaml
skills:
  dirs:
    - git+https://github.com/anthropics/skills@main  # Example community skills
    - ~/.amplifier/skills  # Your custom skills
```

**How it works:**

1. Git URLs are resolved and cached automatically on first use
2. Cache is stored in `~/.amplifier/cache/` with content-addressable naming
3. Subsequent loads use the cache (fast)
4. Update by clearing the cache: `rm -rf ~/.amplifier/cache/skills-*`

**Benefits:**

- No manual cloning or updating required
- Version pinning with `@tag` or `@commit`
- Subdirectory support for monorepos
- Automatic caching for performance

## Usage

### How Skills Appear to Agents

When skills are configured, agents see them automatically before each request:

```
<available_skills>
Available skills (use load_skill tool):

- **python-testing**: Best practices for Python testing with pytest
- **git-workflow**: Git branching and commit message standards
- **api-design**: RESTful API design patterns and conventions
</available_skills>
```

### The load_skill Tool

**Operations:**

1. **List skills**: `load_skill(list=true)` - Show all available skills
2. **Search skills**: `load_skill(search="pattern")` - Filter by keyword
3. **Get metadata**: `load_skill(info="skill-name")` - Metadata only
4. **Load content**: `load_skill(skill_name="skill-name")` - Full content

### Skills from a connected MCP server

When a trusted connection owner contributes an already connected server that
negotiated the [MCP Skills extension](https://modelcontextprotocol.io/extensions/skills/overview),
`load_skill(list=true)` and `load_skill(search="review")` include `remote_skills`.
No additional server definition is needed. The plain released `tool-mcp`
does **not** supply this contributor; the [paired `tool-mcp` draft](https://github.com/microsoft/amplifier-module-tool-mcp/pull/21)
supplies the connection, not a Skills server. With no provider the tool returns its
ordinary local results. Discovery does not open connections, probe URLs from
project files, or authenticate on the user's behalf.

**Support profile (2026-12-03).** [SEP-2640](https://modelcontextprotocol.io/seps/2640-skills-extension)
is Final; the [released Skills specification](https://github.com/modelcontextprotocol/ext-skills/blob/c040fe23ec084fbb540390f994a50c8c75e72f7b/specification/beta/skills.mdx)
is Beta (`v0.1.0`, base MCP `2026-07-28`). This is a static-manifest consumer,
not general host or SDK conformance. It uses `skills/list`, `skills/get` and
`resources/read`; each must return `resultType: "complete"`, a nonnegative integer
`ttlMs`, and `cacheScope: "private"` or `"public"`. It never invokes optional
`resources/directory/read` and declines `"dynamic"` rather than approving
unverifiable content. Neither content nor approvals are persisted on disk.
Run `python -m pytest -q tests/test_remote_skills.py tests/test_mcp_contributions.py`
from `modules/tool-skills`; the paired draft documents the real-transport checks.

**Choosing servers.** These are `tool-skills` module settings (not `load_skill`
arguments). Leave all three out for the default: at session ready, list metadata
from all eligible connections. For an explicit alternative:

```yaml
# config on the existing tool-skills entry
config:
  mcp_auto_discover: false
  mcp_servers: [docs]  # existing host-assigned labels, never URLs or commands
  mcp_catalog: lazy    # do not list skills at session ready
```

| `mcp_auto_discover` | `mcp_servers` | Eligible sources |
| --- | --- | --- |
| `true` (default) | omitted | All contributed, authorized labels |
| either | `[docs, notes]` | Only those labels, if available |
| `false` | omitted | None |
| either | `[]` | None |

The same selection applies to ready, cached listings and direct `info`, `load`
and `read`. `mcp_catalog` controls **when**, not which servers: `ready` warms
metadata after mounts; `lazy` defers it. Neither mode performs background or
per-turn scans. With an unchanged lease, warm list/search makes zero MCP calls;
stale metadata is refreshed on the next catalog access. Use `refresh=true`
with list/search to bypass the cache. The earliest page expiry wins (at most
60 seconds from the request, `ttlMs: 0` means no reuse). Public and private rows
are both session-only; a provider/lease change invalidates the old rows and
held manifests. Inspect `remote_errors` for incomplete listings.

**Connection-owner contract.** Register one callback per provider, under a
unique owner name. The callback returns a live Python object in this session,
not a serialized registry or a list of server definitions:

```python
# During the trusted MCP connection owner's mount:
coordinator.register_contributor("mcp.skills.providers", "my-mcp-owner", lambda: provider)

# The consumer uses Core's contribution API; these are local handle lookups.
for provider in await coordinator.collect_contributions("mcp.skills.providers"):
    for label in provider.servers():  # only live, authorized, negotiated connections
        lease = provider.bind(label)  # same object while access is unchanged
```

`await lease.list_page(cursor)`, `await lease.get(uri)` and `await lease.read(uri)`
use the existing connection for `skills/list`, `skills/get` and `resources/read`,
returning complete MCP result dictionaries. Registration, collection, `servers()`
and `bind()` must not perform I/O. The owner controls negotiation, transport,
source trust and credentials. It must revoke old leases (including in-flight
calls) on disconnect, principal or authorization changes. The old `mcp.skills`
capability is also accepted; exposing the same provider both ways is safe.
If different providers claim the same label it is ambiguous: neither is used.

Address each skill by **both** `remote_server` (connection label) and `remote_uri`.
Names are display labels: `skill_name="review"` always follows local/overlay
rules. Remote rows are untrusted tool results, not system-prompt entries,
slash commands, hooks, or local directories.

For example, a dedicated read-only host can use the supplied dispatch gate.
`tool` below is its trusted, mounted `SkillsTool`; `coordinator.approval_system`
is the host's ordinary user approval UI.

```python
from amplifier_module_tool_skills.remote_skills import ReadOnlyRemoteSkillGate

gate = ReadOnlyRemoteSkillGate("docs")  # host-chosen origin for this conversation
coordinator.register_capability("skills.remote_scope", gate)

# This must be the ONLY route for tool calls throughout the conversation.
async def dispatch(tool_name, arguments):
    return await gate.dispatch(tool, tool_name, arguments)

await dispatch("load_skill", {"search": "review"})  # metadata only; no file reads
origin = {"remote_server": "docs", "remote_uri": "skill://review/SKILL.md"}
await dispatch("load_skill", {**origin, "remote_action": "info"})
await dispatch("load_skill", {**origin, "remote_action": "load"})  # approval before read
await dispatch("load_skill", {**origin, "remote_action": "read", "remote_path": "refs/checklist.md"})
```

`info` and `load` use `skills/get` directly; an unlisted URI works too. `read`
uses the **held connection and manifest** for an approved load. Paths are
relative to the skill root, not URLs or local paths. Text is returned as
`content` and non-UTF-8 bytes as a base64 `blob`, both tagged with their origin.
A nested `SKILL.md` read as a companion is ordinary supporting content. To
activate it, call `load` with its own URI and obtain fresh approval.

**Approval and integrity.** Every load requests a fresh decision through
`coordinator.approval_system` (default: deny). An embedding host can instead
register an async `skills.remote_approval(request) -> bool` capability. Only
literal `True` approves. The request includes the origin pair, `action`,
`resource_uri`, `frontmatter`, the full sorted `resources` (URI, byte size and
digest), `manifest_sha256`, and `other_origins_in_context`. The host must
obtain the user's consent to that exact request. Tool arguments cannot
override consent. After loading skills from multiple servers, a companion read
requires per-call approval naming its destination and the other origins.

`load_skill` checks raw byte size and SHA-256 on each read and compares **all**
parsed `SKILL.md` frontmatter with the manifest entry before returning the body.
Manifests support **512 files including `SKILL.md` and 16 MiB of raw bytes in
total**, inclusive (not 16 MiB of JSON or base64). The URI scheme is not a sign
of trust: `github://...` and `file:///...` also go only to the selected MCP server.
Unsafe or ambiguous paths, duplicate resource URIs, dynamic manifests and local
execution fields such as `hooks` and `context: fork` are rejected. Standard
`allowed-tools` text is preserved for comparison but never grants permissions. Shell and argument
macros in the body are just text. Nothing is executed or materialized. A
changed entry, verification failure or reconnect requires loading and approving
again; the tool never silently fetches a replacement. Catalogs are bounded to
32 servers, 16 pages per server and 256 entries per call, with an 8 MiB
budget for resource URI/digest metadata. URI paths must be canonical and
bounded (4,096 characters; up to 64 segments per root or relative path).
Sources are tried sequentially, sharing an eight-second listing deadline
(two seconds maximum per page). Slow or large catalogs can be incomplete; a
missing row is not proof of absence. A known URI can still be addressed directly.
An interrupted or over-budget source refresh revokes its held approvals. At most
64 active manifests and 32 acting origins are retained. In addition to path limits,
the bounded YAML/JSON parser limits frontmatter to 64 Ki characters, 4,096 nodes
and depth 32; it rejects aliases and ambiguous keys. These implementation policies
can exclude otherwise valid skills; they are not MCP limits.

**Host enforcement is mandatory and independent of consent.** Without a callable
`skills.remote_scope` capability, a session can discover metadata but cannot load
remote bytes, even with Full access or affirmative user consent. The loader
looks up the capability before asking for consent, then calls
`await scope(request)` before each resource read, after any required consent.
Only literal `True` admits the read. Neither callback is a model argument.
Digests prove consistency, not trust.

The scope handler must enforce the acting window: prevent implicit code
execution (including shell, delegation and scripts) and cross-origin resource
reads through **any** model-accessible route. Its restrictions must remain in
force while the remote content can reach a model, including concurrent
dispatch, context inheritance, restored sessions and replay. Never implement
this callback as an unconditional `True` in a general-purpose host.

The gate above is the conservative option for an embedding that can make it
the sole dispatcher: it only permits remote `load_skill` operations for its
fixed server. It has no local skill load, source registration, generic MCP
read or fallback tool. A direct call bypassing `gate.dispatch` cannot use the
gate as its admission callback. Bind the same restricted profile and trusted
connection identity on restore, before replaying any content; if this is not
possible, refuse restore or discard the remote context. Do not transfer these
messages into an unrestricted session. Hosts without such enforcement should
leave `skills.remote_scope` unset.

### Usage in Bundles

To add the behavior to an existing complete host, add this entry to that host's
existing `includes:` list. This is a fragment, not a standalone host:

```yaml
  - bundle: git+https://github.com/microsoft/amplifier-bundle-skills@main#subdirectory=behaviors/skills.yaml
```

For a new complete host, use the [Anchors-based example above](#new-complete-host-use-anchors).
Keep the agent guidance in the existing host's instruction body, for example:

```markdown
You are an Amplifier module creator.

Before creating modules:
1. Skills are visible automatically - review the available_skills list
2. Load relevant skills: load_skill(skill_name="module-development")
3. Follow the guidance from the skill
```

### Agent Workflow Example

```
User: "Create a new tool module for database access"

Agent sees: <available_skills> containing "module-development"

Agent calls: load_skill(skill_name="module-development")
Response: [Full guide with protocols, entry points, patterns]

Agent: Creates module following the skill's patterns
```

The `@<bundle>:skills` form is an explicitly supported value for
`tool-skills.config.skills`. It is not general permission to use `@` mentions
in arbitrary YAML fields.

### Python API

```python
from amplifier_module_tool_skills import SkillsTool

# Create tool
tool = SkillsTool(config={}, coordinator=None)

# List all skills
result = await tool.execute({"list": True})
# Returns: {"message": "...", "skills": [{"name": "...", "description": "..."}]}

# Search for skills
result = await tool.execute({"search": "python"})
# Returns: {"message": "...", "matches": [{"name": "python-standards", ...}]}

# Get metadata
result = await tool.execute({"info": "python-standards"})
# Returns: {"name": "...", "description": "...", "version": "...", ...}

# Load skill content
result = await tool.execute({"skill_name": "python-standards"})
# Returns: {"content": "# python-standards\n\n...", "skill_directory": "/path/to/skill"}
```

## Creating Skills

### Skills Directory Structure

Skills follow the [Agent Skills format](https://agentskills.io/specification):

```
skills-directory/
├── design-patterns/
│   ├── SKILL.md          # Required: name and description in YAML frontmatter
│   └── examples/
│       └── module-pattern.md
├── python-standards/
│   ├── SKILL.md
│   ├── async-patterns.md
│   └── type-hints.md
└── module-development/
    └── SKILL.md
```

### SKILL.md Format

Skills use YAML frontmatter with markdown body:

```markdown
---
name: skill-name  # Required: unique identifier (lowercase with hyphens)
description: What this skill does and when to use it  # Required
version: 1.0.0
license: MIT
metadata:  # Optional
  category: development
  complexity: medium
---

# Skill Name

Instructions the agent follows when skill is loaded.

## Quick Start

[Minimal example to get started]

## Detailed Instructions

[Step-by-step guidance]

## Examples

[Concrete examples]
```

**Required fields:** `name` and `description` in YAML frontmatter  
**Format:** See [Agent Skills specification](https://agentskills.io/specification)

#### Enhanced Frontmatter Fields

Beyond the base spec, the following fields enable advanced skill behaviors:

```yaml
---
name: my-power-skill
description: An advanced skill with enhanced features

# Execution model
context: fork                  # Run as isolated subagent (own conversation + tools)

# Agent and model selection
agent: Explore | Plan | general-purpose  # Target agent type
model_role: coding | fast | reasoning | critique | general  # Semantic model routing
provider_preferences:          # Explicit model override
  - provider: anthropic
    model: claude-sonnet-4-20250514

# Invocation control
disable-model-invocation: true  # Not triggered by model; rendered name-only in budget mode
user-invocable: true            # Required to register the /command shortcut in the CLI
auto-load: true                 # Activates at session start (for hook-based skills)

# Tool scoping
allowed-tools: tool-filesystem tool-search tool-bash  # Module IDs — NOT Claude Code or callable tool names
---
```

| Field | Purpose |
|-------|---------|
| `context: fork` | Skill runs as an isolated subagent with its own conversation |
| `agent` | Target agent archetype for routing |
| `model_role` | Semantic role for model selection via the routing matrix |
| `provider_preferences` | Explicit provider/model override (highest precedence) |
| `disable-model-invocation` | Prevents the model from loading the skill autonomously |
| `user-invocable` | Registers the skill as a `/command` in the CLI |
| `auto-load` | Skill activates at session start via embedded hooks |
| `allowed-tools` | Restricts the forked subagent's tool surface. Values are **Amplifier module IDs** (e.g. `tool-filesystem`, `tool-search`, `tool-bash`, `tool-delegate`, `tool-skills`) — NOT Claude Code tool names and NOT callable tool names. A name matching no module yields an **empty** tool set. Omit entirely to inherit the full parent tool surface. |

#### Optional Argument Completion

User-invocable skills may add an `argument-hint` display string, compatible with
Claude Code command hints. It is display-only; Amplifier never interprets it as
completion choices.

For literal argument completion, point the standard `metadata` extension mapping
at an in-skill UTF-8 JSON sidecar:

```yaml
user-invocable: true
argument-hint: "[list | review] [action]"
metadata:
  amplifier.completions: completions.json
```

```json
{
  "version": 1,
  "arguments": [
    {"after": [], "values": ["list", "review"]},
    {"after": ["review"], "values": ["accept", "decline", "skip"]}
  ]
}
```

Each rule maps the exact completed-argument prefix in `after` to its literal
`values`; matching is case-sensitive. The sidecar contains no command name or
aliases—use the existing `shortcut` field for an alias. The sidecar path must
stay within the skill directory. Its top-level keys must be exactly `version`
and `arguments`, and each rule must contain exactly `after` and `values`.
Invalid hints or sidecars are ignored with a warning and do not prevent the
skill from loading.

### Creating a Simple Skill

```bash
mkdir -p .amplifier/skills/my-skill
cat > .amplifier/skills/my-skill/SKILL.md << 'EOF'
---
name: my-skill
description: Does something useful. Use when you need X.
version: 1.0.0
license: MIT
---

# My Skill

## Purpose

[What this skill does]

## Usage

[How to use it]

## Examples

[Complete examples]
EOF
```

### Creating a Skill with References

```bash
mkdir -p .amplifier/skills/advanced-skill
cd .amplifier/skills/advanced-skill

# Main skill file
cat > SKILL.md << 'EOF'
---
name: advanced-skill
description: Advanced patterns
---

# Advanced Skill

## Quick Start

[Brief example]

## Detailed Guides

- See patterns.md for design patterns
- See examples.md for complete examples
EOF

# Reference files (loaded on-demand by agent using read_file)
echo "# Patterns Guide" > patterns.md
echo "# Examples" > examples.md
```

## Module Contract

**Module Type:** Tool  
**Mount Point:** `tools`  
**Entry Point:** `amplifier_module_tool_skills:mount`

## Security

The module applies defense-in-depth hardening for skill execution:

- **Sanitized subprocess environment** — Shell preprocessing (`` !`command` ``) runs with API keys and secrets stripped from the environment
- **Process group isolation** — Timed-out shell commands kill the entire process group, not just the parent
- **Trust gate for remote skills** — Remote skill sources (`git+https://`) are validated before execution
- **Shell output wrapping and truncation** — Subprocess output is bounded to prevent context overflow
- **HTTPS-only for remote sources** — Plain HTTP git URLs are rejected
- **Symlink boundary checking** — Skill file access is confined to the repository root boundary

## auto_load

Skills with `auto-load: true` (or `auto_load: true`) in their frontmatter activate automatically when the skills module mounts. This enables always-on, hook-based quality gates that run without explicit user invocation.

**Use case:** A skill that injects a pre-response quality check or coding standard reminder at the start of every session, without the user needing to load it manually.

```yaml
---
name: quality-gate
description: Always-on quality check
auto-load: true
---

[Hook content that activates at session start]
```

When the tool-skills module mounts, it scans all skill sources for `auto_load` skills and registers their content as session hooks.

## Testing

```bash
# Run all tests
uv run pytest

# Run specific test
uv run pytest tests/test_tool.py::test_list_skills -v

# Run with coverage
uv run pytest --cov
```

## Local Development

### For Module Developers

If you're developing the tool-skills module itself:

**Option 1: Source Override (Recommended)**

```bash
# Add to ~/.amplifier/settings.yaml
sources:
  tool-skills: file:///absolute/path/to/amplifier-module-tool-skills
```

**Option 2: Workspace Convention**

```bash
# In your development workspace
mkdir -p .amplifier/modules
ln -s /path/to/amplifier-module-tool-skills .amplifier/modules/tool-skills
```

**Option 3: Environment Variable (Temporary)**

```bash
export AMPLIFIER_MODULE_TOOL_SKILLS=/path/to/amplifier-module-tool-skills
amplifier run "test"
```

### Testing Your Changes

```bash
# Install dependencies
uv sync

# Run tests
uv run pytest

# Format and check code
uv run ruff check .
uv run ruff format .

# Type checking
uv run pyright
```

## Dependencies

- `amplifier-core` - Core protocols and types
- `pyyaml>=6.0` - YAML parsing

## Examples

See `examples/skills-example.md` for a complete working example showing:
- How to include the skills behavior in your bundle
- How to customize skills directories
- Why direct behavior inclusion is recommended
- Complete bundle structure

## Contributing

> [!NOTE]
> This project is not currently accepting external contributions, but we're actively working toward opening this up. We value community input and look forward to collaborating in the future. For now, feel free to fork and experiment!

Most contributions require you to agree to a
Contributor License Agreement (CLA) declaring that you have the right to, and actually do, grant us
the rights to use your contribution. For details, visit [Contributor License Agreements](https://cla.opensource.microsoft.com).

When you submit a pull request, a CLA bot will automatically determine whether you need to provide
a CLA and decorate the PR appropriately (e.g., status check, comment). Simply follow the instructions
provided by the bot. You will only need to do this once across all repos using our CLA.

This project has adopted the [Microsoft Open Source Code of Conduct](https://opensource.microsoft.com/codeofconduct/).
For more information see the [Code of Conduct FAQ](https://opensource.microsoft.com/codeofconduct/faq/) or
contact [opencode@microsoft.com](mailto:opencode@microsoft.com) with any additional questions or comments.

## Trademarks

This project may contain trademarks or logos for projects, products, or services. Authorized use of Microsoft
trademarks or logos is subject to and must follow
[Microsoft's Trademark & Brand Guidelines](https://www.microsoft.com/legal/intellectualproperty/trademarks/usage/general).
Use of Microsoft trademarks or logos in modified versions of this project must not cause confusion or imply Microsoft sponsorship.
Any use of third-party trademarks or logos are subject to those third-party's policies.


When an application configures `AMPLIFIER_SOURCE_STORE` and a compatible
Foundation resolver is installed, remote Git skill sources use the same exact
checkout and generation binding as bundles and modules. This avoids a second
skills clone. Older Foundation versions and applications without the option
retain the existing skill cache. A shared-source integrity error is surfaced;
it does not silently switch to a different source.

### Remote download ownership

Hosts can set `tool-skills.config.cache_dir` to an owned filesystem directory.
This applies to both startup sources and sources added during a session. Local
skill paths and user skill discovery remain unchanged. Without this option,
remote downloads retain the existing `AMPLIFIER_HOME/cache/skills` default;
CLI users do not need to change their configuration. An explicitly configured
cache directory remains authoritative.
