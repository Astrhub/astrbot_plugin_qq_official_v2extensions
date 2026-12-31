"""Group tools owned by this extension.

Authorization, join flags and the operation ledger stay here. QQ reads and
writes go through the qq-native service and the signed reply ref.
"""

import asyncio
import contextvars
import hashlib
import math
import json
import secrets
import time
from datetime import UTC, datetime
from astrbot.api import logger
from .plugin_config import APPROVAL_TTL_DEFAULT, settings_of

PLATFORMS = ("qq_official_v2", "qq_official_v2_webhook")
GROUP_EVENTS = {"GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"}
SOURCE_WINDOW = 3600
FLAG_TTL = APPROVAL_TTL_DEFAULT
MAX_OPERATIONS = 128
MAX_FLAGS = 256
MAX_KNOWN_GROUPS = 16
MAX_KNOWN_MEMBERS = 40
MAX_TEXT_FIELD = 256
KNOWN_RESULTS = 20
STORE_KEY = "qq_group_tools"
TERMINAL = {"succeeded", "rejected", "partial", "unknown"}
READ_TOOLS = {"get_group", "get_member", "list_members", "find_known_members"}
GROUP_TOOLS = {
    "list_mutes", "mute_members", "kick_members", "list_blacklist", "change_blacklist",
    "list_join_requests", "approve_join_request", "get_operation_status", "delete_message", "search_messages",
}
ROBOT_TOOLS = {"list_join_strategies"}
WRITE_TOOLS = {"mute_members", "kick_members", "change_blacklist", "approve_join_request", "delete_message"}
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

def _make_future():
    future = asyncio.get_running_loop().create_future()
    future.add_done_callback(_retrieve)
    return future


def _fulfill(future, *, result=None, error=None):
    if future.done():
        return
    if error is not None:
        future.set_exception(error)
    else:
        future.set_result(result)


