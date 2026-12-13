"""Group tools owned by this extension.

Authorization, join flags and the operation ledger stay here. QQ reads and
writes go through the qq-native service and the signed reply ref.
"""

import asyncio
import hashlib
import json
import secrets
import time
from datetime import UTC, datetime
from .plugin_config import APPROVAL_TTL_DEFAULT, settings_of

PLATFORMS = ("qq_official_v2", "qq_official_v2_webhook")
GROUP_EVENTS = {"GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"}
SOURCE_WINDOW = 3600
FLAG_TTL = APPROVAL_TTL_DEFAULT
MAX_OPERATIONS = 128
MAX_FLAGS = 256
MAX_KNOWN_GROUPS = 16
MAX_KNOWN_MEMBERS = 40
KNOWN_RESULTS = 20
STORE_KEY = "qq_group_tools"
TERMINAL = {"succeeded", "rejected", "partial", "unknown"}
READ_TOOLS = {"get_group", "get_member", "list_members", "find_known_members"}
GROUP_TOOLS = {
    "list_mutes", "mute_members", "kick_members", "list_blacklist", "change_blacklist",
    "list_join_requests", "approve_join_request", "get_operation_status",
}
ROBOT_TOOLS = {"list_join_strategies"}
WRITE_TOOLS = {"mute_members", "kick_members", "change_blacklist", "approve_join_request"}
TOOL_NAMES = READ_TOOLS | GROUP_TOOLS | ROBOT_TOOLS
DETAIL_LISTS = ("removed", "failed", "succeeded", "blacklist_failed", "blacklist_succeeded", "user_ids")


