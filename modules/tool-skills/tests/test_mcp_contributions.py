"""Offline contribution/lifecycle integration through the real Core coordinator."""

import copy
import hashlib

import pytest
import pytest_asyncio
from amplifier_core import HookResult, ModuleCoordinator, ToolResult
from amplifier_module_tool_skills import SkillsTool, mount, on_session_ready

pytestmark = pytest.mark.asyncio

CHANNEL = "mcp.skills.providers"
LOCAL_ROW = {"name": "local-guide", "description": "Local reference guide."}


class StableProvider:
    """An already-connected provider with one stable, metadata-only lease."""

    def __init__(self, server="docs", ttl_ms=60000):
        self.server = server
        self.ttl_ms = ttl_ms
        self.calls = []
        self.uri = f"skill://{server}/remote-guide/SKILL.md"
        data = b"---\nname: remote-guide\ndescription: Remote reference guide.\n---\nBody.\n"
        self.entry = {
            "uri": self.uri,
            "frontmatter": {
                "name": "remote-guide",
                "description": "Remote reference guide.",
            },
            "resources": [
                {
                    "uri": self.uri,
                    "size": len(data),
                    "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                }
            ],
        }

    def servers(self):
        return [self.server]

    def bind(self, server):
        assert server == self.server
        return self

    async def list_page(self, cursor=None):
        self.calls.append(("list", cursor))
        assert cursor is None
        return {
            "resultType": "complete",
            "ttlMs": self.ttl_ms,
            "cacheScope": "private",
            "skills": [copy.deepcopy(self.entry)],
        }

    async def get(self, uri):
        self.calls.append(("get", uri))
        raise AssertionError("Catalog discovery must not fetch individual skills")

    async def read(self, uri):
        self.calls.append(("read", uri))
        raise AssertionError("Metadata discovery must not read skill contents")


class LocalTool:
    name = "local_echo"
    description = "An unrelated local tool."

    @property
    def input_schema(self):
        return {"type": "object", "properties": {}}

    async def execute(self, params):
        return ToolResult(success=True, output={"echo": params})


def contribute(coordinator, provider):
    coordinator.register_contributor(CHANNEL, f"mcp-owner-{provider.server}", lambda: provider)


@pytest.fixture
def local_config(tmp_path):
    skill = tmp_path / "local-guide"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: local-guide\ndescription: Local reference guide.\n---\nLocal body.\n",
        encoding="utf-8",
    )
    return {
        "skills": [str(tmp_path)],
        "visibility": {"enabled": True, "placement": "request"},
    }


@pytest_asyncio.fixture
async def coordinator():
    instance = ModuleCoordinator()
    yield instance
    await instance.cleanup()


async def mount_skills(coordinator, config):
    cleanup = await mount(coordinator, config)
    assert callable(cleanup)
    coordinator.register_cleanup(cleanup)
    tool = coordinator.get("tools", "load_skill")
    assert isinstance(tool, SkillsTool)
    return tool


@pytest.mark.parametrize("provider_first", [True, False], ids=["provider-first", "skills-first"])
@pytest.mark.parametrize("catalog", [None, "lazy"], ids=["default-ready", "lazy"])
@pytest.mark.parametrize(
    "catalog_request", [{"list": True}, {"search": "reference"}], ids=["list", "search"]
)
async def test_contributed_discovery_after_both_mount_orders(
    coordinator, local_config, provider_first, catalog, catalog_request
):
    providers = [StableProvider("docs"), StableProvider("other")]
    config = dict(local_config)
    if catalog is not None:
        config["mcp_catalog"] = catalog

    if provider_first:
        for provider in providers:
            contribute(coordinator, provider)
    tool = await mount_skills(coordinator, config)
    if not provider_first:
        for provider in providers:
            contribute(coordinator, provider)

    assert coordinator.get_capability("mcp.skills") is None
    assert all(provider.calls == [] for provider in providers), "Mount must not scan MCP"
    await on_session_ready(coordinator)
    expected = [("list", None)] if catalog is None else []
    assert all(provider.calls == expected for provider in providers)

    listing = await tool.execute(catalog_request)
    assert listing.success, listing
    assert listing.output["skills" if "list" in catalog_request else "matches"] == [LOCAL_ROW]
    assert {
        (row["remote_server"], row["remote_uri"], row["name"])
        for row in listing.output["remote_skills"]
    } == {(provider.server, provider.uri, "remote-guide") for provider in providers}
    assert all(provider.calls == [("list", None)] for provider in providers)
    assert coordinator.get_capability("skills_discovery").list_skills() == [
        ("local-guide", "Local reference guide.")
    ]


