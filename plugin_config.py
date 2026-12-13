"""Read this plugin's AstrBot config. Bad values never add permissions."""

QUERY_TOOLS = (
    "get_group",
    "get_member",
    "list_members",
    "find_known_members",
    "list_mutes",
    "list_blacklist",
    "list_join_requests",
    "list_join_strategies",
    "get_operation_status",
)
WRITE_TOOLS = (
    "mute_members",
    "kick_members",
    "change_blacklist",
    "approve_join_request",
)
PROFILE_READERS = ("group_admin", "everyone")
KEYBOARD_TIMEOUT_DEFAULT = 30
CACHE_SECONDS_DEFAULT = 0
APPROVAL_TTL_DEFAULT = 300


def settings_of(star):
    return ExtensionSettings(getattr(star, "config", None))


class ExtensionSettings:
    """One resolved view of the plugin config. Missing keys use the schema defaults."""

    def __init__(self, config):
        chat = _section(config, "chat")
        tools = _section(config, "group_tools")
        advanced = _section(config, "advanced")
        self.menu_enabled = _bool(chat, "menu_enabled", True)
        self.markdown_allowed = _bool(chat, "markdown_allowed", True)
        self.keyboard_switch = _bool(chat, "keyboard_allowed", True)
        self.keyboard_active = self.menu_enabled and self.markdown_allowed and self.keyboard_switch
        self.tools_enabled = _bool(tools, "enabled", True)
        self.query_tools = _names(tools, "query_tools", QUERY_TOOLS, QUERY_TOOLS)
        self.write_tools = _names(tools, "write_tools", WRITE_TOOLS, ())
        self.profile_readers = _choice(tools, "member_profile_readers", PROFILE_READERS, "group_admin")
        self.keyboard_timeout = _bounded(advanced, "keyboard_timeout_seconds", KEYBOARD_TIMEOUT_DEFAULT, 1, 120)
        self.cache_seconds = _bounded(advanced, "cache_seconds", CACHE_SECONDS_DEFAULT, 0, 3600)
        self.approval_ttl = _bounded(advanced, "approval_ttl_seconds", APPROVAL_TTL_DEFAULT, 30, 3600)

    def allows(self, name):
        if not self.tools_enabled:
            return False
        return name in self.query_tools or name in self.write_tools

    def public_names(self):
        if not self.tools_enabled:
            return set()
        return {f"qq_v2_{name}" for name in self.query_tools | self.write_tools}


def _section(config, key):
    if config is None:
        return {}
    if not isinstance(config, dict):
        return None
    if key not in config:
        return {}
    value = config[key]
    if not isinstance(value, dict):
        return None
    return value


def _bool(section, key, default):
    if section is None:
        return False
    if key not in section:
        return default
    value = section[key]
    if type(value) is not bool:
        return False
    return value


def _choice(section, key, allowed, default):
    if section is None or key not in section:
        return default
    value = section[key]
    if type(value) is not str or value not in allowed:
        return default
    return value


def _names(section, key, allowed, default):
    if section is None:
        return frozenset()
    if key not in section:
        return frozenset(default)
    value = section[key]
    if type(value) is not list:
        return frozenset()
    allowed_names = set(allowed)
    return frozenset(item for item in value if type(item) is str and item in allowed_names)


def _bounded(section, key, default, low, high):
    if section is None or key not in section:
        return default
    value = section[key]
    if type(value) is not int or not low <= value <= high:
        return default
    return value
