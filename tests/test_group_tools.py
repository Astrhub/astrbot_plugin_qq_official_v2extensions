"""Group tools keep their own authority, flags and operation ledger."""

import ast
import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import contextvars
import pytest
from astrbot.core.provider.register import llm_tools
from astrbot.core.star.service_contract import component_requirements

from astrbot_plugin_qq_official_v2extensions.group_tools import (
    FLAG_TTL, MAX_FLAGS, MAX_OPERATIONS, MAX_TEXT_FIELD, SOURCE_WINDOW, TOOL_NAMES, GroupToolError, GroupTools,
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
    "qq_v2_search_messages",
    "qq_v2_delete_message",
}
WRITES = {
    "set_group_restrict_chat_setting",
    "group_kick",
    "set_group_member_blacklist",
    "approve_group_join_request",
    "recall_group_message",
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

    async def load(self):
        if self.data is None:
            return {"operations": {}, "flags": {}, "known": {}}
        return json.loads(json.dumps(self.data))

    async def save(self, document):
        self.data = json.loads(json.dumps(document))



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
            {"member_openid": "applicant", "username": "Applicant", "apply_at": "2020-01-01T00:00:00+00:00",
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

    async def recall_group_message(self, ref, group, message_id, operation_id=None):
        self._call("recall_group_message", ref, (group, message_id, operation_id))
        return {"state": "succeeded", "owner_token": "secret"}

    async def search_message_history(self, ref, group, query="", limit=20):
        self._call("search_message_history", ref, (group, query, limit))
        return getattr(self, "history_result", {"messages": [], "search_mode": "like", "search_pending": 0})

    async def set_group_member_blacklist(self, ref, group, op, members, *, operation_id=None):
        self._call("set_group_member_blacklist", ref, (group, op, members, operation_id))
        return {"state": "succeeded", "client": {"secret": True}}

    async def approve_group_join_request(self, ref, group, member, op, request_id, reason, blacklist, *, operation_id=None):
        self._call("approve_group_join_request", ref, (group, member, op, request_id, reason, blacklist, operation_id))
        return None

    async def capabilities(self, ref):
        self._call("capabilities", ref, ())
        return {"compatibility": "test"}


class ToolEvent:
    def __init__(self, reply, platform="qq_official_v2", kind="GROUP_AT_MESSAGE_CREATE", admin=False):
        self.reply = reply
        self.platform = platform
        self.kind = kind
        self.admin = admin
        self.seen = []
        claims = json.loads(reply["source"].split(".", 1)[1])
        self.platform_id = reply["platform_id"]
        self.actor = claims["actor"]
        self.raw_data = {"t": kind, "id": claims["event_id"]}
        self.message_obj = SimpleNamespace(
            raw_message=self.raw_data, group_id=claims["route"][1], message_id=claims["message_id"],
        )
        self.unified_msg_origin = f"{self.platform_id}:GroupMessage:{self.message_obj.group_id}"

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

    def get_sender_id(self):
        return self.actor

    def get_group_id(self):
        return self.message_obj.group_id

    def get_platform_id(self):
        return self.platform_id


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
          approval_ttl=None, config=None, session_config=None):
    now = [1_700_000_000]
    native = Native()
    native.roles["actor-1"] = role
    store = MemoryStore()
    if config is None:
        group_tools = {"member_profile_readers": profiles}
        if writes:
            group_tools["write_tools"] = [
                "mute_members", "kick_members", "change_blacklist", "approve_join_request", "delete_message",
            ]
        advanced = {}
        if cache_seconds is not None:
            advanced["cache_seconds"] = cache_seconds
        if approval_ttl is not None:
            advanced["approval_ttl_seconds"] = approval_ttl
        config = {"group_tools": group_tools, "advanced": advanced}
    if session_config is None:
        session_config = {"admins_id": []}
    star = SimpleNamespace(
        _token="token", native=native, config=config,
        context=SimpleNamespace(get_config=lambda umo=None: session_config),
    )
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


def test_plugin_registers_native_and_fifteen_tools_without_provider_imports():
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


@pytest.mark.parametrize("change", [
    {"actor": "actor-2"}, {"group": "g-2"}, {"platform": "bot-2"},
    {"message": "msg-2"}, {"event_id": "evt-2"},
])
async def test_valid_reference_from_a_different_event_is_refused_before_lookup(change):
    tools, native, _, now = build(writes=True)
    item, _ = event(now)
    item.reply = reply(now[0], **change)
    with pytest.raises(GroupToolError) as refused:
        await tools.call(item, "kick_members", member_openids=["member-1"])
    assert refused.value.code == "stale_source"
    assert native.calls == []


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

async def test_search_messages_returns_real_message_ids():
    tools, native, _store, now = build(role="admin")
    item, _reply = event(now)
    native.history_result = {
        "messages": [{
            "message_id": "message-old", "sender_openid": "actor-2", "sent_at": 1,
            "text": "hi\n\x00ignored", "secret": "must-not-reach-model",
        }],
        "search_mode": "fts5",
        "search_pending": 0,
    }

    result = await tools.call(item, "search_messages", query="hi", limit=10)

    assert result["messages"][0]["message_id"] == "message-old"
    assert result["messages"][0]["text"] == "hi ignored"
    assert "secret" not in dumped(result)
    assert [call[0] for call in native.calls] == ["group_member", "search_message_history"]


async def test_delete_message_uses_group_admin_actor_gate_and_native_result():
    tools, native, store, now = build(role="admin", writes=True)
    item, signed = event(now)

    result = await tools.call(item, "delete_message", message_id="message-old")

    assert result["state"] == "succeeded"
    delete_calls = [call for call in native.calls if call[0] == "recall_group_message"]
    assert len(delete_calls) == 1
    assert delete_calls[0][2][0:2] == ("g-1", "message-old")
    assert delete_calls[0][2][2] == result["operation_id"]
    assert not any(call[0] == "bot_state" for call in native.calls)
    assert "owner_token" not in dumped(store.data) and "owner_token" not in signed


async def test_delete_message_rechecks_group_admin_before_send():
    tools, native, _store, now = build(role="admin", writes=True)
    item, _reply = event(now)
    original_require = tools._require_group_admin
    checks = 0

    async def revoke_on_final_check(native_, ref, scope, event_):
        nonlocal checks
        checks += 1
        if checks == 2:
            native.roles["actor-1"] = "member"
        return await original_require(native_, ref, scope, event_)

    tools._require_group_admin = revoke_on_final_check
    with pytest.raises(GroupToolError, match="administrator"):
        await tools.call(item, "delete_message", message_id="message-old")
    assert checks == 2
    assert not any(call[0] == "recall_group_message" for call in native.calls)

async def test_delete_message_keeps_qq_permission_and_age_errors_without_precheck():
    tools, native, _store, now = build(role="admin", writes=True)
    item, _reply = event(now)
    native.write_error = NativeError("rejected", code="no_permission", business_code=40064004)

    result = await tools.call(item, "delete_message", message_id="message-old")

    assert result["state"] == "rejected"
    assert result["error"]["business_code"] == 40064004
    native.write_error = NativeError("rejected", code="should-not-run")
    assert await tools.call(item, "delete_message", message_id="message-old") == result
    assert len([call for call in native.calls if call[0] == "recall_group_message"]) == 1


async def test_group_management_refuses_without_a_verified_owner_or_admin():
    tools, native, _store, now = build(role="member", writes=True)
    item, signed = event(now)
    with pytest.raises(GroupToolError, match="administrator"):
        await tools.call(item, "mute_members", member_openids=["member-1"], duration_seconds=60)
    with pytest.raises(GroupToolError, match="administrator"):
        await tools.call(item, "list_mutes")
    with pytest.raises(GroupToolError, match="administrator"):
        await tools.call(item, "delete_message", message_id="message-old")
    native.role_error = NativeError("rejected", code="lookup_failed")
    with pytest.raises(GroupToolError, match="could not be verified"):
        await tools.call(item, "kick_members", member_openids=["member-1"])
    with pytest.raises(GroupToolError, match="not tool arguments"):
        await tools.call(item, "change_blacklist", op="add", member_openids=["member-1"], admin=True, plugin_id="x")
    assert writes(native) == []
    assert "owner_token" not in signed


async def test_current_session_host_admin_can_manage_as_ordinary_group_member():
    tools, native, _store, now = build(role="member", writes=True)
    item, _reply = event(now, admin=True)
    config_calls = []
    tools._star.context = SimpleNamespace(
        get_config=lambda umo: config_calls.append({"umo": umo}) or {"admins_id": ["actor-1"]})

    member = await tools.call(item, "get_member", member_openid="member-1")
    result = await tools.call(item, "kick_members", member_openids=["member-1"])

    assert member["member_openid"] == "member-1"
    assert result["state"] == "succeeded"
    assert not any(call[0] == "group_member" and call[2][1] == "actor-1" for call in native.calls)
    assert config_calls and all(call == {"umo": item.unified_msg_origin} for call in config_calls)


async def test_confirmation_rechecks_live_session_admin_after_revocation():
    tools, native, _store, now = build(role="member", writes=True)
    live_config = {"admins_id": ["actor-1"]}
    snapshot = contextvars.ContextVar("message_config", default=None)
    snapshot.set({"admins_id": ["actor-1"]})
    tools._star.context = SimpleNamespace(
        get_config=lambda umo: snapshot.get() or live_config)
    item, _reply = event(now, admin=True)

    async def revoke_during_prepare(ref, group):
        live_config["admins_id"] = []
        return {"members": [], "global_rule": {"mode": "none"}}

    native.group_mutes = revoke_during_prepare
    with pytest.raises(GroupToolError, match="administrator"):
        await tools.call(item, "mute_members", member_openids=["member-1"], duration_seconds=60)

    assert writes(native) == []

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
    other_actor, _reply = event(now, actor="actor-2", message="msg-2")
    assert (await tools.call(other_actor, "list_join_requests"))["list"] == []
    assert list(store.data["flags"]) == [flag]
    other_group, _reply = event(now, group="g-2", message="msg-3")
    with pytest.raises(GroupToolError, match="unused flag"):
        await tools.call(other_actor, "approve_join_request", flag=flag, approve=True)
    with pytest.raises(GroupToolError, match="unused flag"):
        await tools.call(other_group, "approve_join_request", flag=flag, approve=True)
    approved = await tools.call(item, "approve_join_request", flag=flag, approve=True)
    assert approved["state"] == "succeeded"
    approve_calls = [call for call in native.calls if call[0] == "approve_group_join_request"]
    assert approve_calls[0][2][:6] == ("g-1", "applicant", "approve", "request-1", None, None)
    assert approve_calls[0][2][6] == approved["operation_id"]
    with pytest.raises(GroupToolError, match="unused flag"):
        await tools.call(item, "approve_join_request", flag=flag, approve=False, reason="no")
    now[0] += FLAG_TTL
    assert (await tools.call(item, "list_join_requests"))["list"] == []
    assert (await tools.call(other_actor, "list_join_requests"))["list"] == []
    assert len([call for call in native.calls if call[0] == "approve_group_join_request"]) == 1
    assert "owner_token" not in dumped(store.data)


async def test_generic_exception_after_native_write_retains_unknown():
    tools, native, store, now = build(writes=True)
    item, _reply = event(now)
    native.write_error = RuntimeError("socket reset")
    result = await tools.call(item, "kick_members", member_openids=["member-1"])
    assert result["state"] == "unknown" and len(writes(native)) == 1
    native.write_error = RuntimeError("should-not-run")
    assert await tools.call(item, "kick_members", member_openids=["member-1"]) == result
    reloaded = GroupTools(tools._star, store=store, clock=lambda: now[0])
    assert await reloaded.call(item, "kick_members", member_openids=["member-1"]) == result
    assert len(writes(native)) == 1
    stored = list(store.data["operations"].values())
    assert len(stored) == 1 and stored[0]["state"] == "unknown" and stored[0].get("reserved") is not True

    other, _reply = event(now, message="msg-unknown-phase")
    native.write_error = NativeError("sent", code="ambiguous")
    ambiguous = await tools.call(other, "kick_members", member_openids=["member-1"])
    assert ambiguous["state"] == "unknown" and len(writes(native)) == 2
    native.write_error = RuntimeError("should-not-run")
    assert (await tools.call(other, "kick_members", member_openids=["member-1"]))["state"] == "unknown"
    assert (await reloaded.call(other, "kick_members", member_openids=["member-1"]))["state"] == "unknown"
    assert len(writes(native)) == 2


async def test_one_join_flag_blocks_other_actors_and_duplicate_decisions():
    tools, native, store, now = build(writes=True)
    actor, _reply = event(now)
    other, _reply = event(now, actor="actor-2", message="msg-2")
    listed = await tools.call(actor, "list_join_requests")
    flag = listed["list"][0]["flag"]
    assert (await tools.call(actor, "list_join_requests"))["list"][0]["flag"] == flag
    assert (await tools.call(other, "list_join_requests"))["list"] == []
    assert list(store.data["flags"]) == [flag]
    stored = store.data["flags"][flag]
    cloned = json.loads(json.dumps(stored))
    cloned["actor"] = "actor-2"
    store.data["flags"] = {"historical-flag": cloned, flag: stored}
    assert [row["flag"] for row in (await tools.call(actor, "list_join_requests"))["list"]] == [flag]
    assert [row["flag"] for row in (await tools.call(other, "list_join_requests"))["list"]] == ["historical-flag"]
    assert set(store.data["flags"]) == {flag, "historical-flag"}
    peer = GroupTools(tools._star, store=store, clock=lambda: now[0])

    async def decide(approve):
        release = asyncio.Event()
        seen = {"n": 0}
        original = store.load

        async def load():
            data = await original()
            flags = data.get("flags", {}) if type(data) is dict else {}
            pending = any(type(row) is dict and row.get("state") == "pending" for row in flags.values())
            if pending and seen["n"] < 2:
                seen["n"] += 1
                if seen["n"] == 2:
                    release.set()
                else:
                    await release.wait()
            return data

        store.load = load
        kwargs = {"flag": "historical-flag", "approve": approve}
        if not approve:
            kwargs["reason"] = "no"
        try:
            results = await asyncio.wait_for(asyncio.gather(
                tools.call(actor, "approve_join_request", flag=flag, approve=True),
                peer.call(other, "approve_join_request", **kwargs),
                return_exceptions=True,
            ), timeout=2)
        finally:
            store.load = original
        approvals = [call for call in native.calls if call[0] == "approve_group_join_request"]
        assert len(approvals) <= 1 and seen["n"] == 2 and writes(native) == []
        assert [type(item) for item in results] == [GroupToolError, GroupToolError]
        assert all("already has a decision" in str(item) for item in results)
        assert store.data["flags"][flag]["state"] == "pending"
        assert store.data["flags"]["historical-flag"]["state"] == "pending"

    await decide(False)
    await decide(True)


async def test_join_unknown_is_not_replayed_after_reload():
    tools, native, store, now = build(writes=True)
    item, _reply = event(now)
    other, _reply = event(now, actor="actor-2", message="msg-2")
    listed = await tools.call(item, "list_join_requests")
    flag = listed["list"][0]["flag"]
    native.write_error = RuntimeError("lost response")
    result = await tools.call(item, "approve_join_request", flag=flag, approve=True)
    assert result["state"] == "unknown"
    approvals = [call for call in native.calls if call[0] == "approve_group_join_request"]
    assert len(approvals) == 1
    native.write_error = None
    with pytest.raises(GroupToolError, match="unused flag"):
        await tools.call(item, "approve_join_request", flag=flag, approve=False, reason="no")
    assert (await tools.call(item, "list_join_requests"))["list"] == []
    assert (await tools.call(other, "list_join_requests"))["list"] == []
    reloaded = GroupTools(tools._star, store=store, clock=lambda: now[0])
    assert (await reloaded.call(item, "list_join_requests"))["list"] == []
    with pytest.raises(GroupToolError, match="unused flag"):
        await reloaded.call(item, "approve_join_request", flag=flag, approve=True)
    assert len([call for call in native.calls if call[0] == "approve_group_join_request"]) == 1
    assert store.data["flags"][flag]["state"] == "unknown"
    assert (await reloaded.call(item, "get_operation_status", operation_id=result["operation_id"]))["state"] == "unknown"

async def test_join_strategies_require_host_admin_and_bounds_reject_writes():
    tools, native, _store, now = build(writes=True)
    item, _reply = event(now, admin=False)
    with pytest.raises(GroupToolError, match="AstrBot administrator"):
        await tools.call(item, "list_join_strategies")
    assert native.calls == []
    tools._star.context = SimpleNamespace(get_config=lambda umo=None: {"admins_id": ["actor-1"]})
    page = await tools.call(item, "list_join_strategies", cursor="", limit=20)
    assert page == {"strategies": [{"strategy_id": "strategy-1", "remark": "备注", "is_enable": "on"}], "next_cursor": ""}
    assert [call[0] for call in native.calls] == ["get_join_approval_strategies"]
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


async def test_member_identity_cache_and_known_bounds(caplog):
    tools, native, _store, now = build()
    item, _reply = event(now)

    async def wrong_member(ref, group, user):
        native._call("group_member", ref, (group, user))
        return {"member_openid": "other", "username": "Actor", "member_role": "owner", "bot": False}

    native.group_member = wrong_member
    with pytest.raises(GroupToolError, match="another identity"):
        await tools.call(item, "list_mutes")
    assert writes(native) == []

    tools, native, store, now = build(cache_seconds=30, profiles="everyone")
    item, _reply = event(now)
    await tools.call(item, "get_member", member_openid="member-1", refresh=False)
    await tools.call(item, "get_member", member_openid="member-1", refresh=False)
    member_reads = [call for call in native.calls if call[0] == "group_member" and call[2][1] == "member-1"]
    assert len(member_reads) == 1
    assert [call[0] for call in native.calls].count("capabilities") == 1
    await tools.call(item, "find_known_members", query="One")
    assert [call[0] for call in native.calls].count("capabilities") == 2

    async def fail_save(document):
        raise RuntimeError("disk token member-1")

    store.save = fail_save
    with caplog.at_level(logging.WARNING, logger="astrbot"):
        again = await tools.call(item, "get_member", member_openid="member-2", refresh=True)
    assert again["member_openid"] == "member-2"
    assert any(
        "could not be saved" in record.message and "member-1" not in record.message and "token" not in record.message
        for record in caplog.records
    )

    tools, native, store, now = build(profiles="everyone")
    item, _reply = event(now)
    key = "bot\0gen-1\0g-1\0actor-1"
    rows = [{"member_openid": f"m-{index:02d}", "username": "kept", "member_role": "member"} for index in range(20)]
    rows.extend({"member_openid": f"x-{index}", "username": "skip", "member_role": "member"} for index in range(5))
    store.data = {"operations": {}, "flags": {}, "known": {key: list(rows)}}
    exact = await tools.call(item, "find_known_members", query="m-")
    assert len(exact["candidates"]) == 20 and exact["truncated"] is False
    rows.append({"member_openid": "m-20", "username": "kept", "member_role": "member"})
    store.data["known"][key] = rows
    assert (await tools.call(item, "find_known_members", query="m-"))["truncated"] is True

    for index in range(41):
        await tools.call(item, "get_member", member_openid=f"u{index:02d}", refresh=True)
    stored = [row["member_openid"] for row in store.data["known"][key]]
    assert stored[0] == "u01" and stored[-1] == "u40" and len(stored) == 40


async def test_prepare_failure_and_downgrade_are_not_marked_sent():
    tools, native, _store, now = build(writes=True)
    item, _reply = event(now)
    original_mutes = native.group_mutes

    async def bad_mutes(ref, group):
        native._call("group_mutes", ref, (group,))
        raise NativeError("result_unknown", code="read")

    native.group_mutes = bad_mutes
    with pytest.raises(GroupToolError) as unavailable:
        await tools.call(item, "mute_members", member_openids=["member-1"], duration_seconds=60)
    assert unavailable.value.code == "invalid_management_response"
    assert writes(native) == []
    native.group_mutes = original_mutes
    assert (await tools.call(item, "mute_members", member_openids=["member-1"], duration_seconds=60))["state"] == "succeeded"
    assert len(writes(native)) == 1

    seen = {"n": 0}
    original_member = native.group_member

    async def demote(ref, group, user):
        seen["n"] += 1
        data = await original_member(ref, group, user)
        if seen["n"] >= 2:
            data = dict(data)
            data["member_role"] = "member"
        return data

    native.group_member = demote
    with pytest.raises(GroupToolError, match="administrator"):
        await tools.call(item, "kick_members", member_openids=["member-1"])
    assert len(writes(native)) == 1
    native.group_member = original_member
    await tools.call(item, "kick_members", member_openids=["member-1"])
    assert len(writes(native)) == 2


async def test_cancel_save_failure_reload_and_close_do_not_replay():
    tools, native, _store, now = build(writes=True)
    item, _reply = event(now)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(ref, group, users, *, blacklist=False, operation_id=None):
        native._call("group_kick", ref, (group, users, blacklist, operation_id))
        started.set()
        await release.wait()
        return {"state": "succeeded", "removed": list(users)}

    native.group_kick = slow
    task = asyncio.create_task(tools.call(item, "kick_members", member_openids=["member-1"]))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)
    assert (await tools.call(item, "kick_members", member_openids=["member-1"]))["state"] == "unknown"
    assert len(writes(native)) == 1

    tools, native, store, now = build(writes=True)
    item, _reply = event(now)
    original = store.save

    async def reserve_fails(document):
        raise RuntimeError("reserve")

    store.save = reserve_fails
    with pytest.raises(RuntimeError, match="reserve"):
        await tools.call(item, "kick_members", member_openids=["member-1"])
    assert writes(native) == []
    store.save = original
    assert (await tools.call(item, "kick_members", member_openids=["member-1"]))["state"] == "succeeded"
    assert len(writes(native)) == 1

    tools, native, store, now = build(writes=True)
    item, _reply = event(now, message="msg-seal")
    original = store.save
    seen = {"n": 0}

    async def seal_fails(document):
        seen["n"] += 1
        if seen["n"] >= 2:
            raise RuntimeError("seal")
        await original(document)

    store.save = seal_fails
    assert (await tools.call(item, "kick_members", member_openids=["member-1"]))["state"] == "succeeded"
    assert (await tools.call(item, "kick_members", member_openids=["member-1"]))["state"] == "unknown"
    assert len(writes(native)) == 1

    tools, native, store, now = build(writes=True)
    item, _reply = event(now, message="msg-reload")
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_reload(ref, group, users, *, blacklist=False, operation_id=None):
        native._call("group_kick", ref, (group, users, blacklist, operation_id))
        started.set()
        await release.wait()
        return {"state": "partial", "removed": list(users)}

    native.group_kick = slow_reload
    task = asyncio.create_task(tools.call(item, "kick_members", member_openids=["member-1"]))
    await asyncio.wait_for(started.wait(), timeout=2)
    reloaded = GroupTools(tools._star, store=store, clock=lambda: now[0])
    replayed = await asyncio.gather(
        reloaded.call(item, "kick_members", member_openids=["member-1"]),
        reloaded.call(item, "kick_members", member_openids=["member-1"]),
    )
    assert [row["state"] for row in replayed] == ["unknown", "unknown"]
    assert len(writes(native)) == 1
    release.set()
    finished = await asyncio.wait_for(task, timeout=2)
    assert finished["state"] == "partial" and len(writes(native)) == 1
    await reloaded.close()

    tools, native, _store, now = build(writes=True)
    item, _reply = event(now, message="msg-close")
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_close(ref, group, users, *, blacklist=False, operation_id=None):
        native._call("group_kick", ref, (group, users, blacklist, operation_id))
        started.set()
        await release.wait()
        return {"state": "succeeded", "removed": list(users)}

    native.group_kick = slow_close
    first = asyncio.create_task(tools.call(item, "kick_members", member_openids=["member-1"]))
    await asyncio.wait_for(started.wait(), timeout=2)
    second = asyncio.create_task(tools.call(item, "kick_members", member_openids=["member-1"]))
    await asyncio.sleep(0.05)
    closer = asyncio.create_task(tools.close())
    await asyncio.sleep(0.05)
    release.set()
    done = await asyncio.wait_for(asyncio.gather(first, second), timeout=2)
    await asyncio.wait_for(closer, timeout=2)
    assert done[0] == done[1] and done[0]["state"] == "succeeded"
    assert len(writes(native)) == 1