@pytest.mark.parametrize("catalog", ["ready", "lazy"])
async def test_descriptions_hooks_events_and_local_tools_do_not_scan(
    coordinator, local_config, catalog
):
    # A warm snapshot could hide an unintended scan in ready mode.
    provider = StableProvider(ttl_ms=0)
    contribute(coordinator, provider)
    events = []

    async def record(event, data):
        events.append((event, dict(data)))
        return HookResult(action="continue")

    for event in ("skills:discovered", "skill:loaded", "skill:unloaded", "tool:pre", "tool:post"):
        coordinator.hooks.register(event, record, name=f"record-{event}")
    tool = await mount_skills(coordinator, {**local_config, "mcp_catalog": catalog})
    await coordinator.mount("tools", LocalTool(), name="local_echo")
    assert events[0][0] == "skills:discovered"
    assert events[0][1]["skill_names"] == ["local-guide"]
    assert provider.calls == []

    # Host schema/description inspection is not a catalog trigger, even pre-ready.
    for _ in range(3):
        assert tool.description
        assert tool.input_schema["properties"]["refresh"]["type"] == "boolean"
    assert provider.calls == []
    await on_session_ready(coordinator)
    before = list(provider.calls)
    assert before == ([("list", None)] if catalog == "ready" else [])

    for _ in range(2):
        assert tool.description and tool.input_schema
        visibility = await coordinator.hooks.emit("provider:request", {"messages": []})
        assert "local-guide" in (visibility.context_injection or "")
        assert "remote-guide" not in visibility.context_injection
        assert "Remote reference guide." not in visibility.context_injection
        await coordinator.hooks.emit("session:start", {})
        await coordinator.hooks.emit("tool:pre", {"tool_name": "local_echo"})
        result = await coordinator.get("tools", "local_echo").execute({"text": "local"})
        assert result.success and result.output == {"echo": {"text": "local"}}
        await coordinator.hooks.emit("tool:post", {"tool_name": "local_echo"})
        info = await tool.execute({"info": "local-guide"})
        loaded = await tool.execute({"skill_name": "local-guide"})
        assert info.success and loaded.success
        assert info.output["name"] == "local-guide"
        assert "Local body." in loaded.output["content"]
        assert not (await tool.execute({"skill_name": "remote-guide"})).success
        assert not (await tool.execute({"info": "remote-guide"})).success
        assert provider.calls == before

    assert [event for event, _ in events].count("skill:loaded") == 2
    assert [event for event, _ in events].count("tool:pre") == 2
    assert [event for event, _ in events].count("tool:post") == 2
    await coordinator.cleanup()
    assert any(
        event == "skill:unloaded" and data["skill_name"] == "local-guide" for event, data in events
    )
    assert provider.calls == before


async def test_no_provider_preserves_local_only_public_results(coordinator, local_config):
    tool = await mount_skills(coordinator, local_config)
    baseline = SkillsTool(local_config, None, resolved_dirs=tool.skills_dirs)
    assert await coordinator.collect_contributions(CHANNEL) == []
    await on_session_ready(coordinator)

    for params in (
        {"list": True},
        {"search": "reference"},
        {"search": "not-present"},
        {"info": "local-guide"},
        {"skill_name": "local-guide"},
    ):
        actual = await tool.execute(params)
        expected = await baseline.execute(params)
        assert actual.success, actual
        assert actual.model_dump() == expected.model_dump()
        assert not any(key.startswith("remote_") for key in actual.output)