class GroupToolError(Exception):
    """A refusal produced by this extension before or instead of a QQ write."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message



def _retrieve(future):
    if future.cancelled() or not future.done():
        return
    future.exception()

class KvStore:
    """Persist one plain JSON document through the plugin Star KV API."""

    def __init__(self, star):
        self._star = star

    async def load(self):
        raw = await self._star.get_kv_data(STORE_KEY, None)
        return raw if type(raw) is dict else _empty()

    async def save(self, document):
        await self._star.put_kv_data(STORE_KEY, _plain(document))

    async def clear(self):
        await self._star.delete_kv_data(STORE_KEY)


class GroupTools:
    """Run the 13 group tools for one extension load."""

    def __init__(self, star, *, store=None, clock=None):
        self._star = star
        self._store = store if store is not None else KvStore(star)
        self._clock = clock or time.time
        self._lock = asyncio.Lock()
        self._closed = False
        self._operations = {}
        self._flags = {}
        self._flags = {}
        self._member_cache = {}
    async def close(self):
        """Drop this load's in-memory state and waiters, retaining persisted results."""
        async with self._lock:
            self._closed = True
            pending = [*self._operations.values(), *self._flags.values()]
            self._operations.clear()
            self._flags.clear()
            self._member_cache.clear()

        disabled = GroupToolError("tool_disabled", "Group tools are unloaded.")
        for future in pending:
            if not future.done():
                future.set_exception(disabled)

    async def call(self, event, name, **args):
        """Execute one short tool name from the signed reply source."""
        if self._closed:
            raise GroupToolError("tool_disabled", "Group tools are unloaded.")
        if name not in TOOL_NAMES:
            raise GroupToolError("invalid_tool", "No group tool is registered under this name.")
        if "admin" in args or "plugin_id" in args:
            raise GroupToolError("invalid_params", "admin and plugin_id are not tool arguments.")
        if not settings_of(self._star).allows(name):
            raise GroupToolError("tool_disabled", "This group tool is turned off.")
        scope = _scope(event, self._clock)
        token = getattr(self._star, "_token", None)
        native = getattr(self._star, "native", None)
        if type(token) is not str or not token or native is None:
            raise GroupToolError("not_bound", "QQ native service is not bound.")
        ref = scope.ref(token)
        _reject_unknown(name, args)
        if name in ROBOT_TOOLS:
            if not callable(getattr(event, "is_admin", None)) or event.is_admin() is not True:
                raise GroupToolError("host_admin_required", "Robot-wide strategies require an AstrBot administrator.")
        elif name in GROUP_TOOLS:
            await self._require_group_admin(native, ref, scope)
        if name == "get_group":
            return _group(await native.group_info(ref, scope.group), scope.group)
        if name == "get_member":
            user = _text_id(args["member_openid"], "invalid_id")
            refresh = args.get("refresh", False)
            if type(refresh) is not bool:
                raise GroupToolError("invalid_refresh", "refresh must be boolean.")
            if user != scope.actor:
                await self._require_member_profile(native, ref, scope)
            return await self._cached_member(native, ref, scope, user, refresh)
        if name == "list_members":
            await self._require_member_profile(native, ref, scope)
            cursor = _cursor(args.get("cursor", ""))
            page = await native.get_group_member_list(ref, scope.group, cursor)
            members, nxt = _member_page(page, cursor)
            await self._remember(scope, members)
            return {"members": members, "next_cursor": nxt, "pagination_done": nxt == ""}
        if name == "find_known_members":
            await self._require_member_profile(native, ref, scope)
            return await self._find_known(scope, args["query"])
        if name == "list_mutes":
            return _mutes(await native.group_mutes(ref, scope.group))
        if name == "list_blacklist":
            cursor = _cursor(args.get("cursor", ""))
            limit = _limit(args.get("limit", 20))
            page = await native.get_group_member_blacklist(ref, scope.group, cursor or None, limit)
            users, nxt = _object_page(page, "users", cursor, limit)
            return {"users": [_blacklist_user(row) for row in users], "next_cursor": nxt}
        if name == "list_join_requests":
            cursor = _cursor(args.get("cursor", ""))
            limit = _limit(args.get("limit", 20))
            page = await native.get_group_join_requests(ref, scope.group, cursor or None, limit)
            rows, nxt = _object_page(page, "list", cursor, 50)
            listed = await self._mint_flags(scope, rows)
            return {"list": listed, "next_cursor": nxt}
        if name == "list_join_strategies":
            cursor = _cursor(args.get("cursor", ""))
            limit = _limit(args.get("limit", 20))
            page = await native.get_join_approval_strategies(ref, cursor or None, limit)
            rows, nxt = _object_page(page, "strategies", cursor, 50)
            return {"strategies": [_strategy(row) for row in rows], "next_cursor": nxt}
        if name == "get_operation_status":
            return await self._status(scope, _text_id(args["operation_id"], "invalid_id"))
        if name == "mute_members":
            users = _members(args["member_openids"])
            seconds = args["duration_seconds"]
            if type(seconds) is not int or not 0 <= seconds <= 30 * 86400:
                raise GroupToolError("invalid_duration", "Group mute duration is 0..2592000 seconds.")
            logical = {"duration_seconds": seconds, "member_openids": users}

            async def send(operation_id):
                request = await self._mute_body(native, ref, scope.group, users, seconds)
                return await native.set_group_restrict_chat_setting(
                    ref, scope.group, request, operation_id=operation_id)

            return await self._write(scope, name, logical, send)
        if name == "kick_members":
            users = _members(args["member_openids"])
            blacklist = args.get("blacklist", False)
            if type(blacklist) is not bool:
                raise GroupToolError("invalid_blacklist", "blacklist must be boolean.")
            if blacklist:
                raise GroupToolError(
                    "unsupported",
                    "QQ no longer accepts a blacklist choice on group removal; call change_blacklist after the removal.",
                )
            logical = {"blacklist": False, "member_openids": users}

            async def send(operation_id, request=users):
                return await native.group_kick(ref, scope.group, request, blacklist=False, operation_id=operation_id)

            return await self._write(scope, name, logical, send)
        if name == "change_blacklist":
            users = _members(args["member_openids"])
            op = args["op"]
            if op not in {"add", "del"}:
                raise GroupToolError("invalid_blacklist", "Choose add or del.")
            logical = {"member_openids": users, "op": op}

            async def send(operation_id, request=(op, users)):
                action, members = request
                return await native.set_group_member_blacklist(
                    ref, scope.group, action, members, operation_id=operation_id)

            return await self._write(scope, name, logical, send)
        return await self._approve(native, ref, scope, args)

    async def _require_group_admin(self, native, ref, scope):
        """Read the signed actor's current role. A failed read sends no write."""
        try:
            member = await native.group_member(ref, scope.group, scope.actor)
        except GroupToolError:
            raise
        except Exception as exc:
            raise GroupToolError(
                "operator_verification_unavailable",
                "A current QQ group role could not be verified.",
            ) from exc
        if type(member) is not dict or member.get("member_role") not in {"owner", "admin"}:
            raise GroupToolError(
                "group_admin_required",
                "Only a current group owner or administrator may manage this group.",
            )

    async def _require_member_profile(self, native, ref, scope):
        """Keep other members' profiles with group managers unless config says everyone."""
        if settings_of(self._star).profile_readers == "everyone":
            return
        await self._require_group_admin(native, ref, scope)

    async def _cached_member(self, native, ref, scope, user, refresh):
        """Return a fresh member, or a get_member cache hit that is still inside the configured TTL."""
        ttl = settings_of(self._star).cache_seconds
        key = (scope.platform_id, scope.generation, scope.group, user)
        if refresh is not True and ttl > 0:
            cached = self._member_cache.get(key)
            if cached is not None and cached[0] > self._clock():
                return dict(cached[1])
        member = _member(await native.group_member(ref, scope.group, user), user)
        if ttl > 0:
            self._member_cache[key] = (self._clock() + ttl, dict(member))
            expired = [item for item, row in self._member_cache.items() if row[0] <= self._clock()]
            for item in expired:
                self._member_cache.pop(item, None)
            while len(self._member_cache) > 128:
                self._member_cache.pop(next(iter(self._member_cache)))
        else:
            self._member_cache.pop(key, None)
        await self._remember(scope, [member])
        return member

    async def _mute_body(self, native, ref, group, users, seconds):
        try:
            data = await native.group_mutes(ref, group)
        except GroupToolError:
            raise
        except Exception as exc:
            raise GroupToolError("invalid_management_response", "QQ did not supply member mute state.") from exc
        rows = data.get("members") if type(data) is dict else None
        if type(rows) is not list:
            raise GroupToolError("invalid_management_response", "QQ did not supply member mute state.")
        muted = set()
        for row in rows:
            if type(row) is not dict or type(row.get("member_openid")) is not str:
                raise GroupToolError("invalid_management_response", "QQ returned a malformed mute record.")
            muted.add(row["member_openid"])
        expiry = datetime.fromtimestamp(self._clock() + seconds, UTC).isoformat() if seconds else ""
        body = []
        for user in users:
            op = "del" if seconds == 0 else "update" if user in muted else "add"
            body.append({"member_openid": user, "mute_expire_at": expiry, "op": op})
        return body

    async def _remember(self, scope, members):
        async with self._lock:
            if self._closed:
                return
            document = _normalize(await self._store.load())
            key = _known_key(scope)
            current = {
                row["member_openid"]: row
                for row in document["known"].get(key, [])
                if type(row) is dict and type(row.get("member_openid")) is str
            }
            for member in members:
                current[member["member_openid"]] = {
                    "member_openid": member["member_openid"],
                    "username": member.get("username", ""),
                    "member_role": member.get("member_role", ""),
                }
            document["known"][key] = list(current.values())[:MAX_KNOWN_MEMBERS]
            if len(document["known"]) > MAX_KNOWN_GROUPS:
                for extra in list(document["known"]):
                    if extra != key:
                        document["known"].pop(extra, None)
                    if len(document["known"]) <= MAX_KNOWN_GROUPS:
                        break
            await self._store.save(document)

    async def _find_known(self, scope, query):
        if type(query) is not str or not 1 <= len(query) <= 100:
            raise GroupToolError("invalid_query", "Supply a bounded name or OpenID fragment.")
        async with self._lock:
            document = _normalize(await self._store.load())
        rows = document["known"].get(_known_key(scope), [])
        found = []
        for row in rows:
            if type(row) is not dict:
                continue
            username = row.get("username") if type(row.get("username")) is str else ""
            openid = row.get("member_openid") if type(row.get("member_openid")) is str else ""
            if query not in username and query not in openid:
                continue
            found.append({
                "member_openid": openid,
                "username": username,
                "member_role": row.get("member_role") if row.get("member_role") in {"member", "admin", "owner"} else "",
            })
            if len(found) == KNOWN_RESULTS:
                break
        return {"candidates": found, "truncated": len(found) == KNOWN_RESULTS and len(rows) > KNOWN_RESULTS}

    async def _mint_flags(self, scope, rows):
        listed = []
        async with self._lock:
            if self._closed:
                raise GroupToolError("tool_disabled", "Group tools are unloaded.")
            document = _normalize(await self._store.load())
            _drop_expired(document, self._clock())
            now = int(self._clock())
            for row in rows:
                if row.get("auto_approved") is not None:
                    continue
                member = _text_id(row.get("member_openid"), "invalid_management_response")
                request_id = _text_id(row.get("join_request_id"), "invalid_management_response")
                flag = _existing_flag(document, scope, member, request_id, now)
                if flag is None:
                    if len(document["flags"]) >= MAX_FLAGS:
                        raise GroupToolError("tool_capacity", "Join flags are at capacity.")
                    flag = secrets.token_urlsafe(18)
                    document["flags"][flag] = {
                        "actor": scope.actor,
                        "group": scope.group,
                        "platform_id": scope.platform_id,
                        "generation": scope.generation,
                        "member_openid": member,
                        "join_request_id": request_id,
                        "expires": now + settings_of(self._star).approval_ttl,
                        "state": "pending",
                    }
                item = {"member_openid": member, "flag": flag}
                for field in ("username", "apply_at", "apply_source"):
                    if type(row.get(field)) is str:
                        item[field] = row[field]
                listed.append(item)
            await self._store.save(document)
        return listed

    async def _approve(self, native, ref, scope, args):
        flag = _text_id(args["flag"], "request_flag_invalid")
        approve = args["approve"]
        reason = args.get("reason", "")
        blacklist = args.get("blacklist", False)
        if type(approve) is not bool or type(blacklist) is not bool or type(reason) is not str or len(reason) > 200:
            raise GroupToolError("invalid_approval", "Provide explicit approval and a bounded rejection reason.")
        if approve and (reason or blacklist):
            raise GroupToolError("invalid_approval", "Rejection fields cannot accompany approval.")
        row, leader, future = await self._claim_flag(scope, flag)
        if not leader:
            return await asyncio.shield(future)
        logical = {"approve": approve, "blacklist": blacklist, "flag": flag, "reason": reason}
        op = "approve" if approve else "decline"
        reject_reason = None if approve else reason
        add_blacklist = None if approve else blacklist

        async def send(operation_id, request=row):
            return await native.approve_group_join_request(
                ref, scope.group, request["member_openid"], op, request["join_request_id"],
                reject_reason, add_blacklist, operation_id=operation_id)

        try:
            result = await self._write(scope, "approve_join_request", logical, send)
        except Exception as exc:
            await self._finish_flag(flag, future, consumed=_phase(exc) != "not_sent", error=exc)
            raise
        await self._finish_flag(flag, future, consumed=True, result=result)
        return result

    async def _claim_flag(self, scope, flag):
        async with self._lock:
            if self._closed:
                raise GroupToolError("tool_disabled", "Group tools are unloaded.")
            document = _normalize(await self._store.load())
            _drop_expired(document, self._clock())
            row = document["flags"].get(flag)
            if not _flag_matches(row, scope, self._clock()):
                raise GroupToolError("request_flag_invalid", "Use an unexpired unused flag for this actor and group.")
            future = self._flags.get(flag)
            if future is not None:
                return None, False, future
            if row["state"] != "pending":
                raise GroupToolError("request_flag_invalid", "Use an unexpired unused flag for this actor and group.")
            row["state"] = "inflight"
            future = asyncio.get_running_loop().create_future()
            future.add_done_callback(_retrieve)
            self._flags[flag] = future
            await self._store.save(document)
            return dict(row), True, future

    async def _finish_flag(self, flag, future, *, consumed, result=None, error=None):
        async with self._lock:
            self._flags.pop(flag, None)
            if not self._closed:
                document = _normalize(await self._store.load())
                row = document["flags"].get(flag)
                if type(row) is dict and row.get("state") == "inflight":
                    row["state"] = "consumed" if consumed else "pending"
                    await self._store.save(document)
        if not future.done():
            if error is not None and not consumed:
                future.set_exception(error)
            elif result is not None:
                future.set_result(result)
            elif error is not None:
                future.set_exception(error)

    async def _status(self, scope, operation_id):
        async with self._lock:
            document = _normalize(await self._store.load())
        row = document["operations"].get(operation_id)
        if not _operation_visible(row, scope):
            return {"operation_id": operation_id, "state": "not_found"}
        return _compact(operation_id, row)

    async def _write(self, scope, tool, logical, send):
        operation_id = _operation_id(scope, tool, logical)
        async with self._lock:
            if self._closed:
                raise GroupToolError("tool_disabled", "Group tools are unloaded.")
            document = _normalize(await self._store.load())
            existing = document["operations"].get(operation_id)
            if type(existing) is dict and existing.get("state") in TERMINAL:
                if not _operation_visible(existing, scope):
                    raise GroupToolError("operation_not_found", "No tool operation belongs to this actor and group.")
                return _compact(operation_id, existing)
            future = self._operations.get(operation_id)
            if future is None:
                if len(document["operations"]) >= MAX_OPERATIONS:
                    raise GroupToolError("tool_capacity", "Retained group operations are at capacity.")
                future = asyncio.get_running_loop().create_future()
                future.add_done_callback(_retrieve)
                self._operations[operation_id] = future
                leader = True
            else:
                leader = False
        if not leader:
            return await asyncio.shield(future)
        try:
            try:
                value = await send(operation_id)
            except asyncio.CancelledError:
                compact = await self._record(scope, tool, operation_id, "unknown", error_phase="unknown")
                if not future.done():
                    future.set_result(compact)
                raise
            except Exception as exc:
                state = _phase(exc)
                if state == "not_sent":
                    if not future.done():
                        future.set_exception(exc)
                    raise
                compact = await self._record(scope, tool, operation_id, state, exc=exc)
                if not future.done():
                    future.set_result(compact)
                return compact
            compact = await self._record(scope, tool, operation_id, "succeeded", value=value)
            if not future.done():
                future.set_result(compact)
            return compact
        finally:
            async with self._lock:
                if self._operations.get(operation_id) is future:
                    self._operations.pop(operation_id, None)
                if not future.done():
                    future.set_exception(GroupToolError("storage_unavailable", "Group tool state could not be saved."))

    async def _record(self, scope, tool, operation_id, state, *, value=None, exc=None, error_phase=None):
        details = _success_details(value) if exc is None else _error_details(exc)
        error = None if exc is None else _error_view(exc, error_phase or state)
        record = {
            "state": state,
            "tool": tool,
            "platform_id": scope.platform_id,
            "generation": scope.generation,
            "actor": scope.actor,
            "group": scope.group,
            "details": details,
        }
        if error is not None:
            record["error"] = error
        async with self._lock:
            if self._closed:
                return _compact(operation_id, record)
            document = _normalize(await self._store.load())
            current = document["operations"].get(operation_id)
            if not (type(current) is dict and current.get("state") in TERMINAL):
                document["operations"][operation_id] = record
                await self._store.save(document)
            else:
                record = current
        return _compact(operation_id, record)


