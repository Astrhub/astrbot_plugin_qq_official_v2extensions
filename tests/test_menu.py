"""v2menu text stays on the two QQ V2 platforms and does not render without the provider."""

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrbot_plugin_qq_official_v2extensions.main import (
    QQV2Extensions, QQV2Platform, TextMenu, KeyboardMenu, keyboard_query,
)


def event(platform="qq_official_v2", kind="GROUP_AT_MESSAGE_CREATE", ref=None, text="v2menu system", wake=True, reply_ref=None):
    extras = {}
    if ref is not None:
        extras["qq_v2_ref"] = ref
    if reply_ref is not None:
        extras["qq_v2_reply_ref"] = reply_ref
    item = SimpleNamespace(
        get_platform_name=lambda: platform,
        get_extra=lambda key: extras.get(key),
        get_message_str=lambda: text,
        is_at_or_wake_command=wake,
        message_obj=SimpleNamespace(raw_message={"t": kind}),
        unified_msg_origin="p:GroupMessage:group-one",
        sent=[],
        stopped=False,
        call_llm=True,
    )

    async def send(message):
        item.sent.append(message)

    def stop_event():
        item.stopped = True

    def should_call_llm(call):
        item.call_llm = call

    item.send = send
    item.stop_event = stop_event
    item.should_call_llm = should_call_llm
    return item

def plugin(token="token", service=None):
    owner = object.__new__(QQV2Extensions)
    owner._token = token
    owner.extension = service
    return owner


class Service:
    def __init__(self, result=None, error=None, keyboard_result=None, keyboard_error=None):
        self.calls = []
        self.keyboard_calls = []
        self.result = {"text": "帮助", "markdown": False} if result is None else result
        self.error = error
        self.keyboard_result = {"sent": True} if keyboard_result is None else keyboard_result
        self.keyboard_error = keyboard_error

    async def menu_page(self, ref, scene, query, options):
        self.calls.append((ref, scene, query, options))
        if self.error is not None:
            raise self.error
        return self.result

    async def send_menu_keyboard(self, ref, scene, query, options):
        self.keyboard_calls.append((ref, scene, query, options))
        if self.keyboard_error is not None:
            raise self.keyboard_error
        return self.keyboard_result

def test_platform_filter_admits_only_qq_v2():
    assert QQV2Platform().filter(event(), {}) is True
    assert QQV2Platform().filter(event("qq_official_v2_webhook"), {}) is True
    assert QQV2Platform().filter(event("aiocqhttp"), {}) is False
    assert QQV2Platform().filter(SimpleNamespace(), {}) is False
    menu = TextMenu()
    keyboard = KeyboardMenu()
    assert menu.filter(event(text="v2menu"), {}) is True
    assert menu.filter(event(text="v2menu md system"), {}) is True
    assert menu.filter(event(text="v2menu system"), {}) is True
    assert menu.filter(event(text="v2menu kb"), {}) is False
    assert menu.filter(event(text="v2menu kb home 0"), {}) is False
    assert menu.filter(event(text="v2menu kbhome"), {}) is True
    assert keyboard.filter(event(text="v2menu kb"), {}) is True
    assert keyboard.filter(event(text="v2menu kb home 0"), {}) is True
    assert keyboard.filter(event("qq_official_v2_webhook", text="v2menu kb"), {}) is True
    assert keyboard.filter(event(text="v2menu kbhome"), {}) is False
    assert keyboard.filter(event(text="v2menu"), {}) is False
    assert keyboard.filter(event(text="v2menu md system"), {}) is False
    assert keyboard.filter(event("aiocqhttp", text="v2menu kb"), {}) is False
    assert keyboard.filter(event(text="v2menu kb", wake=False), {}) is False
    assert keyboard.filter(event(text="help kb"), {}) is False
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
    unbound = event(ref={"platform_id": "p"})
    assert await owner.text_menu(unbound) is None
    assert unbound.stopped is False and unbound.call_llm is True
    owner._token = "token"
    owner.extension = None
    missing_service = event(ref={"platform_id": "p"})
    assert await owner.text_menu(missing_service) is None
    assert missing_service.stopped is False and missing_service.call_llm is True
    owner.extension = service
    missing_ref = event(ref=None)
    assert await owner.text_menu(missing_ref) is None
    assert missing_ref.stopped is False and missing_ref.call_llm is True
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


async def test_keyboard_menu_uses_reply_ref_copy_and_stops_the_event():
    service = Service()
    owner = plugin(service=service)
    reply = {"platform_id": "p", "generation": "current"}
    item = event(ref={"platform_id": "p"}, reply_ref=reply, text="v2menu kb home 0")
    await owner.keyboard_menu(item)
    assert len(service.keyboard_calls) == 1
    called, scene, query, options = service.keyboard_calls[0]
    assert called == {**reply, "owner_token": "token"} and "owner_token" not in reply
    assert item.get_extra("qq_v2_reply_ref") is reply
    assert item.get_extra("qq_v2_ref") == {"platform_id": "p"}
    assert scene == "group" and query == "kb home 0"
    assert options == {"unified_msg_origin": "p:GroupMessage:group-one"}
    assert service.calls == [] and item.sent == []
    assert item.stopped is True and item.call_llm is False


