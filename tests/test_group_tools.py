"""Group tools keep their own authority, flags and operation ledger."""

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from astrbot.core.provider.register import llm_tools
from astrbot.core.star.service_contract import component_requirements

from astrbot_plugin_qq_official_v2extensions.group_tools import (
    FLAG_TTL, SOURCE_WINDOW, TOOL_NAMES, GroupToolError, GroupTools,
)
from astrbot_plugin_qq_official_v2extensions.main import NAME, QQV2Extensions
from test_menu import Service, event as menu_event


PUBLIC_NAMES = {
    "qq_v2_get_group",
    "qq_v2_get_member",
    "qq_v2_list_members",
    "qq_v2_find_known_members",
    "qq_v2_list_mutes",
    "qq_v2_mute_members",
    "qq_v2_kick_members",
    "qq_v2_list_blacklist",
    "qq_v2_change_blacklist",
    "qq_v2_list_join_requests",
    "qq_v2_approve_join_request",
    "qq_v2_list_join_strategies",
    "qq_v2_get_operation_status",
}
WRITES = {
    "set_group_restrict_chat_setting",
    "group_kick",
    "set_group_member_blacklist",
    "approve_group_join_request",
}
ROOT = Path(__file__).parents[1]


class NativeError(Exception):
    def __init__(self, phase, code="remote", details=None, business_code=None):
        super().__init__(code)
        self.phase = phase
        self.code = code
        self.details = details or {}
        self.business_code = business_code


class MemoryStore:
    def __init__(self):
        self.data = None
        self.cleared = False

    async def load(self):
        if self.data is None:
            return {"operations": {}, "flags": {}, "known": {}}
        return json.loads(json.dumps(self.data))

    async def save(self, document):
        self.data = json.loads(json.dumps(document))

    async def clear(self):
        self.data = None
        self.cleared = True


class Native:
    def __init__(self):
        self.calls = []
        self.roles = {"actor-1": "admin", "actor-2": "owner"}
        self.role_error = None
        self.write_error = None
        self.read_error = None

    def _call(self, name, ref, args):
        self.calls.append((name, json.loads(json.dumps(ref)), args))
        if name == "group_member" and self.role_error is not None:
            raise self.role_error
        if name not in WRITES and name != "group_member" and self.read_error is not None:
            raise self.read_error
        if name in WRITES and self.write_error is not None:
            raise self.write_error

    async def group_info(self, ref, group):
        self._call("group_info", ref, (group,))
        return {
            "group_openid": group, "group_name": "群", "group_member_num": 3,
            "union_group_openid": "union-secret", "client": {"token": "secret"},
        }

    async def group_member(self, ref, group, user):
        self._call("group_member", ref, (group, user))
        return {
            "member_openid": user, "username": "Actor" if user.startswith("actor") else "One",
            "member_role": self.roles.get(user, "member"), "bot": False,
            "union_openid": "union-secret", "owner_token": "secret",
        }

    async def get_group_member_list(self, ref, group, cursor=""):
        self._call("get_group_member_list", ref, (group, cursor))
        return {"members": [{
            "member_openid": "member-1", "username": "One", "member_role": "member", "bot": False,
            "union_openid": "union-secret",
        }], "next_cursor": "", "client": "secret"}

    async def group_mutes(self, ref, group):
        self._call("group_mutes", ref, (group,))
        return {"members": [{"member_openid": "member-1", "username": "One", "mute_expire_at": "soon"}],
                "global_rule": {"mode": "none"}, "owner_token": "secret"}

    async def get_group_member_blacklist(self, ref, group, cursor=None, limit=None):
        self._call("get_group_member_blacklist", ref, (group, cursor, limit))
        return {"users": [{
            "member_openid": "member-1", "username": "One", "banned_at": "yesterday", "bot": False,
            "union_openid": "union-secret",
        }], "next_cursor": "next"}

    async def get_group_join_requests(self, ref, group, cursor=None, limit=None):
        self._call("get_group_join_requests", ref, (group, cursor, limit))
        return {"list": [
            {"member_openid": "applicant", "username": "Applicant", "apply_at": "2024-01-01T00:00:00+00:00",
             "apply_source": "self_apply", "join_request_id": "request-1", "auto_approved": None,
             "union_openid": "union-secret"},
            {"member_openid": "done", "join_request_id": "request-2", "auto_approved": True},
        ], "next_cursor": "next"}

    async def get_join_approval_strategies(self, ref, cursor=None, limit=None):
        self._call("get_join_approval_strategies", ref, (cursor, limit))
        return {"strategies": [{
            "strategy_id": "strategy-1", "remark": "备注", "is_enable": "on", "owner_token": "secret",
        }], "next_cursor": ""}

    async def set_group_restrict_chat_setting(self, ref, group, members, operation_id=None):
        self._call("set_group_restrict_chat_setting", ref, (group, members, operation_id))
        return {"state": "succeeded", "owner_token": "secret", "client": "secret"}

    async def group_kick(self, ref, group, users, *, blacklist=False, operation_id=None):
        self._call("group_kick", ref, (group, users, blacklist, operation_id))
        return {"state": "succeeded", "removed": list(users), "owner_token": "secret"}

    async def set_group_member_blacklist(self, ref, group, op, members, *, operation_id=None):
        self._call("set_group_member_blacklist", ref, (group, op, members, operation_id))
        return {"state": "succeeded", "client": {"secret": True}}

    async def approve_group_join_request(self, ref, group, member, op, request_id, reason, blacklist, *, operation_id=None):
        self._call("approve_group_join_request", ref, (group, member, op, request_id, reason, blacklist, operation_id))
        return None