def _report(kind, exc):
    logger.warning("%s: %s", kind, type(exc).__name__)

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
    """Run the group tools and message deletion for one extension load."""

    def __init__(self, star, *, store=None, clock=None):
        self._star = star
        self._store = store if store is not None else KvStore(star)
        self._clock = clock or time.time
        self._lock = asyncio.Lock()
        self._closed = False
        self._pending = {}
        self._member_cache = {}

    async def close(self):
        """Retain persisted results and let an in-flight write finish its future."""
        async with self._lock:
            self._closed = True
            pending = list(self._pending.values())
        if pending:
            await asyncio.wait([asyncio.shield(item) for item in pending])
        async with self._lock:
            leftover = [item for item in self._pending.values() if not item.done()]
            self._pending.clear()
            self._member_cache.clear()
        disabled = GroupToolError("tool_disabled", "Group tools are unloaded.")
        for future in leftover:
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
            if not self._is_host_admin(event, scope):
                raise GroupToolError("host_admin_required", "Robot-wide strategies require an AstrBot administrator.")
        elif name in GROUP_TOOLS:
            await self._require_group_admin(native, ref, scope, event)
        if name == "search_messages":
            query = args.get("query", "")
            if type(query) is not str:
                raise GroupToolError("invalid_query", "Message search query must be a string.")
            limit = _limit(args.get("limit", 20))
            result = await native.search_message_history(ref, scope.group, query=query, limit=limit)
            return _history(result, limit)
        if name == "delete_message":
            message_id = _text_id(args["message_id"], "invalid_id")
            logical = {"message_id": message_id}
            async def confirm():
                await self._require_group_admin(native, ref, scope, event)
            async def send(operation_id):
                return await native.recall_group_message(
                    ref, scope.group, message_id, operation_id=operation_id)
            return await self._write(scope, name, logical, send, confirm=confirm)
        if name == "get_group":
            return _group(await native.group_info(ref, scope.group), scope.group)
        if name == "get_member":
            user = _text_id(args["member_openid"], "invalid_id")
            refresh = args.get("refresh", False)
            if type(refresh) is not bool:
                raise GroupToolError("invalid_refresh", "refresh must be boolean.")
            if user != scope.actor:
                await self._require_member_profile(native, ref, scope, event)
            return await self._cached_member(native, ref, scope, user, refresh)
        if name == "list_members":
            await self._require_member_profile(native, ref, scope, event)
            cursor = _cursor(args.get("cursor", ""))
            page = await native.get_group_member_list(ref, scope.group, cursor)
            members, nxt = _member_page(page, cursor)
            await self._keep_known(scope, members)
            return {"members": members, "next_cursor": nxt, "pagination_done": nxt == ""}
        if name == "find_known_members":
            await self._require_member_profile(native, ref, scope, event)
            await native.capabilities(ref)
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
        async def confirm():
            await self._require_group_admin(native, ref, scope, event)

        if name == "mute_members":
            users = _members(args["member_openids"])
            seconds = args["duration_seconds"]
            if type(seconds) is not int or not 0 <= seconds <= 30 * 86400:
                raise GroupToolError("invalid_duration", "Group mute duration is 0..2592000 seconds.")
            logical = {"duration_seconds": seconds, "member_openids": users}
            async def prepare():
                return await self._mute_body(native, ref, scope.group, users, seconds)

            async def send(operation_id, request):
                return await native.set_group_restrict_chat_setting(
                    ref, scope.group, request, operation_id=operation_id)

            return await self._write(scope, name, logical, send, prepare=prepare, confirm=confirm)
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

            return await self._write(scope, name, logical, send, confirm=confirm)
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

            return await self._write(scope, name, logical, send, confirm=confirm)
        return await self._approve(native, ref, scope, args, event)

    def _is_host_admin(self, event, scope):
        """Read the current UMO configuration outside the active message snapshot."""
        context = getattr(self._star, "context", None)
        get_config = getattr(context, "get_config", None)
        origin = getattr(event, "unified_msg_origin", None)
        if not callable(get_config) or type(origin) is not str or not origin:
            return False
        config = contextvars.Context().run(get_config, origin)
        admins = config.get("admins_id", []) if callable(getattr(config, "get", None)) else []
        return type(admins) is list and any(type(admin) is str and admin == scope.actor for admin in admins)
    async def _require_group_admin(self, native, ref, scope, event):
        """Read the signed actor's current role. A failed read sends no write."""
        if self._is_host_admin(event, scope):
            return
        try:
            payload = await native.group_member(ref, scope.group, scope.actor)
        except GroupToolError:
            raise
        except Exception as exc:
            raise GroupToolError(
                "operator_verification_unavailable",
                "A current QQ group role could not be verified.",
            ) from exc
        member = _member(payload, scope.actor)
        if member["member_role"] not in {"owner", "admin"}:
            raise GroupToolError(
                "group_admin_required",
                "Only a current group owner, group administrator, or AstrBot administrator may manage this group.",
            )

    async def _require_member_profile(self, native, ref, scope, event):
        """Keep other members' profiles with group managers unless config says everyone."""
        if settings_of(self._star).profile_readers == "everyone":
            return
        await self._require_group_admin(native, ref, scope, event)

    async def _cached_member(self, native, ref, scope, user, refresh):
        """Return a fresh member, or a get_member cache hit that is still inside the configured TTL."""
        ttl = settings_of(self._star).cache_seconds
        key = (scope.platform_id, scope.generation, scope.group, user)
        if refresh is not True and ttl > 0:
            cached = self._member_cache.get(key)
            if cached is not None and cached[0] > self._clock():
                await native.capabilities(ref)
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
        await self._keep_known(scope, [member])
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

    async def _keep_known(self, scope, members):
        try:
            await self._remember(scope, members)
        except Exception as exc:
            _report("Group member cache could not be saved", exc)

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
                current.pop(member["member_openid"], None)
                current[member["member_openid"]] = {
                    "member_openid": member["member_openid"],
                    "username": _untrusted_text(member.get("username", "")),
                    "member_role": member.get("member_role", ""),
                }
            document["known"][key] = list(current.values())[-MAX_KNOWN_MEMBERS:]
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
        truncated = False
        for row in rows:
            if type(row) is not dict:
                continue
            username = _untrusted_text(row.get("username")) if type(row.get("username")) is str else ""
            openid = row.get("member_openid") if type(row.get("member_openid")) is str else ""
            if query not in username and query not in openid:
                continue
            if len(found) == KNOWN_RESULTS:
                truncated = True
                break
            found.append({
                "member_openid": openid,
                "username": username,
                "member_role": row.get("member_role") if row.get("member_role") in {"member", "admin", "owner"} else "",
            })
        return {"candidates": found, "truncated": truncated}

    async def _mint_flags(self, scope, rows):
        listed = []
        async with self._lock:
            if self._closed:
                raise GroupToolError("tool_disabled", "Group tools are unloaded.")
            document = _normalize(await self._store.load())
            _drop_expired(document, self._clock())
            now = int(self._clock())
            for row in rows:
                if type(row) is not dict:
                    raise GroupToolError("invalid_management_response", "QQ returned a malformed management record.")
                if row.get("auto_approved") is not None:
                    continue
                member = _text_id(row.get("member_openid"), "invalid_management_response")
                request_id = _text_id(row.get("join_request_id"), "invalid_management_response")
                _checked_application(row, now)
                flag, may_mint = _flag_slot(document, scope, member, request_id, now)
                if flag is None and not may_mint:
                    continue
                if flag is None:
                    _recycle_flags(document, now)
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
                        item[field] = _untrusted_text(row[field]) if field == "username" else row[field]
                listed.append(item)
            await self._store.save(document)
        return listed

    async def _approve(self, native, ref, scope, args, event):
        flag = _text_id(args["flag"], "request_flag_invalid")
        approve = args["approve"]
        reason = args.get("reason", "")
        blacklist = args.get("blacklist", False)
        if type(approve) is not bool or type(blacklist) is not bool or type(reason) is not str or len(reason) > 200:
            raise GroupToolError("invalid_approval", "Provide explicit approval and a bounded rejection reason.")
        if approve and (reason or blacklist):
            raise GroupToolError("invalid_approval", "Rejection fields cannot accompany approval.")
        decision = {"approve": approve, "blacklist": blacklist, "reason": reason}
        row, leader, future = await self._claim_flag(scope, flag, decision)
        if not leader:
            return await asyncio.shield(future)
        logical = {"approve": approve, "blacklist": blacklist, "flag": flag, "reason": reason}
        op = "approve" if approve else "decline"
        reject_reason = None if approve else reason
        add_blacklist = None if approve else blacklist

        async def confirm():
            await self._require_group_admin(native, ref, scope, event)

        dispatched = False

        async def send(operation_id, request=row):
            nonlocal dispatched
            dispatched = True
            return await native.approve_group_join_request(
                ref, scope.group, request["member_openid"], op, request["join_request_id"],
                reject_reason, add_blacklist, operation_id=operation_id)

        try:
            result = await self._write(scope, "approve_join_request", logical, send, confirm=confirm)
        except asyncio.CancelledError:
            outcome = "unknown" if dispatched else "pending"
            await self._finish_flag(flag, future, outcome, error=GroupToolError(
                "approval_conflict" if dispatched else "not_sent",
                "The join decision was cancelled before its result was retained." if dispatched
                else "The join decision was cancelled before it was sent."))
            raise
        except Exception as exc:
            phase = "not_sent" if not dispatched else _phase(exc)
            outcome = "pending" if phase == "not_sent" else "unknown" if phase == "unknown" else "consumed"
            await self._finish_flag(flag, future, outcome, error=exc)
            raise
        outcome = "unknown" if result.get("state") == "unknown" else "consumed"
        await self._finish_flag(flag, future, outcome, result=result)
        return result

    async def _claim_flag(self, scope, flag, decision):
        key = ("flag", flag)
        async with self._lock:
            if self._closed:
                raise GroupToolError("tool_disabled", "Group tools are unloaded.")
            document = _normalize(await self._store.load())
            _drop_expired(document, self._clock())
            row = document["flags"].get(flag)
            if not _flag_matches(row, scope, self._clock()):
                raise GroupToolError("request_flag_invalid", "Use an unexpired unused flag for this actor and group.")
            future = self._pending.get(key)
            if future is not None:
                if row.get("decision") == decision:
                    return None, False, future
                raise GroupToolError(
                    "approval_conflict", "An opposite join decision cannot reuse an in-flight approval.")
            if row["state"] != "pending":
                raise GroupToolError("request_flag_invalid", "Use an unexpired unused flag for this actor and group.")
            if _join_blocked(document, scope, row["member_openid"], row["join_request_id"], flag):
                raise GroupToolError("approval_conflict", "This join request already has a decision.")
            row["state"] = "inflight"
            row["decision"] = decision
            future = _make_future()
            self._pending[key] = future
            try:
                await self._store.save(document)
            except Exception:
                self._pending.pop(key, None)
                raise
            return dict(row), True, future

    async def _finish_flag(self, flag, future, outcome, *, result=None, error=None):
        try:
            async with self._lock:
                try:
                    document = _normalize(await self._store.load())
                    row = document["flags"].get(flag)
                    if type(row) is dict and row.get("state") == "inflight":
                        row["state"] = outcome
                        if outcome == "pending":
                            row.pop("decision", None)
                        await self._store.save(document)
                except Exception as save_error:
                    _report("Group join flag state could not be saved", save_error)
                finally:
                    if self._pending.get(("flag", flag)) is future:
                        self._pending.pop(("flag", flag), None)
        finally:
            if future.done():
                return
            if result is not None:
                future.set_result(result)
            elif error is not None:
                future.set_exception(error)
            else:
                future.set_exception(GroupToolError("storage_unavailable", "Group tool state could not be saved."))

    async def _status(self, scope, operation_id):
        async with self._lock:
            document = _normalize(await self._store.load())
        row = document["operations"].get(operation_id)
        if not _operation_visible(row, scope):
            return {"operation_id": operation_id, "state": "not_found"}
        return _compact(operation_id, row)

    async def _write(self, scope, tool, logical, send, *, prepare=None, confirm=None):
        operation_id = _operation_id(scope, tool, logical)
        key = ("op", operation_id)
        async with self._lock:
            if self._closed:
                raise GroupToolError("tool_disabled", "Group tools are unloaded.")
            future = self._pending.get(key)
            if future is None:
                document = _normalize(await self._store.load())
                existing = document["operations"].get(operation_id)
                if _replay_blocked(existing):
                    if not _operation_visible(existing, scope):
                        raise GroupToolError("operation_not_found", "No tool operation belongs to this actor and group.")
                    return _compact(operation_id, existing)
                future = _make_future()
                self._pending[key] = future
                leader = True
            else:
                leader = False
        if not leader:
            return await asyncio.shield(future)
        owned = False
        try:
            try:
                request = await prepare() if prepare is not None else None
                if confirm is not None:
                    await confirm()
                occupied = await self._reserve(scope, tool, operation_id)
                if occupied is not None:
                    _fulfill(future, result=occupied)
                    return occupied
                owned = True
                value = await send(operation_id, request) if prepare is not None else await send(operation_id)
            except asyncio.CancelledError:
                if owned:
                    compact = await self._seal(scope, tool, operation_id, "unknown", error_phase="unknown")
                    _fulfill(future, result=compact)
                else:
                    _fulfill(future, error=GroupToolError(
                        "not_sent", "The group tool was cancelled before it was sent."))
                raise
            except Exception as exc:
                if not owned:
                    _fulfill(future, error=exc)
                    raise
                state = _phase(exc)
                if state == "not_sent":
                    try:
                        await self._release(operation_id)
                    except Exception as release_error:
                        _report("Group tool reservation could not be released", release_error)
                        _fulfill(future, error=release_error)
                        raise
                    _fulfill(future, error=exc)
                    raise
                compact = await self._seal(scope, tool, operation_id, state, exc=exc)
                _fulfill(future, result=compact)
                return compact
            compact = await self._seal(scope, tool, operation_id, _top_state(value), value=value)
            _fulfill(future, result=compact)
            return compact
        finally:
            async with self._lock:
                if self._pending.get(key) is future:
                    self._pending.pop(key, None)
            if not future.done():
                future.set_exception(GroupToolError(
                    "storage_unavailable", "Group tool state could not be saved."))

    async def _reserve(self, scope, tool, operation_id):
        record = {
            "state": "unknown",
            "reserved": True,
            "tool": tool,
            "platform_id": scope.platform_id,
            "generation": scope.generation,
            "actor": scope.actor,
            "group": scope.group,
            "expires": scope.retain_until,
            "details": {},
        }
        async with self._lock:
            if self._closed:
                raise GroupToolError("tool_disabled", "Group tools are unloaded.")
            document = _normalize(await self._store.load())
            current = document["operations"].get(operation_id)
            if type(current) is dict and current.get("reserved") is not True and current.get("state") in TERMINAL:
                return _compact(operation_id, current)
            if type(current) is dict and current.get("reserved") is True:
                return _compact(operation_id, current)
            _recycle(document, self._clock())
            if len(document["operations"]) >= MAX_OPERATIONS:
                raise GroupToolError("tool_capacity", "Retained group operations are at capacity.")
            document["operations"][operation_id] = record
            await self._store.save(document)
        return None

    async def _release(self, operation_id):
        async with self._lock:
            document = _normalize(await self._store.load())
            row = document["operations"].get(operation_id)
            if type(row) is dict and row.get("reserved") is True:
                document["operations"].pop(operation_id, None)
                await self._store.save(document)

    async def _seal(self, scope, tool, operation_id, state, *, value=None, exc=None, error_phase=None):
        details = _success_details(value) if exc is None else _error_details(exc)
        error = None if exc is None else _error_view(exc, error_phase or state)
        record = {
            "state": state,
            "tool": tool,
            "platform_id": scope.platform_id,
            "generation": scope.generation,
            "actor": scope.actor,
            "group": scope.group,
            "expires": scope.retain_until,
            "details": details,
        }
        if error is not None:
            record["error"] = error
        compact = _compact(operation_id, record)
        try:
            async with self._lock:
                document = _normalize(await self._store.load())
                current = document["operations"].get(operation_id)
                if (type(current) is dict and current.get("reserved") is not True
                        and current.get("state") in TERMINAL):
                    return _compact(operation_id, current)
                document["operations"][operation_id] = record
                await self._store.save(document)
        except Exception as save_error:
            _report("Group tool result could not be saved", save_error)
        return compact