async def test_operation_retention_and_join_decision_races():
    def filled(state, expires):
        return {
            f"old-{index}": {
                "state": state, "tool": "kick_members", "platform_id": "bot", "generation": "gen-1",
                "actor": "actor-1", "group": "g-1", "expires": expires, "details": {},
            }
            for index in range(MAX_OPERATIONS)
        }

    tools, native, store, now = build(writes=True)
    item, _reply = event(now, message="msg-cap")
    store.data = {"operations": filled("unknown", now[0] - 10), "flags": {}, "known": {}}
    with pytest.raises(GroupToolError, match="capacity"):
        await tools.call(item, "kick_members", member_openids=["member-1"])
    store.data = {"operations": filled("succeeded", now[0] + SOURCE_WINDOW), "flags": {}, "known": {}}
    with pytest.raises(GroupToolError, match="capacity"):
        await tools.call(item, "kick_members", member_openids=["member-1"])
    assert writes(native) == []
    store.data = {"operations": filled("succeeded", now[0] - 10), "flags": {}, "known": {}}
    assert (await tools.call(item, "kick_members", member_openids=["member-1"]))["state"] == "succeeded"
    assert len(writes(native)) == 1

    tools, native, _store, now = build(writes=True)
    item, _reply = event(now)
    listed = await tools.call(item, "list_join_requests")
    flag = listed["list"][0]["flag"]
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(ref, group, member, op, request_id, reason, blacklist, *, operation_id=None):
        native._call("approve_group_join_request", ref, (group, member, op, request_id, reason, blacklist, operation_id))
        started.set()
        await release.wait()
        return None

    native.approve_group_join_request = slow
    first = asyncio.create_task(tools.call(item, "approve_join_request", flag=flag, approve=True))
    await asyncio.wait_for(started.wait(), timeout=2)
    with pytest.raises(GroupToolError, match="opposite"):
        await asyncio.wait_for(
            tools.call(item, "approve_join_request", flag=flag, approve=False, reason="no"), timeout=1)
    release.set()
    assert (await asyncio.wait_for(first, timeout=2))["state"] == "succeeded"
    assert len([call for call in native.calls if call[0] == "approve_group_join_request"]) == 1

    async def future_page(ref, group, cursor=None, limit=None):
        native._call("get_group_join_requests", ref, (group, cursor, limit))
        return {"list": [{
            "member_openid": "applicant", "join_request_id": "request-9",
            "apply_at": "2999-01-01T00:00:00+00:00", "apply_source": "nope",
        }], "next_cursor": ""}

    native.get_group_join_requests = future_page
    with pytest.raises(GroupToolError, match="application source"):
        await tools.call(item, "list_join_requests")

    async def future_time(ref, group, cursor=None, limit=None):
        native._call("get_group_join_requests", ref, (group, cursor, limit))
        return {"list": [{
            "member_openid": "applicant", "join_request_id": "request-9",
            "apply_at": "2999-01-01T00:00:00+00:00", "apply_source": "self_apply",
        }], "next_cursor": ""}

    native.get_group_join_requests = future_time
    with pytest.raises(GroupToolError, match="future"):
        await tools.call(item, "list_join_requests")


