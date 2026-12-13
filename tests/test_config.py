"""Plugin config comes from AstrBotConfig and does not grant permissions when it is wrong."""

import json
from pathlib import Path

import pytest
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.provider.entities import ProviderRequest

from astrbot_plugin_qq_official_v2extensions.group_tools import FLAG_TTL, TOOL_NAMES, GroupToolError
from astrbot_plugin_qq_official_v2extensions.main import QQV2Extensions
from astrbot_plugin_qq_official_v2extensions.plugin_config import (
    QUERY_TOOLS, WRITE_TOOLS, ExtensionSettings,
)

from test_group_tools import build, event as group_event
from test_menu import Service, event, plugin

ROOT = Path(__file__).resolve().parents[1]


def schema():
    return json.loads((ROOT / "_conf_schema.json").read_text())


def test_config_offers_all_group_tools_with_separate_write_permissions():
    data = schema()
    assert set(data) == {"chat", "group_tools", "advanced"}
    assert data["advanced"]["collapsed"] is True
    assert "collapsed" not in data["chat"] and "collapsed" not in data["group_tools"]
    query = data["group_tools"]["items"]["query_tools"]
    write = data["group_tools"]["items"]["write_tools"]
    assert query["type"] == "list" and query["render_type"] == "checkbox"
    assert write["type"] == "list" and write["render_type"] == "checkbox"
    assert query["options"] == list(QUERY_TOOLS) and query["default"] == list(QUERY_TOOLS)
    assert write["options"] == list(WRITE_TOOLS) and write["default"] == []
    assert len(query["labels"]) == len(query["options"])
    assert len(write["labels"]) == len(write["options"])
    assert write["obvious_hint"] is True
    assert data["group_tools"]["items"]["member_profile_readers"]["default"] == "group_admin"
    assert data["group_tools"]["items"]["member_profile_readers"]["options"] == ["group_admin", "everyone"]
    assert data["chat"]["items"]["menu_enabled"]["default"] is True
    assert data["chat"]["items"]["markdown_allowed"]["default"] is True
    assert data["chat"]["items"]["keyboard_allowed"]["default"] is True
    assert "Markdown" in data["chat"]["items"]["keyboard_allowed"]["hint"]
    for item in data["advanced"]["items"].values():
        assert item["type"] == "int"
        assert set(item["slider"]) == {"min", "max", "step"}
    assert data["advanced"]["items"]["keyboard_timeout_seconds"]["default"] == 30
    assert data["advanced"]["items"]["cache_seconds"]["default"] == 0
    assert data["advanced"]["items"]["approval_ttl_seconds"]["default"] == 300
    assert set(QUERY_TOOLS) | set(WRITE_TOOLS) == TOOL_NAMES
    assert not (set(QUERY_TOOLS) & set(WRITE_TOOLS))


def test_defaults_and_bad_values_do_not_open_permissions():
    settings = ExtensionSettings(None)
    assert settings.menu_enabled is True
    assert settings.markdown_allowed is True
    assert settings.keyboard_active is True
    assert settings.tools_enabled is True
    assert settings.query_tools == frozenset(QUERY_TOOLS)
    assert settings.write_tools == frozenset()
    assert settings.profile_readers == "group_admin"
    assert settings.keyboard_timeout == 30
    assert settings.cache_seconds == 0
    assert settings.approval_ttl == FLAG_TTL == 300
    assert settings.allows("get_group") is True
    assert settings.allows("mute_members") is False

    broken = ExtensionSettings({
        "chat": {"menu_enabled": "yes", "markdown_allowed": 1, "keyboard_allowed": True},
        "group_tools": {
            "enabled": True,
            "query_tools": ["kick_members", "get_group", 1],
            "write_tools": ["mute_members", "bypass_admin"],
            "member_profile_readers": "all",
        },
        "advanced": {
            "keyboard_timeout_seconds": 0,
            "cache_seconds": True,
            "approval_ttl_seconds": 99999,
        },
    })
    assert broken.menu_enabled is False
    assert broken.markdown_allowed is False
    assert broken.keyboard_active is False
    assert broken.query_tools == frozenset({"get_group"})
    assert broken.write_tools == frozenset({"mute_members"})
    assert broken.allows("kick_members") is False
    assert broken.profile_readers == "group_admin"
    assert broken.keyboard_timeout == 30
    assert broken.cache_seconds == 0
    assert broken.approval_ttl == 300

    closed = ExtensionSettings({"chat": [], "group_tools": [], "advanced": []})
    assert closed.menu_enabled is False
    assert closed.tools_enabled is False
    assert closed.allows("get_group") is False
    assert closed.profile_readers == "group_admin"
    assert closed.approval_ttl == 300

    empty = ExtensionSettings({"group_tools": {"query_tools": [], "write_tools": []}})
    assert empty.tools_enabled is True
    assert empty.allows("get_group") is False
    assert empty.allows("kick_members") is False
    assert empty.public_names() == set()


