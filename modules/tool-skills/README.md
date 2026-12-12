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

### Ordered sources

Configured sources are evaluated in their authored order, **first name wins**,
including interleaved local paths, Git URLs and `@namespace:path` references.
Namespace resolution may wait until the first provider request, but that does
not lower its priority. Hook auto-loading waits for deferred sources to settle,
so a provisional lower-priority skill cannot activate hooks. Explicit sources
that fail do not silently enable default directories. Defaults apply when no
sources are configured.

### Official MCP-distributed skills

An embedding host can compose the official
[`io.modelcontextprotocol/skills` Beta extension](https://github.com/modelcontextprotocol/ext-skills/blob/c040fe23ec084fbb540390f994a50c8c75e72f7b/specification/beta/skills.mdx)
through its **existing** MCP connections. Add an explicit source alongside
filesystem, Git and namespace sources:

```yaml
tools:
  - module: tool-skills
    config:
      skills:
        - .amplifier/skills
        - "@mybundle:skills"
        - type: mcp
          server: docs
```

`server` is the host-assigned connection identity, not the remote server's
self-reported name. Connection configuration, account authorization, source
admission and child propagation belong to the host. This module opens no
connection, imports no MCP client and depends on no particular application.
It does not register arbitrary MCP sources through the model-facing `source`
argument.

Explicit list/search requests build metadata from `skills/list` without
downloading any file. Provider requests and local skill operations never
enumerate MCP sources. Remote names, URIs, descriptions and diagnostics remain
untrusted tool-result data; they are not injected into the system prompt or
the local `SkillsDiscovery` catalog. Automatic visibility supplies only a fixed
host-authored discovery hint. This also applies after a remote listing.
Every remote identifier includes both origins:
`mcp://<percent-encoded-server>/<percent-encoded-full-SKILL.md-URI>`.
Use the exact identifier from `load_skill(list=true)` or search results.
Same-named local skills keep their existing precedence; remote names never
substitute for local names or skills from another server.

```text
load_skill(server="docs", uri="skill://demo/SKILL.md")
load_skill(skill_name="<exact remote identifier>", resource="references/help.md")
load_skill(skill_name="<exact remote identifier>", directory="references")
load_skill(skill_name="<exact remote identifier>", refresh=true)
load_skill(list=true, refresh=true)
```

Direct `server` + `uri` loading calls `skills/get` without catalog enumeration,
including skills omitted
from an empty or partial listing. A URI scheme alone never establishes a skill.
Files are fetched only on load/read. Each read verifies raw-byte length and
SHA-256; `SKILL.md` additionally verifies the entire parsed frontmatter.
Companions are restricted to the held complete manifest. Directory listings are
derived from that manifest, a permitted Beta behavior; no unadvertised
`resources/directory/read` call or newly listed file can enlarge it.

The implementation accepts the normative 512 resources/16 MiB per-skill limits.
Dynamic manifests are explicitly unsupported, as the Beta permits. Unsupported
extensions and malformed entries appear in source diagnostics; other sources
remain usable, without substituting an ordinary resource reader for Skills.
Refresh fetches the current manifest and revokes content-bound permissions if
its resources or frontmatter changed. Integrity failures return no content.
Digests establish consistency, **not trust in the server**.

MCP results always identify the server and resource URI. They have no
`skill_directory`: use `load_skill` for companions, not `read_file`. The cache
is session-private memory, keyed by server, skill URI, manifest binding and file
URI, and rehashed on every use. No remote bytes are written into filesystem
skill discovery paths. Disconnect/removal cannot turn cached bytes into local
skills. Binary companions are returned as verified base64 with origin metadata;
nested `SKILL.md` files read as companions remain data, never activation.
When a nested file contains relative references, pass its returned
`reference_base` as `relative_to` on the next resource read. This resolves the
reference against that nested directory without activating the nested skill.
Catalog snapshots are bound to current source authority and connection
incarnation, and expire at the earliest page TTL. A successful empty/smaller
refresh replaces listing membership; a failed refresh never publishes partial
pages or presents the old snapshot as current. Omission and TTL expiry do not
revoke a directly addressable URI or remove restrictions on already loaded text.
Known-name inspection revalidates expired metadata through `skills/get`.
Source/account replacement or disconnect quarantines old metadata and cached
bytes; old acting scopes remain enforced. Held companion metadata comes from
the held manifest, not from mutable listing membership.

Resource TTLs expire independently of held manifest integrity. Explicit catalog
refresh retries unavailable sources. Discovery has a 60-second whole-operation
deadline, including queued discovery, all sources/pages and identity checks.
Per-source discovery additionally permits at most 1,024 pages, 1,024 entries and
64 MiB serialized manifest metadata. These are discovery work limits, not smaller
resource/content limits; 512-entry catalogs and the 512-resource/16-MiB per-skill
boundary remain supported. Cancellation starts no automatic retry.

Remote frontmatter is preserved for inspection and equality checks, but hooks,
shell preprocessing, model/fork selection and `allowed-tools` are not executed
or treated as permission grants. The host must enforce the Beta's per-skill
code-execution approval, per-call cross-server resource approval, and fresh
nested-skill activation consent. Ordinary discovery and safe same-skill reads
do not acquire an extra approval workflow here.

#### Embedding interface

Before first provider request/use, supply these coordinator capabilities:

* `mcp.skills_clients`: a mapping from selected host server IDs to existing
  clients/proxies. Each has `skills_supported: bool`,
  `async skills_list(*, cursor=None)`, `async skills_get(uri)`,
  `async skills_read_resource(uri)`, and optionally
  `async skills_directory_read(uri, *, cursor=None)`. Results preserve the
  official wire dictionaries, including `resultType`, `ttlMs`, `cacheScope`
  and raw text/blob content. The transport owner supplies mandatory request
  metadata and negotiates extension/resources capabilities.
  Every client also supplies current source authority and connection identity:
  native clients expose nonempty `source_binding`, `session` and
  `is_connected`; remote proxies provide `async skills_source()` returning
  nonempty opaque `binding` and `generation` strings after checking the current
  caller, selection, connection and account. That identity query must not
  enumerate, reconnect, rebind, or disclose credentials. Missing identity support
  fails closed, rather than falling back to a server label. Unified implements
  this query on its existing private Skills bridge.
* `mcp.skills_policy`: asynchronous `observe(server, entry, binding)`,
  `activate(server, entry, binding)`,
  `check(server, skill_uri, binding, resource_uri)`, and
  `invalidate(server, skill_uri, binding)`. `entry` is the full official manifest;
  `binding` is `SkillEntry.binding`. Policy methods return `None` on success or
  raise an actionable `PermissionError`/`ValueError`. A missing policy allows
  metadata discovery but refuses activation.

`observe` does not prompt; it notices changed content-bound approvals.
`check` admits reads from an observed manifest, including the initial read before
activation, and applies current authorization even for cached bytes.
After byte/frontmatter verification, `activate` establishes acting-window
execution/resource controls before content can enter model context.
`invalidate` revokes the old binding. Hosts validate entries and
bindings against their own connection/account/session records rather than
trusting a worker-supplied grant. They can reuse `parse_entry`/`SkillEntry.binding`
from this module rather than implement a second manifest parser.

The acting window cannot end at invocation return or a model-requested unload:
it lasts at least until the skill leaves model context. Hosts retain all active
origins, propagate them when context is inherited by a child, and retire them
only when context removal is known. Retaining the set for the session lifetime
is the conservative permitted alternative. Cache cleanup does not end that
window. Native and application-specific bridge enforcement must be qualified
with their owning modules; fixture loader tests alone do not prove that boundary.

#### Shared acting-window policy and host adapters

`amplifier_module_tool_skills.mcp_policy` supplies `SkillPolicy`, `ToolEffect`
and async `install_policy`. Native CLI and application hosts use this same
implementation; they supply connection identity, explicit user consent and
private session persistence rather than maintain another manifest/grant store.

```python
policy = SkillPolicy(
    validate_source=validate_actual_connection_manifest,
    request_consent=request_explicit_skill_consent,
    save_state=save_private_session_state,
    initial_state=trusted_saved_state,
)
await install_policy(
    session.coordinator, policy, classify_concrete_tool,
    children_enforced=True,
)
```

Install in Foundation's `before_initialize(session)` callback for root, resumed
and spawned sessions. `validate_source(server, entry, binding)` must validate
the actual selected, connected, host-observed manifest and return an opaque
configuration/account binding. It is called again before guarded operations;
model-supplied origin fields cannot mint authority. The callback must retain
observed historical manifests while their text remains in context, and reject
removed/rebound connections. No credentials belong in the exported state.

`request_consent(request)` returns literal `True` only following actual user
approval. The request names `kind` (`execution`, `activation` or `cross_origin`),
`server`, `uri`, `binding`, `source_binding` and the full `entry`. Execution may
include `tool_name`; cross-origin reads include `target_server` and
`resource_uri`. Source admission and ordinary Full access are not this consent.
Execution approval is reusable for the same whole manifest, not a prompt for
each command. Nested activation has its own consent; `allowed-tools` is inert.
After an explicitly approved origin advertises a replacement manifest, discovery
still does not prompt, but loading the replacement requires fresh activation
consent before its body is returned. Activation approval does not grant execution.
Origins that have never received approval retain prompt-free discovery and
ordinary first loading.

Revoking execution consent is not removing source/resource admission. An unchanged
same-origin companion may still be read, including from cache, after current
source/account and held-manifest checks plus raw-byte verification. It cannot
authorize execution or erase the acting window. A changed/invalid manifest,
tampered bytes, lost source access and cross-origin requests retain their separate
invalidation, integrity and permission controls.

The installer preserves existing execution wrappers, guards already-mounted
tools and intercepts future mounts. It registers `mcp.skills_policy` and
`mcp.skills_resource_guard`, plus the synchronous host-only
`mcp.skills_guard_executor(raw_tool) -> raw_tool`. Host registration views that
retain an earlier mount callable must invoke this guard **before** constructing
work/media wrappers or capturing the raw executor. It is the same idempotent
guard used by normal mounts, not a second policy. Repeated calls for the same
tool preserve its guarded callable; immutable executors fail closed. Wrappers
must keep their own `execute` assignment local rather than forward it to their
delegate, and must not replace the guarded raw executor afterward. A callable
captured before guarding is not retroactively protected.
`classify_concrete_tool(tool, arguments)` returns
`ToolEffect("read" | "execute" | "delegate" | "resource", server=..., uri=...)`.
Classification is trusted host code using the actual tool/operation, never a
model's claim that a command is unrelated to a skill. Unknown execution routes
need the execution gate. Safe reads remain usable without execution consent.
While remote instructions remain in context, ambiguous command attribution
cannot bypass consent: the host presents a scoped approval or an actionable
decline, not a silent global tool shutdown.
If an active origin can no longer be verified, its reusable grants remain revoked.
An explicit human `source_unverifiable`/`one_operation` decision may authorize one
guarded execution under the retained text. It is not persisted as a grant and
does not restore source access, activate replacement content, or permit old
companion reads. The next execution asks again. Revocation or another authority
change during that decision refuses the operation. A newly loaded current origin
has its own grants and may provide its own companions without erasing old text.
The shared local-fork path additionally checks the current policy immediately
before each shell-preprocessing command and before child dispatch; classifying
`load_skill` as a read cannot bypass these internal execution checks. Ordinary
inline reads remain prompt-free; delegation (including command-free clean forks),
source fetching/registration and activation of local hooks require the active
remote origin's execution consent. A model-authored child instruction can relay
remote instructions even when no parent history is copied. This parent-side
execution gate does not change a clean child's actual context-transfer witness
or grant it inherited permissions.
Local forks also supply producer-owned `session_metadata.context_inherited`,
always a boolean derived from the actual filtered messages embedded in the
instruction, not from arguments or requested depth alone. Hosts must consume
that witness before child initialization and preserve it on resume. An absent
`parent_messages` spawn argument does not prove that the instruction is clean.
If a concrete executor is immutable, this installer refuses it rather than
substituting a registry-only proxy that leaves retained references unguarded.
A failed future installation disables activation/execution enforcement until
the host restores a verified adapter; repeating installation is not recovery.

An application with its own concrete dispatch wrapper can instead call
`policy.guard_tool(name, arguments, effect=...)` immediately before execution,
then call `bind_enforcement(children_enforced=...)` after its adapter is installed.
`tool:pre` observation alone is not enforcement. Nested dispatch and later
mounts must traverse the same boundary. The shared MCP module calls
`guard_resource(actual_server, uri)` at final wire dispatch; its returned
synchronous recheck rejects permission changes while awaiting transport/auth.
Cached disclosures call `check_cached`, since they have no wire dispatch.
Hosts using policy proxies must expose that method too.

`export_state()` and constructor `initial_state` use the host's trusted private
store, never model-supplied metadata. `inherit_from(parent)` is called before
initializing a context-inheriting child and shares live revocation while copying
its active origins; clean children use a new policy. Related in-process state
sinks are updated on grants/revocations. Separate processes must use the host's
authoritative policy bridge, not independent copied stores. The child adapter
must be present before setting `children_enforced=True`.
For a cold child/fork without a live authoritative family store, construct with
`reuse_grants=False`: origins and revocations survive but consent must be fresh.
A resumed in-process child can `await reconnect_parent(parent)` before installing
enforcement; this preserves child-added origins and adopts current parent
authority without importing stale child grants.
Version-1 snapshots now include additive `approval_origins` pairs to remember
which origins require renewed approval after a manifest replacement. These are
not grants. The marker survives revocation and shared/cold-child restoration.
Older snapshots remain readable: existing grants and revoked identities
conservatively establish prior approval; a snapshot with neither stays prompt-free.
Do not downgrade an active policy family to code that drops this consent history.

`authority_revision` is a read-only monotonic value also present in snapshots.
Hosts can mirror it to their authenticated final-dispatch bridge to reject
revocation while a transport/account check awaits; it is not a remote credential
or permission grant. Bind the mirror to the actual worker instance/generation,
not just a restored integer or a count of persistence callback invocations.

`await grant(server, uri, binding, kind="execution")` requests actual consent;
it does not accept an `approved=True` shortcut. `await revoke(...)` removes
grants without discarding context origins or restarting work. Content changes
revoke earlier grants; old still-active content remains identified and needs
explicit consent again if execution is requested. Failed persistence prevents
further guarded execution until verified host state is restored. No execution
approval causes automatic retry of a previously denied call.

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

### Runtime skill hooks

Hooks from sources registered through `load_skill(source=...)` require a
host-owned activation decision, whether the selector is local, a bundle
namespace, or a Git URL. Registering or reading knowledge alone does not request
approval. Skill frontmatter and model arguments cannot grant hook authorization.

Activation uses the existing `coordinator.approval_system.request_approval`
interface with options `allow` / `deny`, a 60-second adapter timeout, and default
`deny`. A 65-second outer bound lets the adapter apply its own timeout first.
Only the exact `allow` response authorizes activation. The host may apply
applicable existing user delegation; this module does not mandate a new human
checkpoint or implement the host's delegation policy.

Explicit `allow` and `deny` decisions are cached only in this tool's session, for
the exact skill name, original source selector, resolved skill directory, and
canonical hook configuration (including events, matchers, commands and prompts). Changed scope
requires another decision. Refusal, an unavailable approval system, errors, or
unexpected responses leave the skill text usable and expose `hooks_authorized`
and `hooks_status` in the result. Repeated identical explicit denials do not prompt
again in that session. Unavailable adapters, exceptions, timeouts, and unrecognized
responses are not cached; an explicit later load may retry after recovery.
Cancellation propagates without a cached decision or hook activation. Unrelated
activation scopes do not wait on a shared module-wide approval lock.
Existing hooks for that skill name are unloaded before a runtime activation
attempt; refused events contain no executable hook config.
Both explicit loading and the auto-load path use this boundary. Registering a
runtime source alone does not newly trigger auto-loading.

Events add producer-owned `provenance` (`selector`, `registration`) and a literal
boolean `hooks_authorized`. Hook configurations are detached copies so consumer
path expansion cannot mutate the authorized metadata. Preprocessing `trusted`
and MCP `origin` retain their separate meanings: hook authorization does not
enable remote shell preprocessing or bypass the MCP acting-window policy.

**Compatibility scope:** Configured/default source hooks, including configured
Git sources, retain the legacy composition policy without a new approval
requirement. They are not independently authorization-verified by this change.
Older consumers are protected by producer-side filtering and unload events.
Older producers omit the new decision; consumers may retain legacy behavior,
which is not covered by this runtime-authorization guarantee. This boundary is
not a sandbox, does not detect every way files enter a configured directory, and
does not bind external script bytes beyond the exact configured command/path.
Hosts remain responsible for their approval adapter and applicable delegation.
Discovery of resolved configured roots is a mount-time snapshot, not a live
rescan: writing a new skill directory after discovery does not make its name
loadable without source registration. An explicitly configured namespace that
resolves later is still part of the accepted configured-composition contract;
this boundary does not redesign that trust policy.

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