async def test_untrusted_qq_text_fields_strip_control_chars_and_bound_length():
    tools, native, store, now = build(session_config={"admins_id": ["actor-1"]})
    item, _reply = event(now, admin=True)
    dirty = "群名\r\n\t\x00\x7f" + ("x" * 300)

    async def dirty_group_info(ref, group):
        native._call("group_info", ref, (group,))
        return {"group_openid": group, "group_name": dirty, "group_member_num": 5}

    async def dirty_group_member(ref, group, user):
        native._call("group_member", ref, (group, user))
        return {
            "member_openid": user,
            "username": dirty if user != "actor-1" else "Actor",
            "member_role": "admin" if user == "actor-1" else "member",
            "bot": False,
        }

    async def dirty_member_list(ref, group, cursor=""):
        native._call("get_group_member_list", ref, (group, cursor))
        return {
            "members": [{"member_openid": "member-1", "username": dirty, "member_role": "member", "bot": False}],
            "next_cursor": "",
        }

    async def dirty_mutes(ref, group):
        native._call("group_mutes", ref, (group,))
        return {
            "members": [{"member_openid": "member-1", "username": dirty, "mute_expire_at": "soon"}],
            "global_rule": {"mode": "none"},
        }

    async def dirty_blacklist(ref, group, cursor=None, limit=None):
        native._call("get_group_member_blacklist", ref, (group, cursor, limit))
        return {
            "users": [{"member_openid": "member-1", "username": dirty, "banned_at": "yesterday", "bot": False}],
            "next_cursor": "",
        }

    async def dirty_join_requests(ref, group, cursor=None, limit=None):
        native._call("get_group_join_requests", ref, (group, cursor, limit))
        return {
            "list": [{
                "member_openid": "applicant", "username": dirty, "apply_at": "2020-01-01T00:00:00+00:00",
                "apply_source": "self_apply", "join_request_id": "request-1", "auto_approved": None,
            }],
            "next_cursor": "",
        }

    async def dirty_strategies(ref, cursor=None, limit=None):
        native._call("get_join_approval_strategies", ref, (cursor, limit))
        return {
            "strategies": [{"strategy_id": "strategy-1", "remark": dirty, "is_enable": "on"}],
            "next_cursor": "",
        }

    native.group_info = dirty_group_info
    native.group_member = dirty_group_member
    native.get_group_member_list = dirty_member_list
    native.group_mutes = dirty_mutes
    native.get_group_member_blacklist = dirty_blacklist
    native.get_group_join_requests = dirty_join_requests
    native.get_join_approval_strategies = dirty_strategies

    group = await tools.call(item, "get_group")
    member = await tools.call(item, "get_member", member_openid="member-1", refresh=True)
    listed = await tools.call(item, "list_members")
    found = await tools.call(item, "find_known_members", query="群名   ")
    mutes = await tools.call(item, "list_mutes")
    blacklist = await tools.call(item, "list_blacklist")
    requests = await tools.call(item, "list_join_requests")
    strategies = await tools.call(item, "list_join_strategies")

    cleaned_values = [
        group["group_name"],
        member["username"],
        listed["members"][0]["username"],
        found["candidates"][0]["username"],
        mutes["members"][0]["username"],
        blacklist["users"][0]["username"],
        requests["list"][0]["username"],
        strategies["strategies"][0]["remark"],
        list(store.data["known"].values())[0][0]["username"],
    ]
    for value in cleaned_values:
        assert len(value) == MAX_TEXT_FIELD
        assert value.startswith("群名   x")
        assert all(ord(ch) >= 32 and ord(ch) != 127 and ch not in "\r\n\t" for ch in value)
    assert mutes["members"][0]["mute_expire_at"] == "soon"
    assert blacklist["users"][0]["banned_at"] == "yesterday"
    assert requests["list"][0]["apply_source"] == "self_apply"
    assert strategies["strategies"][0]["is_enable"] == "on"