def test_schema_roundtrip_uses_astrbot_config(tmp_path, monkeypatch):
    root = tmp_path / "astrbot-root"
    root.mkdir()
    monkeypatch.setenv("ASTRBOT_ROOT", str(root))
    from astrbot.core.config.astrbot_config import AstrBotConfig

    path = root / "plugin_config.json"
    config = AstrBotConfig(config_path=str(path), schema=schema())
    assert config["chat"]["keyboard_allowed"] is True
    assert config["group_tools"]["write_tools"] == []
    assert config["group_tools"]["query_tools"] == list(QUERY_TOOLS)
    assert config["group_tools"]["member_profile_readers"] == "group_admin"
    assert config["advanced"]["keyboard_timeout_seconds"] == 30
    assert config["advanced"]["cache_seconds"] == 0
    assert config["advanced"]["approval_ttl_seconds"] == 300
    config["group_tools"]["query_tools"] = []
    config["group_tools"]["write_tools"] = ["change_blacklist"]
    config["chat"]["menu_enabled"] = False
    config.save_config()
    loaded = ExtensionSettings(AstrBotConfig(config_path=str(path), schema=schema()))
    assert loaded.public_names() == {"qq_v2_change_blacklist"}
    assert not loaded.keyboard_active


async def test_request_hook_removes_only_disabled_group_tools():
    owner = plugin()
    owner.config = {"group_tools": {"query_tools": ["get_group"]}}
    group = event(reply_ref={"source": "signed"})

    def request():
        tools = ToolSet()
        for name, module in (
            ("qq_v2_get_group", QQV2Extensions.__module__),
            ("qq_v2_kick_members", QQV2Extensions.__module__),
            ("qq_v2_list_members", "other_plugin.main"),
        ):
            tools.add_tool(FunctionTool(name=name, description=name, parameters={}, handler_module_path=module))
        return ProviderRequest(func_tool=tools)

    current, other = request(), request()
    await owner.hide_disabled_group_tools(group, current)
    assert [tool.name for tool in current.func_tool] == ["qq_v2_get_group", "qq_v2_list_members"]
    assert other.func_tool.get_tool("qq_v2_kick_members")
    for item in (event(kind="C2C_MESSAGE_CREATE"), event(platform="other"), event()):
        req = request()
        await owner.hide_disabled_group_tools(item, req)
        assert [tool.name for tool in req.func_tool] == ["qq_v2_list_members"]
    owner.config = {"group_tools": {"enabled": False}}
    await owner.hide_disabled_group_tools(group, other)
    assert [tool.name for tool in other.func_tool] == ["qq_v2_list_members"]


async def test_session_disabled_plugin_cannot_run_a_tool():
    owner = plugin()
    owner.group_tools, native, _, now = build()
    item, _ = group_event(now)
    item.plugins_name = []
    assert json.loads(await owner.tool_get_group(item))["error"]["code"] == "tool_disabled"
    assert not native.calls


async def test_disabled_write_does_not_call_qq_and_members_cannot_read_others():
    tools, native, _store, now = build()
    item, _reply = group_event(now)
    with pytest.raises(GroupToolError, match="turned off"):
        await tools.call(item, "mute_members", member_openids=["member-1"], duration_seconds=60)
    assert native.calls == []

    tools, native, _store, now = build(role="member")
    item, _reply = group_event(now)
    for name, args in (
        ("get_member", {"member_openid": "member-1"}),
        ("list_members", {}),
        ("find_known_members", {"query": "One"}),
    ):
        with pytest.raises(GroupToolError, match="administrator"):
            await tools.call(item, name, **args)
    assert all(call[2][1] != "member-1" for call in native.calls if call[0] == "group_member")
    own = await tools.call(item, "get_member", member_openid="actor-1", refresh=False)
    assert own["member_openid"] == "actor-1"

    tools, _native, _store, now = build(role="member", profiles="everyone")
    item, _reply = group_event(now)
    member = await tools.call(item, "get_member", member_openid="member-1", refresh=False)
    assert member == {"member_openid": "member-1", "username": "One", "member_role": "member", "bot": False}