class ToolEvent:
    def __init__(self, reply, platform="qq_official_v2", kind="GROUP_AT_MESSAGE_CREATE", admin=False):
        self.reply = reply
        self.platform = platform
        self.kind = kind
        self.admin = admin
        self.seen = []
        self.message_obj = SimpleNamespace(raw_message={"t": kind}, group_id="event-group-not-signed")
        self.raw_data = {"t": kind}

    def get_platform_name(self):
        return self.platform

    def get_extra(self, key):
        self.seen.append(key)
        if key == "qq_v2_ref":
            raise AssertionError("qq_v2_ref")
        if key == "qq_v2_reply_ref":
            return self.reply
        return None

    def is_admin(self):
        return self.admin

    def __getattr__(self, name):
        if name in {"unified_msg_origin", "get_sender_id"}:
            raise AssertionError(name)
        raise AttributeError(name)


def reply(now, group="g-1", actor="actor-1", generation="gen-1", platform="bot", message="msg-1",
          event_id="evt-1", scene="group", sent=None):
    moment = now if sent is None else sent
    payload = {
        "route": [scene, group, None], "actor": actor, "sent_at": moment, "received_at": moment,
        "event_id": event_id, "message_id": message, "ref_idx": "ref",
    }
    return {"platform_id": platform, "generation": generation,
            "source": "sig." + json.dumps(payload, separators=(",", ":"))}


def build(role="admin", *, writes=False, profiles="group_admin", cache_seconds=None,
          approval_ttl=None, config=None):
    now = [1_700_000_000]
    native = Native()
    native.roles["actor-1"] = role
    store = MemoryStore()
    if config is None:
        group_tools = {"member_profile_readers": profiles}
        if writes:
            group_tools["write_tools"] = [
                "mute_members", "kick_members", "change_blacklist", "approve_join_request",
            ]
        advanced = {}
        if cache_seconds is not None:
            advanced["cache_seconds"] = cache_seconds
        if approval_ttl is not None:
            advanced["approval_ttl_seconds"] = approval_ttl
        config = {"group_tools": group_tools, "advanced": advanced}
    star = SimpleNamespace(_token="token", native=native, config=config)
    tools = GroupTools(star, store=store, clock=lambda: now[0])
    return tools, native, store, now