async def test_approve_presend_failure_and_cancel_restore_pending_flag():
    tools, native, store, now = build(writes=True)
    item, _reply = event(now)
    flag = (await tools.call(item, "list_join_requests"))["list"][0]["flag"]

    seen = {"n": 0}
    original_member = native.group_member

    async def demote_on_confirm(ref, group, user):
        seen["n"] += 1
        data = await original_member(ref, group, user)
        if seen["n"] == 2:
            data = dict(data)
            data["member_role"] = "member"
        return data

    native.group_member = demote_on_confirm
    with pytest.raises(GroupToolError, match="administrator"):
        await tools.call(item, "approve_join_request", flag=flag, approve=True)
    assert writes(native) == []
    assert store.data["flags"][flag]["state"] == "pending"
    assert "decision" not in store.data["flags"][flag]
    assert tools._pending == {}

    native.group_member = original_member
    assert (await tools.call(item, "approve_join_request", flag=flag, approve=True))["state"] == "succeeded"
    assert len(writes(native)) == 1

    tools, native, store, now = build(writes=True)
    item, _reply = event(now, message="msg-cancel-confirm")
    flag = (await tools.call(item, "list_join_requests"))["list"][0]["flag"]
    confirm_started = asyncio.Event()
    confirm_release = asyncio.Event()
    calls = {"n": 0}
    orig_member = native.group_member

    async def blocking_confirm(ref, group, user):
        calls["n"] += 1
        data = await orig_member(ref, group, user)
        if calls["n"] == 2:
            confirm_started.set()
            await confirm_release.wait()
        return data

    native.group_member = blocking_confirm
    task = asyncio.create_task(tools.call(item, "approve_join_request", flag=flag, approve=True))
    await asyncio.wait_for(confirm_started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)
    assert writes(native) == []
    assert store.data["flags"][flag]["state"] == "pending"
    assert "decision" not in store.data["flags"][flag]
    assert tools._pending == {}

    native.group_member = orig_member
    assert (await tools.call(item, "approve_join_request", flag=flag, approve=True))["state"] == "succeeded"
    assert len(writes(native)) == 1

    tools, native, store, now = build(writes=True)
    item, _reply = event(now, message="msg-cancel-sent")
    flag = (await tools.call(item, "list_join_requests"))["list"][0]["flag"]
    sent_started = asyncio.Event()
    sent_release = asyncio.Event()

    async def slow_approve(ref, group, member, op, request_id, reason, blacklist, *, operation_id=None):
        native._call("approve_group_join_request", ref, (group, member, op, request_id, reason, blacklist, operation_id))
        sent_started.set()
        await sent_release.wait()
        return None

    native.approve_group_join_request = slow_approve
    task = asyncio.create_task(tools.call(item, "approve_join_request", flag=flag, approve=True))
    await asyncio.wait_for(sent_started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)
    assert store.data["flags"][flag]["state"] == "unknown"
    with pytest.raises(GroupToolError, match="unused flag"):
        await tools.call(item, "approve_join_request", flag=flag, approve=True)
    assert len(writes(native)) == 1