class Scope:
    """Actor, group and generation copied from a signed reply ref."""

    def __init__(self, platform_id, generation, group, actor, message_id, event_id, source):
        self.platform_id = platform_id
        self.generation = generation
        self.group = group
        self.actor = actor
        self.message_id = message_id
        self.event_id = event_id
        self.source = source

    def ref(self, token):
        return {
            "platform_id": self.platform_id,
            "generation": self.generation,
            "source": self.source,
            "owner_token": token,
        }


def _scope(event, clock):
    platform = event.get_platform_name() if callable(getattr(event, "get_platform_name", None)) else None
    if platform not in PLATFORMS or _event_type(event) not in GROUP_EVENTS:
        raise GroupToolError("tool_scope_unavailable", "A live QQ V2 group chat is required.")
    if not callable(getattr(event, "get_extra", None)):
        raise GroupToolError("tool_scope_unavailable", "A signed QQ reply source is required.")
    reply = event.get_extra("qq_v2_reply_ref")
    if type(reply) is not dict:
        raise GroupToolError("tool_scope_unavailable", "A signed QQ reply source is required.")
    platform_id = reply.get("platform_id")
    generation = reply.get("generation")
    source = reply.get("source")
    if type(platform_id) is not str or type(generation) is not str or type(source) is not str:
        raise GroupToolError("stale_source", "The QQ reply source is incomplete.")
    platform_id = _text_id(platform_id, "stale_source")
    generation = _text_id(generation, "stale_source")
    if len(source) > 65536 or not source.isascii() or "." not in source:
        raise GroupToolError("stale_source", "The QQ reply source is incomplete.")
    try:
        payload = json.loads(source.split(".", 1)[1])
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise GroupToolError("stale_source", "The QQ reply source is incomplete.") from None
    if type(payload) is not dict:
        raise GroupToolError("stale_source", "The QQ reply source is incomplete.")
    route = payload.get("route")
    if type(route) is not list or len(route) < 2 or route[0] != "group":
        raise GroupToolError("tool_scope_unavailable", "A live QQ V2 group chat is required.")
    group = _text_id(route[1], "stale_source")
    actor = _text_id(payload.get("actor"), "stale_source")
    message_id = payload.get("message_id")
    if type(message_id) is not str:
        raise GroupToolError("tool_scope_unavailable", "A signed group message source is required.")
    message_id = _text_id(message_id, "stale_source")
    event_id = payload.get("event_id")
    if event_id is not None:
        event_id = _text_id(event_id, "stale_source")
    sent = payload.get("sent_at")
    received = payload.get("received_at")
    if type(sent) not in {int, float} or type(received) not in {int, float} or isinstance(sent, bool) or isinstance(received, bool):
        raise GroupToolError("stale_source", "The QQ reply source is incomplete.")
    if min(sent, received) + SOURCE_WINDOW <= clock():
        raise GroupToolError("tool_source_expired", "A historical event cannot initiate a new group tool call.")
    return Scope(platform_id, generation, group, actor, message_id, "" if event_id is None else event_id, source)