def event(now, **kwargs):
    admin = kwargs.pop("admin", False)
    platform = kwargs.pop("platform", "qq_official_v2")
    kind = kwargs.pop("kind", "GROUP_AT_MESSAGE_CREATE")
    signed = kwargs.pop("signed", None)
    if signed is None:
        signed = reply(now[0], **kwargs)
    return ToolEvent(signed, platform=platform, kind=kind, admin=admin), signed


def writes(native):
    return [call for call in native.calls if call[0] in WRITES]


def dumped(value):
    return json.dumps(value, ensure_ascii=False)


def test_plugin_registers_native_and_thirteen_tools_without_provider_imports():
    requirements = {(item.field, item.service_id) for item in component_requirements(QQV2Extensions)}
    assert requirements == {
        ("extension", "qq-extension"),
        ("events", "qq-events"),
        ("native", "qq-native"),
    }
    assert "qq-group-tools" not in {item.service_id for item in component_requirements(QQV2Extensions)}
    assert {name.removeprefix("qq_v2_") for name in PUBLIC_NAMES} == TOOL_NAMES
    assert PUBLIC_NAMES <= {tool.name for tool in llm_tools.func_list}
    for path in (ROOT / "main.py", ROOT / "group_tools.py"):
        source = path.read_text()
        tree = ast.parse(source)
        imports = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.append(node.module)
        assert all(name != "v2" and not name.startswith("v2.") for name in imports)
        assert all("qq_official_v2adapter" not in name for name in imports)
        assert "V2Client" not in source and "owner.instances" not in source and "._state" not in source
        assert "join_flags" not in source and "extension_state" not in source and "qq-group-tools" not in source
    group_source = (ROOT / "group_tools.py").read_text()
    assert 'get_extra("qq_v2_ref")' not in group_source
    assert "qq_v2_reply_ref" in group_source
    assert "is_admin" not in (ROOT / "main.py").read_text()


async def test_signed_group_source_is_required_and_ref_is_not_read():
    tools, native, _store, now = build()
    missing, _reply = event(now, signed=None)
    missing.reply = None
    with pytest.raises(GroupToolError, match="reply source"):
        await tools.call(missing, "get_group")
    other, _reply = event(now, platform="aiocqhttp")
    with pytest.raises(GroupToolError, match="group chat"):
        await tools.call(other, "get_group")
    private, _reply = event(now, kind="C2C_MESSAGE_CREATE")
    with pytest.raises(GroupToolError, match="group chat"):
        await tools.call(private, "get_group")
    forged_scene, _reply = event(now, scene="c2c")
    with pytest.raises(GroupToolError, match="group chat"):
        await tools.call(forged_scene, "get_group")
    stale, _reply = event(now, sent=now[0] - SOURCE_WINDOW - 1)
    with pytest.raises(GroupToolError, match="historical"):
        await tools.call(stale, "get_group")
    tools._star._token = None
    unbound, _reply = event(now)
    with pytest.raises(GroupToolError, match="not bound"):
        await tools.call(unbound, "get_group")
    assert native.calls == []
    assert all(item.seen == ["qq_v2_reply_ref"] or item.seen == [] for item in (missing, other, private))


async def test_reads_use_signed_group_and_drop_private_fields():
    tools, native, store, now = build(role="member", profiles="everyone")
    item, signed = event(now, kind="GROUP_MESSAGE_CREATE", platform="qq_official_v2_webhook")
    group = await tools.call(item, "get_group")
    member = await tools.call(item, "get_member", member_openid="member-1", refresh=False)
    page = await tools.call(item, "list_members", cursor="")
    found = await tools.call(item, "find_known_members", query="One")
    assert group == {"group_openid": "g-1", "group_name": "群", "group_member_num": 3}
    assert member == {"member_openid": "member-1", "username": "One", "member_role": "member", "bot": False}
    assert page["members"] == [member] and page["next_cursor"] == "" and page["pagination_done"] is True
    assert found["candidates"][0]["member_openid"] == "member-1"
    assert native.calls[0][0] == "group_info" and native.calls[0][1]["owner_token"] == "token"
    assert native.calls[0][2] == ("g-1",)
    assert "owner_token" not in signed and signed is item.reply
    assert "qq_v2_ref" not in item.seen
    rendered = dumped({"group": group, "member": member, "page": page, "found": found, "store": store.data})
    assert "owner_token" not in rendered and "union_" not in rendered and "client" not in rendered
    with pytest.raises(NativeError):
        native.read_error = NativeError("rejected", code="upstream")
        await tools.call(item, "get_group")


