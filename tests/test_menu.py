"""v2menu text stays on the two QQ V2 platforms and does not render without the provider."""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from main import QQV2Extensions, QQV2Platform, TextMenu, keyboard_query


def event(platform="qq_official_v2", kind="GROUP_AT_MESSAGE_CREATE", ref=None, text="v2menu system", wake=True):
    item = SimpleNamespace(
        get_platform_name=lambda: platform,
        get_extra=lambda key: ref,
        get_message_str=lambda: text,
        is_at_or_wake_command=wake,
        message_obj=SimpleNamespace(raw_message={"t": kind}),
        unified_msg_origin="p:GroupMessage:group-one",
        sent=[],
    )

    async def send(message):
        item.sent.append(message)

    item.send = send
    return item


def plugin(token="token", service=None):
    owner = object.__new__(QQV2Extensions)
    owner._token = token
    owner.extension = service
    return owner


class Service:
    def __init__(self, result=None, error=None):
        self.calls = []
        self.result = {"text": "帮助", "markdown": False} if result is None else result
        self.error = error

    async def menu_page(self, ref, scene, query, options):
        self.calls.append((ref, scene, query, options))
        if self.error is not None:
            raise self.error
        return self.result


def test_platform_filter_admits_only_qq_v2():
    assert QQV2Platform().filter(event(), {}) is True
    assert QQV2Platform().filter(event("qq_official_v2_webhook"), {}) is True
    assert QQV2Platform().filter(event("aiocqhttp"), {}) is False
    assert QQV2Platform().filter(SimpleNamespace(), {}) is False
    menu = TextMenu()
    assert menu.filter(event(text="v2menu"), {}) is True
    assert menu.filter(event(text="v2menu md system"), {}) is True
    assert menu.filter(event(text="v2menu system"), {}) is True
    assert menu.filter(event(text="v2menu kb"), {}) is False
    assert menu.filter(event(text="v2menu kb home 0"), {}) is False
    assert menu.filter(event(text="v2menu kbhome"), {}) is True
    assert keyboard_query("kbhome") is False
    assert menu.filter(event("aiocqhttp", text="v2menu system"), {}) is False
    assert menu.filter(event(text="v2menu system", wake=False), {}) is False
    assert not hasattr(QQV2Extensions, "menu")


def test_plugin_source_does_not_import_the_provider():
    source = Path(__file__).parents[1].joinpath("main.py").read_text()
    tree = ast.parse(source)
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
    assert all(name != "v2" and not name.startswith("v2.") for name in imports)
    assert all("qq_official_v2adapter" not in name for name in imports)
    assert all(not name.startswith("astrbot.core.message") for name in imports)
    assert "owner.instances" not in source and "V2Client" not in source and "._state" not in source
    assert "is_admin" not in source


async def test_other_platforms_keyboard_and_missing_bindings_do_not_call_the_service():
    service = Service()
    owner = plugin(service=service)
    assert await owner.text_menu(event("aiocqhttp", ref={"platform_id": "p"})) is None
    assert await owner.text_menu(event(ref={"platform_id": "p"}, text="v2menu kb home 0")) is None
    assert await owner.text_menu(event(ref={"platform_id": "p"}, wake=False)) is None
    assert service.calls == []
    owner._token = None
    with pytest.raises(RuntimeError, match="not bound"):
        await owner.text_menu(event(ref={"platform_id": "p"}))
    owner._token = "token"
    owner.extension = None
    with pytest.raises(RuntimeError, match="not bound"):
        await owner.text_menu(event(ref={"platform_id": "p"}))
    owner.extension = service
    with pytest.raises(RuntimeError, match="not bound"):
        await owner.text_menu(event(ref=None))
    with pytest.raises(RuntimeError, match="scene"):
        await owner.text_menu(event(kind="READY", ref={"platform_id": "p"}))
    assert service.calls == []


async def test_stale_service_errors_are_not_replaced_locally():
    class Stale(Exception):
        code = "stale_generation"

    service = Service(error=Stale("previous"))
    owner = plugin(service=service)
    ref = {"platform_id": "p", "generation": "previous"}
    with pytest.raises(Stale):
        await owner.text_menu(event(ref=ref))
    called, scene, query, options = service.calls[0]
    assert called == {**ref, "owner_token": "token"} and "owner_token" not in ref
    assert scene == "group" and query == "system"
    assert options == {"unified_msg_origin": "p:GroupMessage:group-one"}
    assert "admin" not in options and "plain" not in options
    assert len(service.calls) == 1


async def test_menu_sends_service_text_and_retries_plain_after_markdown_refusal():
    class Denied(Exception):
        phase = "rejected"
        business_code = 304036

    service = Service(result={"text": "目录", "markdown": True})
    owner = plugin(service=service)
    item = event(ref={"platform_id": "p", "generation": "current"}, text="v2menu md system")

    async def send(message):
        item.sent.append(message)
        if len(item.sent) == 1:
            raise Denied()

    item.send = send
    await owner.text_menu(item)
    assert [call[2] for call in service.calls] == ["md system", "md system"]
    assert [call[3].get("plain", False) for call in service.calls] == [False, True]
    assert "admin" not in service.calls[0][3] and "admin" not in service.calls[1][3]
    assert len(item.sent) == 2
    assert item.sent[1].use_markdown_ is False
    assert item.sent[1].chain[0].text.startswith("键盘/Markdown被明确拒绝或不可用")