class Scope:
    """Actor, group and generation copied from a signed reply ref."""

    def __init__(self, platform_id, generation, group, actor, message_id, event_id, source, retain_until):
        self.platform_id = platform_id
        self.generation = generation
        self.group = group
        self.actor = actor
        self.message_id = message_id
        self.event_id = event_id
        self.source = source
        self.retain_until = retain_until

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
    except (ValueError, RecursionError):
        raise GroupToolError("stale_source", "The QQ reply source is incomplete.") from None
    if type(payload) is not dict:
        raise GroupToolError("stale_source", "The QQ reply source is incomplete.")
    route = payload.get("route")
    if type(route) is not list or len(route) != 3 or route[0] != "group":
        raise GroupToolError("tool_scope_unavailable", "A live QQ V2 group chat is required.")
    group = _text_id(route[1], "stale_source")
    actor = _text_id(payload.get("actor"), "stale_source")
    message_id = payload.get("message_id")
    if type(message_id) is not str:
        raise GroupToolError("tool_scope_unavailable", "A signed group message source is required.")
    message_id = _text_id(message_id, "stale_source")
    if (platform_id != event.get_platform_id() or group != event.get_group_id()
            or actor != event.get_sender_id() or message_id != event.message_obj.message_id
            or route[2] not in (None, actor)):
        raise GroupToolError("stale_source", "The reply source does not match the current message.")
    event_id = payload.get("event_id")
    if event_id is not None:
        event_id = _text_id(event_id, "stale_source")
    if event_id != event.message_obj.raw_message.get("id"):
        raise GroupToolError("stale_source", "The reply source does not match the current event.")
    sent = payload.get("sent_at")
    received = payload.get("received_at")
    if type(sent) not in (int, float) or type(received) not in (int, float):
        raise GroupToolError("stale_source", "The QQ reply source is incomplete.")
    if min(sent, received) + SOURCE_WINDOW <= clock():
        raise GroupToolError("tool_source_expired", "A historical event cannot initiate a new group tool call.")
    return Scope(
        platform_id, generation, group, actor, message_id,
        "" if event_id is None else event_id, source, min(sent, received) + SOURCE_WINDOW,
    )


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
        "search_messages": {"query", "limit"},
        "get_operation_status": {"operation_id"},
        "delete_message": {"message_id"},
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
        "delete_message": {"message_id"},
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
    if phase == "not_sent":
        return "not_sent"
    if phase in {"unknown", "result_unknown"}:
        return "unknown"
    return "unknown"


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