def _event_type(event):
    payload = getattr(getattr(event, "message_obj", None), "raw_message", None)
    if not isinstance(payload, dict):
        payload = getattr(event, "raw_data", None)
    if not isinstance(payload, dict):
        return None
    if payload.get("derived_from_interaction"):
        return None
    return payload.get("t")


def _reject_unknown(name, args):
    allowed = {
        "get_group": set(),
        "get_member": {"member_openid", "refresh"},
        "list_members": {"cursor"},
        "find_known_members": {"query"},
        "list_mutes": set(),
        "mute_members": {"member_openids", "duration_seconds"},
        "kick_members": {"member_openids", "blacklist"},
        "list_blacklist": {"cursor", "limit"},
        "change_blacklist": {"op", "member_openids"},
        "list_join_requests": {"cursor", "limit"},
        "approve_join_request": {"flag", "approve", "reason", "blacklist"},
        "list_join_strategies": {"cursor", "limit"},
        "get_operation_status": {"operation_id"},
    }[name]
    if set(args) - allowed:
        raise GroupToolError("invalid_params", "Unsupported group tool arguments.")
    required = {
        "get_member": {"member_openid"},
        "find_known_members": {"query"},
        "mute_members": {"member_openids", "duration_seconds"},
        "kick_members": {"member_openids"},
        "change_blacklist": {"op", "member_openids"},
        "approve_join_request": {"flag", "approve"},
        "get_operation_status": {"operation_id"},
    }.get(name, set())
    if required - set(args):
        raise GroupToolError("invalid_params", "A required group tool argument is missing.")