async def test_group_management_refuses_without_a_verified_owner_or_admin():
    tools, native, _store, now = build(role="member", writes=True)
    item, signed = event(now)
    with pytest.raises(GroupToolError, match="administrator"):
        await tools.call(item, "mute_members", member_openids=["member-1"], duration_seconds=60)
    with pytest.raises(GroupToolError, match="administrator"):
        await tools.call(item, "list_mutes")
    native.role_error = NativeError("rejected", code="lookup_failed")
    with pytest.raises(GroupToolError, match="could not be verified"):
        await tools.call(item, "kick_members", member_openids=["member-1"])
    with pytest.raises(GroupToolError, match="not tool arguments"):
        await tools.call(item, "change_blacklist", op="add", member_openids=["member-1"], admin=True, plugin_id="x")
    assert writes(native) == []
    assert "owner_token" not in signed


@pytest.mark.parametrize("role", ["owner", "admin"])
async def test_writes_are_bound_to_operation_id_and_do_not_replay(role):
    tools, native, store, now = build(role=role, writes=True)
    item, signed = event(now)
    muted = await tools.call(item, "mute_members", member_openids=["member-2", "member-1"], duration_seconds=0)
    kicked = await tools.call(item, "kick_members", member_openids=["member-1"], blacklist=False)
    changed = await tools.call(item, "change_blacklist", op="add", member_openids=["member-1"])
    assert [call[0] for call in writes(native)] == [
        "set_group_restrict_chat_setting", "group_kick", "set_group_member_blacklist",
    ]
    mute_call, kick_call, black_call = writes(native)
    assert mute_call[2][1] == [
        {"member_openid": "member-1", "mute_expire_at": "", "op": "del"},
        {"member_openid": "member-2", "mute_expire_at": "", "op": "del"},
    ]
    assert mute_call[2][2] == muted["operation_id"] and mute_call[2][2].startswith("ext-")
    assert kick_call[2][3] == kicked["operation_id"] and black_call[2][3] == changed["operation_id"]
    assert all(call[1]["owner_token"] == "token" and "owner_token" not in signed for call in writes(native))
    before = len(writes(native))
    assert await tools.call(item, "mute_members", member_openids=["member-1", "member-2"], duration_seconds=0) == muted
    assert await tools.call(item, "get_operation_status", operation_id=kicked["operation_id"]) == kicked
    assert len(writes(native)) == before
    other, _reply = event(now, actor="actor-2", message="msg-2")
    assert (await tools.call(other, "get_operation_status", operation_id=kicked["operation_id"]))["state"] == "not_found"
    await tools.call(other, "kick_members", member_openids=["member-1"])
    other_group, _reply = event(now, group="g-2", message="msg-3")
    await tools.call(other_group, "kick_members", member_openids=["member-1"])
    assert len(writes(native)) == before + 2
    assert "owner_token" not in dumped(store.data) and "client" not in dumped(store.data)


@pytest.mark.parametrize("phase", ["rejected", "partial", "unknown"])
async def test_terminal_write_results_are_not_sent_again(phase):
    tools, native, _store, now = build(writes=True)
    item, _reply = event(now)
    native.write_error = NativeError(
        "result_unknown" if phase == "unknown" else phase,
        code="upstream",
        business_code=11253,
        details={"removed": ["member-1"], "owner_token": "secret", "client": ["secret"]},
    )
    result = await tools.call(item, "kick_members", member_openids=["member-1"])
    assert result["state"] == phase
    assert result["error"]["code"] == "upstream" and result["error"]["business_code"] == 11253
    assert result["details"] == {"removed": ["member-1"]}
    assert "owner_token" not in dumped(result) and "client" not in dumped(result)
    native.write_error = NativeError("rejected", code="should-not-run")
    assert await tools.call(item, "kick_members", member_openids=["member-1"]) == result
    assert len(writes(native)) == 1


