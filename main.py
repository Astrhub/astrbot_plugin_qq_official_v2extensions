"""Bind to the QQ V2 provider and read its command catalog.

This plugin does not register v2menu, group tools or control pages.
"""

import secrets
from typing import Protocol

from astrbot.api.star import Context, ServiceRequirement, Star, requires_services, service_contract

PROVIDER = "astrhub/astrbot_plugin_qq_official_v2adapter"
NAME = "astrbot_plugin_qq_official_v2extensions"
OWNER_SERVICE = "extension-owner"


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

    async def on_services_lost(self):
        """Drop the owner token when either provider service disappears."""
        self._challenge = None
        self._token = None

    async def terminate(self):
        """Drop the owner token when this plugin unloads."""
        self._challenge = None
        self._token = None