async def test_finish_flag_save_failure_clears_pending_and_keeps_succeeded_result(caplog):
    tools, native, store, now = build(writes=True)
    item, _reply = event(now)
    flag = (await tools.call(item, "list_join_requests"))["list"][0]["flag"]
    original_save = store.save

    async def fail_finish_save(document):
        row = document.get("flags", {}).get(flag) if type(document) is dict else None
        if type(row) is dict and row.get("state") == "consumed":
            raise RuntimeError("disk owner_token secret-flag")
        await original_save(document)

    store.save = fail_finish_save
    with caplog.at_level(logging.WARNING, logger="astrbot"):
        result = await tools.call(item, "approve_join_request", flag=flag, approve=True)
    assert result["state"] == "succeeded"
    assert tools._pending == {}
    assert store.data["flags"][flag]["state"] == "inflight"
    assert any(
        "Group join flag state could not be saved" in record.message
        and "secret-flag" not in record.message
        and "owner_token" not in record.message
        for record in caplog.records
    )

    store.save = original_save
    with pytest.raises(GroupToolError, match="unused flag"):
        await tools.call(item, "approve_join_request", flag=flag, approve=False, reason="no")
    assert len(writes(native)) == 1

    tools, native, store, now = build(writes=True)
    item, _reply = event(now, message="msg-finish-error-save")
    flag = (await tools.call(item, "list_join_requests"))["list"][0]["flag"]
    orig_save = store.save

    async def fail_restore_save(document):
        row = document.get("flags", {}).get(flag) if type(document) is dict else None
        if type(row) is dict and row.get("state") == "pending" and "decision" not in row:
            raise RuntimeError("disk owner_token")
        await orig_save(document)

    store.save = fail_restore_save
    native.write_error = NativeError("not_sent", code="not_ready")
    with pytest.raises(NativeError, match="not_ready"):
        await tools.call(item, "approve_join_request", flag=flag, approve=True)
    assert tools._pending == {}


