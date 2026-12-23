import json
import time
from datetime import datetime, timezone
from email.utils import formatdate
from queue import Queue
from types import SimpleNamespace

import pytest

from playerokapi import _gql, _http
from playerokapi import account as account_mod
from playerokapi import exceptions as legacy_exc
from playerokapi._queries import PERSISTED_QUERIES, QUERIES
from playerokapi.account import Account
from playerokapi.client import Client
from playerokapi.dispatcher import source as source_mod
from playerokapi.dispatcher.source import EventSource
from playerokapi.errors import GraphQLError, HTTPError, UnauthorizedError
from playerokapi.listener import listener as listener_mod

from conftest import FakeResponse, ok


KEY = "plk_test"
VIEWER = {"viewer": {"id": "me", "username": "seller"}}


def rejected():
    return FakeResponse(401, json={"statusCode": 401, "message": "Запрос прокси не выполнен"})


@pytest.fixture
def key_transport(clock):
    return _http.Transport(cookies={}, api_key=KEY)


@pytest.mark.parametrize("raw", [KEY, f"  {KEY}\n", f"Bearer {KEY}", f"bearer  {KEY}"])
def test_clean_api_key(raw):
    assert _http.clean_api_key(raw) == KEY


@pytest.mark.parametrize("raw", ["plk_a b", "plk_a\nb", "plk_ключ"])
def test_bad_api_key(raw):
    with pytest.raises(ValueError):
        Client(api_key=raw)


def test_empty_key_is_not_a_key():
    assert _http.clean_api_key("") is None and _http.clean_api_key("  ") is None
    with pytest.raises(TypeError):
        Client(api_key="")


def test_every_operation_has_text():
    assert set(PERSISTED_QUERIES) <= set(QUERIES)
    for name, text in QUERIES.items():
        assert text.split("(")[0].split("{")[0].split()[1] == name


@pytest.mark.parametrize("operation", ["userChats", "viewer"])
async def test_query_goes_as_full_text_with_key(key_transport, fake_sessions, operation):
    factory = fake_sessions([ok()])
    await _gql.execute(key_transport, operation, {"a": 1})
    call = factory.calls[0]
    assert (call["method"], call["url"]) == ("POST", "https://public-api.playerok.com/v2/graphql")
    assert call["json"] == {"operationName": operation, "query": QUERIES[operation], "variables": {"a": 1}}
    assert call["headers"]["authorization"] == f"Bearer {KEY}"
    assert "cookie" not in call["headers"]


async def test_key_wins_over_cookies(fake_sessions):
    factory = fake_sessions([ok(VIEWER), ok({"user": None})])
    async with Client(cookies="token=t; refresh=r; __ddg1_=d", api_key=KEY) as client:
        assert client.id == "me"
    assert len(factory.calls) == 2 # сессию по кукам не продлеваем
    for call in factory.calls:
        assert call["url"] == _http.KEY_GRAPHQL_URL and "cookie" not in call["headers"]


async def test_cookies_without_key_work_as_before(transport, fake_sessions):
    factory = fake_sessions([ok()])
    await _gql.execute(transport, "userChats")
    call = factory.calls[0]
    assert (call["method"], call["url"]) == ("GET", _http.GRAPHQL_URL)
    assert "authorization" not in call["headers"] and call["headers"]["cookie"]


async def test_key_does_not_leak_to_other_hosts(fake_sessions):
    factory = fake_sessions([FakeResponse(200, "x")])
    await Client(api_key=KEY).download_file("https://i.playerok.com/a.png")
    assert KEY not in json.dumps(factory.calls[0]["headers"])


async def test_upload_with_key(key_transport, fake_sessions, monkeypatch):
    built = []

    class Mime:
        def close(self):
            pass

    monkeypatch.setattr(_http, "_build_mime", lambda form, files: built.append((form, files)) or Mime())
    factory = fake_sessions([rejected(), ok({"x": 1})])
    assert await _gql.upload(key_transport, "createItem", {"input": {}}, {"variables.file": ("a.png", "image/png", b"1")}) == {"x": 1}
    call = factory.calls[0]
    assert call["url"] == _http.KEY_GRAPHQL_URL and "content-type" not in call["headers"]
    assert len(built) == 2