def _untrusted_text(value, limit=MAX_TEXT_FIELD):
    if type(value) is not str:
        return ""
    cleaned = "".join(
        " " if ch in "\r\n\t" else ch
        for ch in value
        if ch in "\r\n\t" or (ord(ch) >= 32 and ord(ch) != 127)
    )
    return cleaned[:limit]


def _history(data, limit):
    if type(data) is not dict or type(data.get("messages")) is not list:
        raise GroupToolError("invalid_history_response", "QQ native service returned malformed message history.")
    if len(data["messages"]) > limit:
        raise GroupToolError("invalid_history_response", "QQ native service returned too many history messages.")
    messages = []
    for row in data["messages"]:
        if type(row) is not dict:
            raise GroupToolError("invalid_history_response", "QQ native service returned malformed message history.")
        sent_at = row.get("sent_at")
        if (type(sent_at) not in (int, float) or isinstance(sent_at, bool)
                or type(sent_at) is float and not math.isfinite(sent_at)):
            raise GroupToolError("invalid_history_response", "QQ native service returned malformed message history.")
        messages.append({
            "message_id": _text_id(row.get("message_id"), "invalid_history_response"),
            "sender_openid": _text_id(row.get("sender_openid"), "invalid_history_response"),
            "sent_at": sent_at,
            "text": _untrusted_text(row.get("text")),
        })
    search_mode = data.get("search_mode")
    if type(search_mode) is not str or search_mode not in {"fts5", "like"}:
        search_mode = "unknown"
    pending = data.get("search_pending")
    if type(pending) is not int or isinstance(pending, bool) or pending < 0:
        pending = 0
    return {"messages": messages, "search_mode": search_mode, "search_pending": pending}