def _operation_id(scope, tool, logical):
    payload = json.dumps([
        scope.platform_id, scope.generation, scope.message_id, scope.event_id,
        scope.actor, scope.group, tool, logical,
    ], ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return "ext-" + hashlib.sha256(payload.encode()).hexdigest()


def _phase(exc):
    phase = getattr(exc, "phase", None)
    if phase == "partial":
        return "partial"
    if phase == "rejected":
        return "rejected"
    if phase in {"unknown", "result_unknown"}:
        return "unknown"
    return "not_sent"


def _text_id(value, code):
    if type(value) is not str or not value or len(value) > 512 or any(ord(char) < 32 for char in value):
        raise GroupToolError(code, "Expected a nonempty string identifier.")
    return value


def _members(values):
    if type(values) is not list or not 1 <= len(values) <= 20:
        raise GroupToolError("invalid_members", "Provide 1..20 explicit member OpenIDs.")
    names = [_text_id(value, "invalid_members") for value in values]
    if len(set(names)) != len(names):
        raise GroupToolError("invalid_members", "Duplicate member OpenIDs are not accepted.")
    return sorted(names)


def _cursor(value):
    if type(value) is not str or len(value) > 4096:
        raise GroupToolError("invalid_cursor", "A bounded cursor string is required.")
    return value


def _limit(value):
    if type(value) is not int or isinstance(value, bool) or not 1 <= value <= 20:
        raise GroupToolError("invalid_limit", "Page size must be 1..20.")
    return value


def _group(data, group):
    if (type(data) is not dict or data.get("group_openid") != group or type(data.get("group_name")) is not str
            or type(data.get("group_member_num")) is not int or isinstance(data.get("group_member_num"), bool)
            or data["group_member_num"] < 0):
        raise GroupToolError("invalid_management_response", "QQ group identity differs from the signed group.")
    return {
        "group_openid": data["group_openid"],
        "group_name": data["group_name"],
        "group_member_num": data["group_member_num"],
    }


def _member(data, expected=None):
    if (type(data) is not dict or type(data.get("member_openid")) is not str
            or type(data.get("username")) is not str or data.get("member_role") not in {"member", "admin", "owner"}
            or type(data.get("bot")) is not bool):
        raise GroupToolError("invalid_management_response", "QQ member response is incomplete.")
    if expected is not None and data["member_openid"] != expected:
        raise GroupToolError("invalid_management_response", "QQ member response belongs to another identity.")
    return {
        "member_openid": data["member_openid"],
        "username": data["username"],
        "member_role": data["member_role"],
        "bot": data["bot"],
    }


def _member_page(page, cursor):
    rows, nxt = _object_page(page, "members", cursor, 30)
    return [_member(row) for row in rows], nxt


def _object_page(page, field, cursor, limit):
    if (type(page) is not dict or type(page.get(field)) is not list or len(page[field]) > limit
            or type(page.get("next_cursor")) is not str or len(page["next_cursor"]) > 4096
            or cursor and page["next_cursor"] == cursor):
        raise GroupToolError("invalid_management_response", "QQ returned an incomplete management page.")
    for row in page[field]:
        if type(row) is not dict:
            raise GroupToolError("invalid_management_response", "QQ returned a malformed management record.")
    return page[field], page["next_cursor"]


def _blacklist_user(row):
    user = _text_id(row.get("member_openid"), "invalid_management_response")
    item = {"member_openid": user}
    for field in ("username", "banned_at"):
        if type(row.get(field)) is str:
            item[field] = row[field]
    if type(row.get("bot")) is bool:
        item["bot"] = row["bot"]
    return item


def _strategy(row):
    strategy_id = _text_id(row.get("strategy_id"), "invalid_management_response")
    item = {"strategy_id": strategy_id}
    for field in ("remark", "is_enable"):
        if type(row.get(field)) is str:
            item[field] = row[field]
    return item


def _mutes(data):
    rows = data.get("members") if type(data) is dict else None
    if type(rows) is not list:
        raise GroupToolError("invalid_management_response", "QQ did not supply member mute state.")
    members = []
    for row in rows[:100]:
        if type(row) is not dict or type(row.get("member_openid")) is not str:
            raise GroupToolError("invalid_management_response", "QQ returned a malformed mute record.")
        item = {"member_openid": row["member_openid"]}
        for field in ("username", "mute_expire_at"):
            if type(row.get(field)) is str:
                item[field] = row[field]
        members.append(item)
    mode = data.get("global_rule")
    return {
        "members": members,
        "mode": mode.get("mode") if type(mode) is dict and type(mode.get("mode")) is str else None,
        "truncated": len(rows) > 100,
    }


def _known_key(scope):
    return "\0".join((scope.platform_id, scope.generation, scope.group, scope.actor))


def _existing_flag(document, scope, member, request_id, now):
    for flag, row in document["flags"].items():
        if (type(row) is dict and row.get("state") == "pending" and row.get("expires", 0) > now
                and row.get("actor") == scope.actor and row.get("group") == scope.group
                and row.get("platform_id") == scope.platform_id and row.get("generation") == scope.generation
                and row.get("member_openid") == member and row.get("join_request_id") == request_id):
            return flag
    return None


def _flag_matches(row, scope, now):
    if type(row) is not dict or row.get("state") not in {"pending", "inflight"}:
        return False
    if type(row.get("expires")) is not int or row["expires"] <= now:
        return False
    return (row.get("actor") == scope.actor and row.get("group") == scope.group
            and row.get("platform_id") == scope.platform_id and row.get("generation") == scope.generation
            and type(row.get("member_openid")) is str and type(row.get("join_request_id")) is str)


def _operation_visible(row, scope):
    return (type(row) is dict and row.get("platform_id") == scope.platform_id
            and row.get("generation") == scope.generation and row.get("actor") == scope.actor
            and row.get("group") == scope.group and row.get("state") in TERMINAL | {"not_found"})


def _compact(operation_id, row):
    result = {"operation_id": operation_id, "state": row["state"], "tool": row["tool"]}
    details = row.get("details")
    if type(details) is dict and details:
        result["details"] = details
    error = row.get("error")
    if type(error) is dict and error:
        result["error"] = error
    return result


def _success_details(value):
    details = {"state": "succeeded"}
    if type(value) is not dict:
        return details
    if type(value.get("state")) is str and value["state"] in {"succeeded", "partial"}:
        details["state"] = value["state"]
    for key in DETAIL_LISTS:
        item = value.get(key)
        if type(item) is list and all(type(part) is str and len(part) <= 512 for part in item):
            details[key] = item[:20]
    return details


def _error_details(exc):
    raw = getattr(exc, "details", None)
    if type(raw) is not dict:
        return {}
    details = {}
    for key in DETAIL_LISTS:
        item = raw.get(key)
        if type(item) is list and all(type(part) is str and len(part) <= 512 for part in item):
            details[key] = item[:20]
    return details


def _error_view(exc, state):
    phase = getattr(exc, "phase", None)
    view = {"phase": phase if type(phase) is str and len(phase) <= 64 else state}
    code = getattr(exc, "code", None)
    if type(code) is str and code and len(code) <= 64:
        view["code"] = code
    business = getattr(exc, "business_code", None)
    if type(business) is int and not isinstance(business, bool):
        view["business_code"] = business
    return view


def _empty():
    return {"operations": {}, "flags": {}, "known": {}}


def _normalize(raw):
    document = _empty()
    if type(raw) is not dict:
        return document
    for field in document:
        if type(raw.get(field)) is dict:
            document[field] = raw[field]
    return document


def _drop_expired(document, now):
    document["flags"] = {
        flag: row for flag, row in document["flags"].items()
        if type(row) is dict and type(row.get("expires")) is int and row["expires"] > now
    }


def _plain(value):
    return json.loads(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