async def test_not_sent_write_can_be_attempted_again():
    tools, native, _store, now = build(writes=True)
    item, _reply = event(now)
    native.write_error = NativeError("not_sent", code="not_ready")
    with pytest.raises(NativeError, match="not_ready"):
        await tools.call(item, "change_blacklist", op="del", member_openids=["member-1"])
    native.write_error = None
    result = await tools.call(item, "change_blacklist", op="del", member_openids=["member-1"])
    assert result["state"] == "succeeded" and len(writes(native)) == 2


async def test_concurrent_same_operation_sends_one_write():
    tools, native, _store, now = build(writes=True)
    item, _reply = event(now)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(ref, group, members, operation_id=None):
        native._call("set_group_restrict_chat_setting", ref, (group, members, operation_id))
        started.set()
        await release.wait()
        return {"state": "succeeded"}

    native.set_group_restrict_chat_setting = slow
    first = asyncio.create_task(tools.call(
        item, "mute_members", member_openids=["member-1"], duration_seconds=30 * 86400))
    await started.wait()
    second = asyncio.create_task(tools.call(
        item, "mute_members", member_openids=["member-1"], duration_seconds=30 * 86400))
    await asyncio.sleep(0.05)
    release.set()
    done = await asyncio.gather(first, second)
    assert done[0] == done[1] and done[0]["state"] == "succeeded"
    assert len(writes(native)) == 1


async def test_join_flags_are_one_time_and_isolated():
    tools, native, store, now = build(writes=True)
    item, _reply = event(now)
    listed = await tools.call(item, "list_join_requests", cursor="", limit=20)
    again = await tools.call(item, "list_join_requests")
    assert [row["member_openid"] for row in listed["list"]] == ["applicant"]
    assert "join_request_id" not in dumped(listed) and "union_" not in dumped(listed)
    flag = listed["list"][0]["flag"]
    assert flag == again["list"][0]["flag"] and flag != "request-1"
    approved = await tools.call(item, "approve_join_request", flag=flag, approve=True)
    assert approved["state"] == "succeeded"
    approve_calls = [call for call in native.calls if call[0] == "approve_group_join_request"]
    assert approve_calls[0][2][:6] == ("g-1", "applicant", "approve", "request-1", None, None)
    assert approve_calls[0][2][6] == approved["operation_id"]
    with pytest.raises(GroupToolError, match="unused flag"):
        await tools.call(item, "approve_join_request", flag=flag, approve=False, reason="no")
    assert len([call for call in native.calls if call[0] == "approve_group_join_request"]) == 1
    other_actor, _reply = event(now, actor="actor-2", message="msg-2")
    other_listed = await tools.call(other_actor, "list_join_requests")
    other_flag = other_listed["list"][0]["flag"]
    assert other_flag != flag
    with pytest.raises(GroupToolError, match="unused flag"):
        await tools.call(item, "approve_join_request", flag=other_flag, approve=True)
    other_group, _reply = event(now, group="g-2", message="msg-3")
    with pytest.raises(GroupToolError, match="unused flag"):
        await tools.call(other_group, "approve_join_request", flag=other_flag, approve=True)
    now[0] += FLAG_TTL
    with pytest.raises(GroupToolError, match="unused flag"):
        await tools.call(other_actor, "approve_join_request", flag=other_flag, approve=True)
    assert len([call for call in native.calls if call[0] == "approve_group_join_request"]) == 1
    assert "owner_token" not in dumped(store.data)


