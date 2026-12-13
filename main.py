"""Bind to the QQ V2 provider and register the v2menu command.

This plugin does not import the provider package. Group tools and control pages stay unregistered.
"""

import asyncio
import re
import secrets
from typing import Protocol

from astrbot.api.star import Context, ServiceRequirement, Star, requires_services, service_contract

from astrbot.api.event import MessageChain, filter
from astrbot.api.message_components import Plain

QQ_V2_PLATFORMS = ("qq_official_v2", "qq_official_v2_webhook")
CHAT_SCENES = {
    "GROUP_AT_MESSAGE_CREATE": "group",
    "GROUP_MESSAGE_CREATE": "group",
    "C2C_MESSAGE_CREATE": "c2c",
    "AT_MESSAGE_CREATE": "channel",
    "MESSAGE_CREATE": "channel",
    "DIRECT_MESSAGE_CREATE": "dm",
}
MARKDOWN_DENIED = {304036, 40034127, 305007, 40034029}


class QQV2Platform(filter.CustomFilter):
    """Admit only the two QQ V2 platform types."""

    def filter(self, event, cfg):
        getter = getattr(event, "get_platform_name", None)
        return callable(getter) and getter() in QQ_V2_PLATFORMS


def menu_argument(event):
    """Return the v2menu argument, or None when the message is another command."""
    getter = getattr(event, "get_message_str", None)
    if not callable(getter):
        return None
    text = getter()
    if type(text) is not str:
        return None
    message = re.sub(r"\s+", " ", text.strip())
    if message == "v2menu":
        return ""
    if message.startswith("v2menu "):
        return message[len("v2menu "):]
    return None


def keyboard_query(query):
    return query == "kb" or query.startswith("kb ")


class TextMenu(filter.CustomFilter):
    """Match plain and Markdown v2menu queries on the two QQ V2 platforms."""

    def filter(self, event, cfg):
        if not getattr(event, "is_at_or_wake_command", False):
            return False
        if not QQV2Platform().filter(event, cfg):
            return False
        query = menu_argument(event)
        return type(query) is str and not keyboard_query(query)



class KeyboardMenu(filter.CustomFilter):
    """Match v2menu kb queries on the two QQ V2 platforms."""

    def filter(self, event, cfg):
        if not getattr(event, "is_at_or_wake_command", False):
            return False
        if not QQV2Platform().filter(event, cfg):
            return False
        query = menu_argument(event)
        return type(query) is str and keyboard_query(query)

def chat_scene(event):
    """Read the QQ scene from the event payload. Unknown events return None."""
    payload = getattr(getattr(event, "message_obj", None), "raw_message", None)
    if not isinstance(payload, dict):
        payload = getattr(event, "raw_data", None)
    if not isinstance(payload, dict):
        return None
    return CHAT_SCENES.get(payload.get("t"))


def markdown_rejected(exc):
    return getattr(exc, "phase", None) == "rejected" and getattr(exc, "business_code", None) in MARKDOWN_DENIED
PROVIDER = "astrhub/astrbot_plugin_qq_official_v2adapter"
NAME = "astrbot_plugin_qq_official_v2extensions"
OWNER_SERVICE = "extension-owner"
KEYBOARD_SEND_TIMEOUT = 30


@service_contract(OWNER_SERVICE)
class ExtensionOwner(Protocol):
    """Accept one provider binding challenge for this extension."""

    async def accept_binding(self, challenge: str, token: str) -> bool:
        """Retain the owner token only when the challenge matches this load."""
        ...