async def test_member_cache_hits_until_the_ttl_and_ignores_an_unbounded_ttl():
    tools, native, _store, now = build(cache_seconds=30)
    item, _reply = group_event(now)
    await tools.call(item, "get_member", member_openid="member-1", refresh=False)
    await tools.call(item, "get_member", member_openid="member-1", refresh=False)
    targets = [call for call in native.calls if call[0] == "group_member" and call[2][1] == "member-1"]
    assert len(targets) == 1
    now[0] += 30
    await tools.call(item, "get_member", member_openid="member-1", refresh=False)
    await tools.call(item, "get_member", member_openid="member-1", refresh=True)
    targets = [call for call in native.calls if call[0] == "group_member" and call[2][1] == "member-1"]
    assert len(targets) == 3

    tools, native, _store, now = build(cache_seconds=99999)
    item, _reply = group_event(now)
    await tools.call(item, "get_member", member_openid="member-1", refresh=False)
    await tools.call(item, "get_member", member_openid="member-1", refresh=False)
    targets = [call for call in native.calls if call[0] == "group_member" and call[2][1] == "member-1"]
    assert len(targets) == 2


async def test_approval_ttl_uses_the_bounded_config_value():
    tools, _native, _store, now = build(writes=True, approval_ttl=60)
    item, _reply = group_event(now)
    listed = await tools.call(item, "list_join_requests")
    flag = listed["list"][0]["flag"]
    now[0] += 59
    assert (await tools.call(item, "approve_join_request", flag=flag, approve=True))["state"] == "succeeded"

    tools, _native, _store, now = build(writes=True, approval_ttl=60)
    item, _reply = group_event(now)
    listed = await tools.call(item, "list_join_requests")
    flag = listed["list"][0]["flag"]
    now[0] += 60
    with pytest.raises(GroupToolError, match="unused flag"):
        await tools.call(item, "approve_join_request", flag=flag, approve=True)

    tools, _native, _store, now = build(writes=True, approval_ttl=99999)
    item, _reply = group_event(now)
    listed = await tools.call(item, "list_join_requests")
    flag = listed["list"][0]["flag"]
    now[0] += FLAG_TTL - 1
    assert (await tools.call(item, "approve_join_request", flag=flag, approve=True))["state"] == "succeeded"


async def test_closed_menu_and_keyboard_stop_the_wake_without_calling_the_service():
    service = Service()
    owner = plugin(service=service)
    owner.config = {"chat": {"menu_enabled": False}}
    item = event(ref={"platform_id": "p"}, text="v2menu system")
    await owner.text_menu(item)
    assert item.stopped is True and item.call_llm is False and service.calls == []
    keyboard = event(reply_ref={"platform_id": "p"}, text="v2menu kb")
    await owner.keyboard_menu(keyboard)
    assert keyboard.stopped and not keyboard.call_llm and not service.keyboard_calls

    owner.config = {"chat": {"keyboard_allowed": False, "markdown_allowed": True}}
    keyboard = event(reply_ref={"platform_id": "p"}, text="v2menu kb")
    await owner.keyboard_menu(keyboard)
    assert keyboard.stopped is True and keyboard.call_llm is False and service.keyboard_calls == []

    owner.config = {"chat": {"keyboard_allowed": True, "markdown_allowed": False}}
    blocked = event(reply_ref={"platform_id": "p"}, text="v2menu kb home")
    await owner.keyboard_menu(blocked)
    assert blocked.stopped is True and blocked.call_llm is False and service.keyboard_calls == []

    plain = event(ref={"platform_id": "p", "generation": "current"}, text="v2menu md system")
    await owner.text_menu(plain)
    assert service.calls[0][2] == "md system" and service.calls[0][3]["plain"] is True
    assert plain.sent[0].use_markdown_ is False
    assert plain.stopped and not plain.call_llm
    assert not plain.sent[0].chain[0].text.startswith("键盘")