async def test_consumed_flags_recycle_only_when_expired_and_at_capacity():
    def filled_flags(state, expires):
        return {
            f"old-{index}": {
                "actor": "actor-1", "group": "g-1", "platform_id": "bot", "generation": "gen-1",
                "member_openid": f"u-{index}", "join_request_id": f"req-{index}",
                "expires": expires, "state": state,
            }
            for index in range(MAX_FLAGS)
        }

    tools, _native, store, now = build()
    item, _reply = event(now)

    store.data = {"operations": {}, "flags": filled_flags("unknown", now[0] - 10), "known": {}}
    with pytest.raises(GroupToolError, match="capacity"):
        await tools.call(item, "list_join_requests")

    store.data = {"operations": {}, "flags": filled_flags("consumed", now[0] + 10), "known": {}}
    with pytest.raises(GroupToolError, match="capacity"):
        await tools.call(item, "list_join_requests")

    store.data = {"operations": {}, "flags": filled_flags("consumed", now[0] - 10), "known": {}}
    listed = await tools.call(item, "list_join_requests")
    assert len(listed["list"]) == 1
    new_flag = listed["list"][0]["flag"]
    assert len(store.data["flags"]) == MAX_FLAGS
    assert "old-0" not in store.data["flags"]
    assert "old-1" in store.data["flags"] and new_flag in store.data["flags"]