async def test_join_strategies_require_host_admin_and_bounds_reject_writes():
    tools, native, _store, now = build(writes=True)
    item, _reply = event(now, admin=False)
    with pytest.raises(GroupToolError, match="AstrBot administrator"):
        await tools.call(item, "list_join_strategies")
    assert native.calls == []
    item.admin = True
    page = await tools.call(item, "list_join_strategies", cursor="", limit=20)
    assert page == {"strategies": [{"strategy_id": "strategy-1", "remark": "备注", "is_enable": "on"}], "next_cursor": ""}
    assert [call[0] for call in native.calls] == ["get_join_approval_strategies"]
    item.admin = False
    for args in (
        {"member_openids": [], "duration_seconds": 1},
        {"member_openids": [f"m{i}" for i in range(21)], "duration_seconds": 1},
        {"member_openids": ["member-1", "member-1"], "duration_seconds": 1},
        {"member_openids": ["member-1"], "duration_seconds": -1},
        {"member_openids": ["member-1"], "duration_seconds": 30 * 86400 + 1},
    ):
        with pytest.raises(GroupToolError):
            await tools.call(item, "mute_members", **args)
    with pytest.raises(GroupToolError):
        await tools.call(item, "kick_members", member_openids=["member-1"], blacklist=True)
    with pytest.raises(GroupToolError):
        await tools.call(item, "list_blacklist", cursor="x" * 4097)
    with pytest.raises(GroupToolError):
        await tools.call(item, "approve_join_request", flag="flag", approve=False, reason="x" * 201)
    assert writes(native) == []


async def test_wrapper_json_hides_the_token_and_uses_only_the_reply_copy():
    tools, native, _store, now = build()
    owner = object.__new__(QQV2Extensions)
    owner._token = "token"
    owner.native = native
    owner.group_tools = tools
    item, signed = event(now)
    text = await owner.tool_get_group(item)
    assert json.loads(text)["group_openid"] == "g-1"
    assert "owner_token" not in text and "union_" not in text and "client" not in text
    assert "owner_token" not in signed
    native.roles["actor-1"] = "member"
    refused = await owner.tool_list_mutes(ToolEvent(reply(now[0]), admin=False))
    assert json.loads(refused)["error"]["code"] == "group_admin_required"


async def test_real_star_lifecycle_keeps_the_menu_path():
    provided = []
    attached = []
    context = SimpleNamespace(
        get_registered_star=lambda name: None,
        service=SimpleNamespace(
            provide=lambda item: provided.append(item),
            attach=lambda component: attached.append(component),
        ),
    )
    owner = QQV2Extensions(context)
    await owner.initialize()
    assert attached == [owner] and provided

    class Events:
        async def bind(self, plugin_id, service, challenge):
            assert plugin_id and service == "extension-owner" and challenge
            return await owner.accept_binding(challenge, "owner-token")

    owner.events = Events()
    owner.context.get_registered_star = lambda name: SimpleNamespace(star_cls=owner, plugin_id="astrhub/astrbot_plugin_qq_official_v2extensions") if name == NAME else None
    await owner.on_services_ready()
    assert owner._token == "owner-token" and owner._challenge is None
    service = Service()
    owner.extension = service
    await owner.text_menu(menu_event(ref={"platform_id": "p", "generation": "current"}))
    assert len(service.calls) == 1 and service.calls[0][0]["owner_token"] == "owner-token"
    await owner.on_services_lost()
    assert owner._token is None
    memory = {"qq_group_tools": {"operations": {"old": 1}}, "other-plugin": {"kept": True}}

    async def get_kv_data(key, default):
        return memory.get(key, default)

    async def put_kv_data(key, value):
        memory[key] = value

    async def delete_kv_data(key):
        memory.pop(key, None)

    owner.get_kv_data = get_kv_data
    owner.put_kv_data = put_kv_data
    owner.delete_kv_data = delete_kv_data
    await owner.terminate()
    assert owner.group_tools._closed is True
    assert memory["qq_group_tools"] == {"operations": {"old": 1}} and memory["other-plugin"] == {"kept": True}
    silent = menu_event(ref={"platform_id": "p"})
    assert await owner.text_menu(silent) is None
    assert silent.stopped is False and silent.call_llm is True
    assert len(service.calls) == 1