async def test_rejected_key(fake_sessions, clock, monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(_http, "_wall", lambda: now["t"])
    ended = []
    factory = fake_sessions([rejected() for _ in range(5)])
    client = Client(api_key=KEY, on_session_ended=lambda: ended.append(1))
    with pytest.raises(UnauthorizedError):
        await client.refresh()
    assert len(factory.calls) == 2 and ended == [1]
    with pytest.raises(UnauthorizedError):
        await client.refresh()
    assert len(factory.calls) == 3 and ended == [1] # дальше не переспрашиваем и не напоминаем
    now["t"] += _http.SESSION_ENDED_BLOCK
    with pytest.raises(UnauthorizedError):
        await client.refresh()
    assert ended == [1, 1]


async def test_flapping_401_does_not_spam(key_transport, fake_sessions):
    ended = []
    key_transport.on_session_ended = lambda: ended.append(1)
    fake_sessions([rejected(), rejected(), ok(VIEWER), rejected(), rejected(), ok(VIEWER)])
    for _ in range(2):
        with pytest.raises(UnauthorizedError):
            await _gql.execute(key_transport, "viewer")
        await _gql.execute(key_transport, "viewer")
    assert ended == [1]


async def test_single_401_is_retried(key_transport, fake_sessions):
    ended = []
    key_transport.on_session_ended = lambda: ended.append(1)
    factory = fake_sessions([rejected(), ok({"updateDeal": {}})])
    await _gql.execute(key_transport, "updateDeal", {"input": {}})
    assert len(factory.calls) == 2 and not ended


async def test_other_errors_are_not_about_key(key_transport, fake_sessions):
    ended = []
    key_transport.on_session_ended = lambda: ended.append(1)
    fake_sessions([
        FakeResponse(403, json={"statusCode": 403, "message": "Forbidden"}),
        FakeResponse(json={"errors": [{"message": "нет", "extensions": {"code": "UNAUTHENTICATED"}}], "data": None}),
    ])
    with pytest.raises(HTTPError) as e:
        await _gql.execute(key_transport, "viewer")
    assert e.value.status_code == 403
    with pytest.raises(GraphQLError):
        await _gql.execute(key_transport, "viewer")
    assert not ended


@pytest.mark.parametrize("kwargs, url, cookie", [
    ({"api_key": KEY}, _http.KEY_WS_URL, None),
    ({"api_key": KEY, "cookies": "token=t"}, _http.KEY_WS_URL, None),
    ({"cookies": "token=t"}, _http.WS_URL, "token=t"),
])
async def test_ws_connect(monkeypatch, kwargs, url, cookie):
    seen = {}

    class Session:
        def __init__(self, **_):
            pass

        async def ws_connect(self, url, headers, timeout):
            seen.update(url=url, headers=headers)
            return "ws"

        async def close(self):
            pass

    monkeypatch.setattr(source_mod, "AsyncSession", Session)
    client = Client(**kwargs)
    assert await EventSource(client)._connect() == "ws"
    assert seen["url"] == url and seen["headers"].get("cookie") == cookie
    assert seen["headers"]["sec-websocket-protocol"] == "graphql-transport-ws"
    assert KEY not in json.dumps(seen["headers"])
    payload = client._transport.ws_init_payload()
    assert payload == {"Authorization": f"Bearer {KEY}"} if "api_key" in kwargs else "Authorization" not in payload


class LegacySession:
    def __init__(self, script):
        self.script = script
        self.calls = []

    def get(self, url, **kw):
        return self._add("get", url, kw)

    def post(self, url, **kw):
        return self._add("post", url, kw)

    def _add(self, method, url, kw):
        self.calls.append({"method": method, "url": url, **kw})
        return self.script.pop(0)


@pytest.fixture
def legacy(monkeypatch):
    monkeypatch.setattr(Account, "_refresh_clients", lambda self: None)
    monkeypatch.setattr(account_mod.time, "sleep", lambda s: None)

    def make(script, **kwargs):
        if hasattr(Account, "instance"):
            del Account.instance
        acc = Account(**kwargs)
        session = LegacySession(script)
        acc._Account__curl_session = acc._Account__tls_requests = session
        return acc, session.calls

    yield make
    if hasattr(Account, "instance"):
        del Account.instance


def test_legacy_hash_becomes_full_text(legacy):
    acc, calls = legacy([ok({"chat": None})], api_key=KEY)
    acc.request("get", f"{acc.base_url}/graphql", {"accept": "*/*"}, {
        "operationName": "chat", "variables": json.dumps({"id": "1"}),
        "extensions": json.dumps({"persistedQuery": {"version": 1, "sha256Hash": PERSISTED_QUERIES["chat"]}})
    })
    call = calls[0]
    assert (call["method"], call["url"]) == ("post", _http.KEY_GRAPHQL_URL)
    assert call["json"] == {"operationName": "chat", "query": QUERIES["chat"], "variables": {"id": "1"}}
    assert call["headers"]["authorization"] == f"Bearer {KEY}" and "cookie" not in call["headers"]


def test_legacy_cookies_work_as_before(legacy):
    acc, calls = legacy([ok({"chat": None})], cookies="token=t")
    acc.request("get", f"{acc.base_url}/graphql", {}, {"operationName": "chat", "variables": "{}", "extensions": "{}"})
    call = calls[0]
    assert (call["method"], call["url"]) == ("get", "https://playerok.com/graphql")
    assert call["headers"]["cookie"] == "token=t" and "authorization" not in call["headers"]


def test_legacy_key_stays_on_playerok_api(legacy):
    acc, calls = legacy([FakeResponse(200, "x"), FakeResponse(200, "x")], api_key=KEY)
    acc.request("get", "https://example.com/graphql", {})
    acc.download_file("https://i.playerok.com/a.png")
    assert KEY not in json.dumps([c["headers"] for c in calls])
    assert "cookie" not in calls[0]["headers"]


def test_legacy_upload_with_key(legacy):
    acc, calls = legacy([ok({"uploadChatImageIntoTemporaryStore": {"id": "1"}})], api_key=KEY)
    acc.upload_chat_image_into_temporary_store(b"\x89PNG", "chat")
    assert calls[0]["url"] == _http.KEY_GRAPHQL_URL and calls[0]["files"]
    assert "content-type" not in calls[0]["headers"]


def test_legacy_rejected_key(legacy):
    ended = []
    acc, calls = legacy([rejected() for _ in range(3)], api_key=KEY, on_session_ended=lambda: ended.append(1))
    for _ in range(2):
        with pytest.raises(legacy_exc.UnauthorizedError):
            acc.get()
    assert len(calls) == 3 and ended == [1]
    assert acc.refresh_session() == "not-applicable" and acc.ensure_fresh_access() is False


def test_legacy_recreated_account_does_not_spam(legacy):
    ended = []
    acc, calls = legacy([rejected() for _ in range(6)], api_key=KEY, on_session_ended=lambda: ended.append(1))
    session = acc._Account__curl_session
    for _ in range(3):
        with pytest.raises(legacy_exc.UnauthorizedError):
            acc.get()
        acc = Account(api_key=KEY)
        acc._Account__curl_session = acc._Account__tls_requests = session
    assert ended == [1]
    assert Account(api_key="plk_new")._key_notified_until == 0.0


def test_legacy_upload_is_repeated_once(legacy, tmp_path):
    image = tmp_path / "a.png"
    image.write_bytes(b"\x89PNG")
    acc, calls = legacy([rejected(), ok({"uploadChatImageIntoTemporaryStore": {"id": "1"}})], api_key=KEY)
    acc.upload_chat_image_into_temporary_store(str(image), "chat")
    assert [c["files"]["1"][1] for c in calls] == [b"\x89PNG", b"\x89PNG"]


def test_legacy_update_item_maps_attachments(legacy):
    acc, calls = legacy([ok({"updateItem": {"id": "1"}})], api_key=KEY)
    acc.update_item("1", add_attachments=[b"\x89PNG"])
    assert json.loads(calls[0]["data"]["map"]) == {"1": ["variables.addedAttachments.0"]}


def test_client_exposes_api_key():
    assert Client(api_key=f"Bearer {KEY}").api_key == KEY
    assert Client(token="t").api_key is None


def test_legacy_stream_is_not_repeated(legacy, tmp_path):
    image = tmp_path / "a.png"
    image.write_bytes(b"1")
    acc, calls = legacy([rejected()], api_key=KEY)
    with open(image, "rb") as f, pytest.raises(legacy_exc.UnauthorizedError):
        acc.request("post", f"{acc.base_url}/graphql", {}, {"operations": "{}"}, {"1": ("a.png", f, "image/png")})
    assert len(calls) == 1


def test_legacy_needs_something(legacy):
    for kwargs in ({}, {"api_key": "  "}, {"api_key": "Bearer "}):
        with pytest.raises(TypeError):
            legacy([], **kwargs)


@pytest.mark.parametrize("kwargs, url", [({"api_key": KEY}, _http.KEY_WS_URL), ({"cookies": "token=t"}, _http.WS_URL)])
def test_legacy_ws(legacy, monkeypatch, kwargs, url):
    acc, _ = legacy([], **kwargs)
    sent = {}

    class Stop(BaseException):
        pass

    class WS:
        def __init__(self, **_):
            pass

        def connect(self, url, header, **_):
            sent.update(url=url, header=header)

        def settimeout(self, _):
            pass

        def send(self, data):
            sent["init"] = json.loads(data)
            raise Stop

    monkeypatch.setattr(listener_mod.websocket, "WebSocket", WS)
    monkeypatch.setattr(acc, "get_chats", lambda **_: 1 / 0)
    monkeypatch.setattr(listener_mod.EventListener, "_start_ws_workers", lambda self: None)
    with pytest.raises(Stop):
        next(listener_mod.EventListener(acc).listen_new_messages())
    assert sent["url"] == url
    has_cookie = any(h.startswith("cookie:") for h in sent["header"])
    assert has_cookie is ("cookies" in kwargs)
    assert sent["init"]["payload"].get("Authorization") == (f"Bearer {KEY}" if "api_key" in kwargs else None)


def legacy_message(id, text, ts, user="buyer"):
    created = datetime.fromtimestamp(ts, timezone.utc).isoformat()
    return SimpleNamespace(id=id, text=text, created_at=created, user=SimpleNamespace(id=user), images=None, deal=None, event=None)


@pytest.fixture
def legacy_poll(monkeypatch):
    # steps: что появляется в чате перед каждым опросом — (в истории, последнее в списке чатов)
    def run(history, steps, expected):
        listed = [history[-1]]

        class Stop(BaseException):
            pass

        def sleep(seconds):
            if not steps:
                raise Stop
            messages, last = steps.pop(0)
            history.extend(messages)
            listed[0] = last or history[-1]

        chat = SimpleNamespace(id="c1")

        def get_chats(count=24, **kwargs):
            chat.last_message = listed[0]
            return SimpleNamespace(chats=[chat])

        listener = listener_mod.EventListener(SimpleNamespace(
            id="me", api_key=KEY, get_chats=get_chats,
            get_chat_messages=lambda chat_id, count=24: SimpleNamespace(messages=list(reversed(history)))
        ))
        listener.q = Queue()
        monkeypatch.setattr(listener_mod.time, "sleep", sleep)
        with pytest.raises(Stop):
            next(listener.listen_polled_messages())
        assert type(listener.q.get(timeout=2)).__name__ == "ChatInitializedEvent"
        events = [listener.q.get(timeout=2).message for _ in range(expected)]
        assert listener.q.empty()
        return events
    return run


def test_legacy_listener_polls_messages_with_key(legacy_poll):
    now = time.time()
    events = legacy_poll([legacy_message("1", "старое", now - 300)], [
        ([], None),
        ([legacy_message("2", "раз", now), legacy_message("3", "своё", now + 1, user="me")], None),
        ([], None),
        ([legacy_message("4", "два", now + 2)], None),
        ([], None),
        ([], None),
    ], expected=2)
    assert sorted(m.text for m in events) == ["два", "раз"]


def test_legacy_polling_waits_for_photo_in_lagging_history(legacy_poll):
    now = time.time()
    bare, photo = legacy_message("2", "", now), legacy_message("2", "", now)
    photo.images = ["картинка"]
    events = legacy_poll([legacy_message("1", "старое", now - 300)], [([], bare), ([photo], bare), ([], None)], expected=1)
    assert events[0].images == ["картинка"]


def test_legacy_chat_updated_does_not_repeat_polled_message(monkeypatch):
    listener = listener_mod.EventListener(SimpleNamespace(id="me", api_key=KEY))
    listener.q = Queue()
    message = legacy_message("1", "привет", time.time())
    chat = SimpleNamespace(id="c1", last_message=message)
    monkeypatch.setattr(listener_mod, "chat", lambda raw: chat)
    monkeypatch.setattr(listener_mod, "chat_message", lambda raw: message)
    monkeypatch.setattr(listener, "_subscribe_chat_message_created", lambda chat_id: None)
    listener._emit_polled(chat, [message])
    kinds = [type(listener.q.get(timeout=2)).__name__ for _ in range(2)]
    assert kinds == ["ChatInitializedEvent", "NewMessageEvent"]
    listener.proccess_ws_message(json.dumps({"type": "next", "id": "s", "payload": {"data": {"chatUpdated": {"lastMessage": {}}}}}))
    assert type(listener.q.get(timeout=2)).__name__ == "ChatInitializedEvent" and listener.q.empty()


def test_legacy_poll_keeps_order_and_survives_failed_first_load(monkeypatch):
    now = time.time()
    history = [legacy_message("1", "до запуска", now - 7200 - 300)]
    fails = [1]

    class Stop(BaseException):
        pass

    def get_chats(count=24, **kwargs):
        if fails:
            fails.pop()
            raise ConnectionError
        return SimpleNamespace(chats=[SimpleNamespace(id="c1", last_message=history[-1])])

    steps = [lambda: history.extend(legacy_message(str(i), str(i), now - 7200 + i) for i in range(2, 8)), lambda: None]

    def sleep(seconds):
        if not steps:
            raise Stop
        steps.pop(0)()

    # часы ПК спешат на 2 часа
    listener = listener_mod.EventListener(SimpleNamespace(
        id="me", api_key=KEY, clock_offset=-7200.0, get_chats=get_chats,
        get_chat_messages=lambda chat_id, count=24: SimpleNamespace(messages=list(reversed(history)))
    ))
    listener.q = Queue()
    monkeypatch.setattr(listener_mod.time, "sleep", sleep)
    with pytest.raises(Stop):
        next(listener.listen_polled_messages())
    events = [listener.q.get(timeout=2) for _ in range(7)]
    assert [e.message.text for e in events[1:]] == ["2", "3", "4", "5", "6", "7"] and listener.q.empty()


def test_server_clock_offset():
    offset = _http.server_clock_offset(SimpleNamespace(headers={"Date": formatdate(time.time() + 7200, usegmt=True)}))
    assert abs(offset - 7200) < 2
    assert _http.server_clock_offset(SimpleNamespace(headers={})) is None
    assert _http.server_clock_offset(SimpleNamespace(headers={"Date": "вчера"})) is None