@requires_services([
    ServiceRequirement("extension", PROVIDER, "qq-extension"),
    ServiceRequirement("events", PROVIDER, "qq-events"),
])
class QQV2Extensions(Star):
    def __init__(self, context: Context):
        super().__init__(context)
        self._challenge = None
        self._token = None

    async def initialize(self):
        """Publish the binding acceptor and wait for the provider services."""
        self.context.service.provide((ExtensionOwner, self))
        self.context.service.attach(self)

    async def on_services_ready(self):
        """Bind this load. A failed bind leaves the owner token empty."""
        self._token = None
        meta = self.context.get_registered_star(NAME)
        if meta is None or meta.star_cls is not self:
            return
        self._challenge = secrets.token_urlsafe(32)
        try:
            if not await self.events.bind(meta.plugin_id, OWNER_SERVICE, self._challenge):
                self._token = None
        finally:
            self._challenge = None

    async def accept_binding(self, challenge, token):
        """Accept the in-flight challenge once and keep the token private."""
        if (type(challenge) is not str or challenge != self._challenge or type(token) is not str
                or not token):
            return False
        self._challenge = None
        self._token = token
        return True

    async def command_catalog(self, ref, scene, unified_msg_origin=None):
        """Read the catalog with this load's owner token. The ref and token are not stored."""
        if type(self._token) is not str or type(ref) is not dict:
            raise RuntimeError("QQ extension service is not bound")
        owned = {**ref, "owner_token": self._token}
        options = {}
        if unified_msg_origin is not None:
            options["unified_msg_origin"] = unified_msg_origin
        return await self.extension.command_catalog(owned, scene, options)

    @filter.custom_filter(TextMenu)
    async def text_menu(self, event):
        """浏览 QQ V2 指令分类、搜索和参数帮助。"""
        if not TextMenu().filter(event, None):
            return
        scene = chat_scene(event)
        if scene is None:
            raise RuntimeError("QQ menu scene is unavailable")
        query = menu_argument(event)
        page = await self._menu_page(event, scene, query, plain=False)
        try:
            await event.send(MessageChain([Plain(page["text"])]).use_markdown(page["markdown"]))
        except Exception as exc:
            if page["markdown"] is not True or not markdown_rejected(exc):
                raise
            plain = await self._menu_page(event, scene, query, plain=True)
            await event.send(MessageChain([Plain(
                "键盘/Markdown被明确拒绝或不可用，改用纯文本帮助。\n" + plain["text"])]).use_markdown(False))

    async def _menu_page(self, event, scene, query, *, plain):
        """Call menu_page with this load's token. A missing binding does not render locally."""
        ref = event.get_extra("qq_v2_ref") if hasattr(event, "get_extra") else None
        if type(self._token) is not str or type(ref) is not dict or self.extension is None:
            raise RuntimeError("QQ extension service is not bound")
        options = {}
        origin = getattr(event, "unified_msg_origin", None)
        if type(origin) is str and origin:
            options["unified_msg_origin"] = origin
        if plain:
            options["plain"] = True
        page = await self.extension.menu_page({**ref, "owner_token": self._token}, scene, query, options)
        if type(page) is not dict or type(page.get("text")) is not str or type(page.get("markdown")) is not bool:
            raise RuntimeError("QQ menu page is unavailable")
        return page

    @filter.custom_filter(KeyboardMenu, priority=100)
    async def keyboard_menu(self, event):
        """发送 QQ V2 的 kb 菜单键盘。"""
        if not KeyboardMenu().filter(event, None):
            return
        scene = chat_scene(event)
        query = menu_argument(event)
        ref = event.get_extra("qq_v2_reply_ref") if hasattr(event, "get_extra") else None
        if (scene is None or type(query) is not str or type(self._token) is not str
                or type(ref) is not dict or self.extension is None):
            return
        event.stop_event()
        event.should_call_llm(False)
        owned_ref = {**ref, "owner_token": self._token}
        options = {}
        origin = getattr(event, "unified_msg_origin", None)
        if type(origin) is str and origin:
            options["unified_msg_origin"] = origin
        task = asyncio.create_task(
            self.extension.send_menu_keyboard(owned_ref, scene, query, options))
        done, _pending = await asyncio.wait({task}, timeout=KEYBOARD_SEND_TIMEOUT)
        if task not in done:
            task.cancel()

            def consume(completed):
                if not completed.cancelled():
                    completed.exception()

            task.add_done_callback(consume)
            raise RuntimeError("QQ menu keyboard timed out") from None
        result = task.result()
        if type(result) is not dict or result.get("sent") is not True:
            raise RuntimeError("QQ menu keyboard was not sent")

    async def on_services_lost(self):
        """Drop the owner token when either provider service disappears."""
        self._challenge = None
        self._token = None

    async def terminate(self):
        """Drop the owner token when this plugin unloads."""
        self._challenge = None
        self._token = None