async def test_keyboard_menu_returns_without_binding_or_reply_ref():
    service = Service()
    owner = plugin(token=None, service=service)
    unbound = event(reply_ref={"platform_id": "p"}, text="v2menu kb")
    await owner.keyboard_menu(unbound)
    owner._token = "token"
    owner.extension = None
    missing_service = event(reply_ref={"platform_id": "p"}, text="v2menu kb")
    await owner.keyboard_menu(missing_service)
    owner.extension = service
    missing_reply = event(ref={"platform_id": "p"}, text="v2menu kb")
    await owner.keyboard_menu(missing_reply)
    bad_scene = event(kind="READY", reply_ref={"platform_id": "p"}, text="v2menu kb")
    await owner.keyboard_menu(bad_scene)
    wrong_platform = event("aiocqhttp", reply_ref={"platform_id": "p"}, text="v2menu kb")
    await owner.keyboard_menu(wrong_platform)
    unwoken = event(reply_ref={"platform_id": "p"}, text="v2menu kb", wake=False)
    await owner.keyboard_menu(unwoken)
    assert service.keyboard_calls == []
    assert unbound.stopped is False and unbound.call_llm is True
    assert missing_service.stopped is False and missing_service.call_llm is True
    assert missing_reply.stopped is False and missing_reply.call_llm is True
    assert bad_scene.stopped is False and bad_scene.call_llm is True
    assert wrong_platform.stopped is False and wrong_platform.call_llm is True
    assert unwoken.stopped is False and unwoken.call_llm is True


async def test_keyboard_service_errors_and_invalid_results_are_not_sent_locally():
    class Remote(Exception):
        pass

    service = Service(keyboard_error=Remote("upstream"))
    owner = plugin(service=service)
    reply = {"platform_id": "p"}
    item = event(reply_ref=reply, text="v2menu kb")
    with pytest.raises(Remote, match="upstream"):
        await owner.keyboard_menu(item)
    assert len(service.keyboard_calls) == 1
    assert item.stopped is True and item.call_llm is False and item.sent == []
    assert "owner_token" not in reply

    service.keyboard_error = None
    service.keyboard_result = {"sent": False}
    rejected = event(reply_ref={"platform_id": "p"}, text="v2menu kb")
    with pytest.raises(RuntimeError, match="not sent"):
        await owner.keyboard_menu(rejected)
    assert len(service.keyboard_calls) == 2
    assert rejected.stopped is True and rejected.call_llm is False and rejected.sent == []

    service.keyboard_result = ["sent"]
    invalid = event(reply_ref={"platform_id": "p"}, text="v2menu kb")
    with pytest.raises(RuntimeError, match="not sent"):
        await owner.keyboard_menu(invalid)
    assert len(service.keyboard_calls) == 3
    assert invalid.stopped is True and invalid.call_llm is False and invalid.sent == []
    assert item.sent == [] and service.calls == []


async def test_keyboard_menu_omits_origin_unless_it_is_a_non_empty_string():
    service = Service()
    owner = plugin(service=service)
    missing = event(reply_ref={"platform_id": "p"}, text="v2menu kb")
    del missing.unified_msg_origin
    blank = event(reply_ref={"platform_id": "p"}, text="v2menu kb")
    blank.unified_msg_origin = ""
    absent = event(reply_ref={"platform_id": "p"}, text="v2menu kb")
    absent.unified_msg_origin = None
    await owner.keyboard_menu(missing)
    await owner.keyboard_menu(blank)
    await owner.keyboard_menu(absent)
    assert [call[3] for call in service.keyboard_calls] == [{}, {}, {}]
    assert len(service.keyboard_calls) == 3


async def test_keyboard_service_timeout_is_not_replaced():
    service = Service(keyboard_error=TimeoutError("upstream"))
    owner = plugin(service=service)
    reply = {"platform_id": "p"}
    item = event(reply_ref=reply, text="v2menu kb")
    with pytest.raises(TimeoutError, match="upstream"):
        await owner.keyboard_menu(item)
    assert len(service.keyboard_calls) == 1
    assert item.stopped is True and item.call_llm is False and item.sent == []
    assert "owner_token" not in reply


async def test_keyboard_menu_times_out_without_local_send():
    class Hung(Service):
        async def send_menu_keyboard(self, ref, scene, query, options):
            self.keyboard_calls.append((ref, scene, query, options))
            await asyncio.Event().wait()

    service = Hung()
    owner = plugin(service=service)
    owner.config = {"advanced": {"keyboard_timeout_seconds": 1}}
    reply = {"platform_id": "p"}
    item = event(reply_ref=reply, text="v2menu kb")
    with pytest.raises(RuntimeError, match="timed out"):
        await owner.keyboard_menu(item)
    assert len(service.keyboard_calls) == 1
    assert item.stopped is True and item.call_llm is False and item.sent == []
    assert "owner_token" not in reply


async def test_cancelling_keyboard_handler_cancels_the_inflight_send():
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class Pending(Service):
        async def send_menu_keyboard(self, ref, scene, query, options):
            self.keyboard_calls.append((ref, scene, query, options))
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    service = Pending()
    item = event(reply_ref={"platform_id": "p"}, text="v2menu kb")
    task = asyncio.create_task(plugin(service=service).keyboard_menu(item))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(cancelled.wait(), 1)
    assert item.stopped and not item.call_llm and not item.sent
    assert len(service.keyboard_calls) == 1