def _group(data, group):
    if (type(data) is not dict or data.get("group_openid") != group or type(data.get("group_name")) is not str
            or type(data.get("group_member_num")) is not int or isinstance(data.get("group_member_num"), bool)
            or data["group_member_num"] < 0):
        raise GroupToolError("invalid_management_response", "QQ group identity differs from the signed group.")
    return {
        "group_openid": data["group_openid"],
        "group_name": _untrusted_text(data["group_name"]),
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
        "username": _untrusted_text(data["username"]),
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
            item[field] = _untrusted_text(row[field]) if field == "username" else row[field]
    if type(row.get("bot")) is bool:
        item["bot"] = row["bot"]
    return item


def _strategy(row):
    strategy_id = _text_id(row.get("strategy_id"), "invalid_management_response")
    item = {"strategy_id": strategy_id}
    for field in ("remark", "is_enable"):
        if type(row.get(field)) is str:
            item[field] = _untrusted_text(row[field]) if field == "remark" else row[field]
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
                item[field] = _untrusted_text(row[field]) if field == "username" else row[field]
        members.append(item)
    mode = data.get("global_rule")
    return {
        "members": members,
        "mode": mode.get("mode") if type(mode) is dict and type(mode.get("mode")) is str else None,
        "truncated": len(rows) > 100,
    }


def _known_key(scope):
    return "\0".join((scope.platform_id, scope.generation, scope.group, scope.actor))




def _flag_matches(row, scope, now):
    if type(row) is not dict or row.get("state") not in {"pending", "inflight"}:
        return False
    if type(row.get("expires")) is not int or row["expires"] <= now:
        return False
    return (row.get("actor") == scope.actor and row.get("group") == scope.group
            and row.get("platform_id") == scope.platform_id and row.get("generation") == scope.generation
            and type(row.get("member_openid")) is str and type(row.get("join_request_id")) is str)


def _top_state(value):
    if type(value) is dict and value.get("state") in {"partial", "unknown"}:
        return value["state"]
    return "succeeded"


def _replay_blocked(row):
    if type(row) is not dict:
        return False
    if row.get("reserved") is True:
        return True
    return row.get("state") in TERMINAL


def _recycle(document, now):
    if len(document["operations"]) < MAX_OPERATIONS:
        return
    for operation_id in list(document["operations"]):
        if len(document["operations"]) < MAX_OPERATIONS:
            return
        if _spent(document["operations"][operation_id], now):
            document["operations"].pop(operation_id, None)


def _spent(row, now):
    if type(row) is not dict or row.get("reserved") is True:
        return False
    if row.get("state") not in {"succeeded", "rejected", "partial"}:
        return False
    expires = row.get("expires")
    return type(expires) in {int, float} and expires <= now


def _timestamp(value):
    if type(value) is not str:
        raise GroupToolError("invalid_management_response", "A real timezone-aware timestamp is required.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.timestamp()
    except (ValueError, OverflowError):
        raise GroupToolError(
            "invalid_management_response", "A real timezone-aware timestamp is required.") from None


def _checked_application(row, now):
    if row.get("apply_source") not in {"self_apply", "invited"}:
        raise GroupToolError("invalid_management_response", "QQ returned an invalid application source.")
    if _timestamp(row.get("apply_at")) > now + 30:
        raise GroupToolError("invalid_management_response", "QQ returned an application timestamp in the future.")
    if row.get("username") is not None and type(row.get("username")) is not str:
        raise GroupToolError("invalid_management_response", "QQ returned an invalid management field.")


def _same_join(row, scope, member, request_id):
    return (type(row) is dict and row.get("platform_id") == scope.platform_id
            and row.get("generation") == scope.generation and row.get("group") == scope.group
            and row.get("member_openid") == member and row.get("join_request_id") == request_id)


def _flag_slot(document, scope, member, request_id, now):
    reusable = None
    foreign_pending = False
    for flag, row in document["flags"].items():
        if not _same_join(row, scope, member, request_id):
            continue
        if row.get("state") in {"inflight", "consumed", "unknown"}:
            return None, False
        expires = row.get("expires")
        if row.get("state") != "pending" or type(expires) not in {int, float} or expires <= now:
            continue
        if row.get("actor") == scope.actor:
            reusable = flag
        else:
            foreign_pending = True
    if reusable is not None:
        return reusable, False
    if foreign_pending:
        return None, False
    return None, True


def _join_blocked(document, scope, member, request_id, flag):
    for other, row in document["flags"].items():
        if other == flag or not _same_join(row, scope, member, request_id):
            continue
        if row.get("state") in {"pending", "inflight", "consumed", "unknown"}:
            return True
    return False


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
    if type(value.get("state")) is str and value["state"] in {"succeeded", "partial", "unknown"}:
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
    kept = {}
    for flag, row in document["flags"].items():
        if type(row) is not dict:
            continue
        state = row.get("state")
        expires = row.get("expires")
        expired = type(expires) not in {int, float} or expires <= now
        if state in {"inflight", "consumed", "unknown"} or not expired:
            kept[flag] = row
    document["flags"] = kept


def _recycle_flags(document, now):
    if len(document["flags"]) < MAX_FLAGS:
        return
    for flag in list(document["flags"]):
        if len(document["flags"]) < MAX_FLAGS:
            return
        row = document["flags"][flag]
        expires = row.get("expires") if type(row) is dict else None
        if (type(row) is dict and row.get("state") == "consumed"
                and type(expires) in {int, float} and expires <= now):
            document["flags"].pop(flag, None)


def _plain(value):
    return json.loads(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
