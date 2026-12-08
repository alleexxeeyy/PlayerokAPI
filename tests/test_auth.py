import asyncio
import base64
import json
from email.utils import formatdate

import pytest

from playerokapi import _gql, _http
from playerokapi.client import Client
from playerokapi.dispatcher import source as source_mod
from playerokapi.dispatcher.source import EventSource
from playerokapi.errors import GraphQLError

from conftest import FakeResponse

WALL = 1_800_000_000.0


def jwt(**claims):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'HS256'})}.{enc(claims)}.sig"


def access(ttl, n=0):
    return jwt(type="access", sid="s1", rev=1, iat=int(WALL) + n, exp=int(WALL) + ttl, n=n)


def refresh_tok(n=0):
    return jwt(sid="s1", rev=1, iat=int(WALL) + n, exp=int(WALL) + 31536000, n=n)


def n_of(token):
    return _http.jwt_claims(token).get("n")


VIEWER_OK = {"data": {"viewer": {"id": "me", "username": "seller"}}}
VIEWER_NULL = {"data": {"viewer": None}}
UNAUTH = {"errors": [{"message": "Unauthorized", "extensions": {"code": "UNAUTHENTICATED"}}], "data": None}


def refreshed(n, ttl=900, skew=0):
    server_now = WALL + skew
    return FakeResponse(204, headers={
        "set-cookie": [
            f"access={access(ttl + int(skew), n)}; Max-Age={ttl}; Domain=.playerok.com; Path=/; HttpOnly",
            f"refresh={refresh_tok(n)}; Max-Age=31535051; Domain=.playerok.com; Path=/; HttpOnly",
            f"token={refresh_tok(n)}; Max-Age=31535051; Domain=.playerok.com; Path=/; HttpOnly",
            "__ddg8_=zzz; Domain=.playerok.com; Path=/",
        ],
        "Date": formatdate(server_now, usegmt=True),
        "X-Auth-Access-Expires-At": str(int(server_now + ttl)),
    }, url=_http.REFRESH_URL)


def cookie_dict(call):
    return dict(c.split("=", 1) for c in call["headers"]["cookie"].split("; ") if "=" in c)


class Router:
    def __init__(self, graphql=None, refresh=None, delay=0):
        self.graphql = graphql or (lambda cookies: FakeResponse(json=VIEWER_OK))
        self.refresh = refresh or (lambda n: refreshed(n))
        self.delay = delay
        self.calls = []

    def kind(self, call):
        return "refresh" if call["url"] == _http.REFRESH_URL else "graphql"

    def count(self, kind):
        return len([c for c in self.calls if self.kind(c) == kind])

    def kinds(self):
        return [self.kind(c) for c in self.calls]


class RoutedSession:
    def __init__(self, router):
        self.router = router

    async def request(self, method, url, **kwargs):
        call = {"method": method, "url": url, **kwargs}
        self.router.calls.append(call)
        if url == _http.REFRESH_URL:
            if self.router.delay:
                await asyncio.sleep(self.router.delay)
            return self.router.refresh(self.router.count("refresh"))
        return self.router.graphql(cookie_dict(call))

    async def close(self):
        pass


@pytest.fixture
def wall(monkeypatch):
    now = {"t": WALL}
    monkeypatch.setattr(_http, "_wall", lambda: now["t"])
    return now


@pytest.fixture
def routed(monkeypatch, clock, wall):
    def install(router):
        monkeypatch.setattr(_http.Transport, "_new_session", lambda self: RoutedSession(router))
        return router
    return install


def make(cookies, **kw):
    return _http.Transport(cookies=dict(cookies), user_agent="UA/1.0", **kw)


def test_set_cookie_parse():
    resp = FakeResponse(200, headers={"set-cookie": [
        "access=AAA; Max-Age=855; Path=/",
        "token=; Path=/",
        "refresh=RRR; Expires=Thu, 01 Jan 1970 00:00:00 -0000; Path=/",
        "__ddg8_=zzz; Path=/",
    ]})
    assert _http.auth_set_cookies(resp) == {"access": "AAA", "token": None, "refresh": None}


async def test_proactive_refresh_before_request(routed):
    router = routed(Router())
    updates = []
    t = make({"token": refresh_tok(), "refresh": refresh_tok(), "access": access(30), "__ddg1_": "d"}, on_cookies_update=updates.append)
    data = await _gql.execute(t, "viewer")
    assert data["viewer"]["id"] == "me"
    assert router.kinds() == ["refresh", "graphql"]
    assert n_of(cookie_dict(router.calls[1])["access"]) == 1
    assert t.cookies["__ddg1_"] == "d" and "__ddg8_" not in t.cookies
    assert len(updates) == 1 and n_of(updates[0]["access"]) == 1
    await _gql.execute(t, "viewer")
    assert router.count("refresh") == 1


async def test_async_callback(routed):
    routed(Router())
    got = []

    async def on_update(cookies):
        await asyncio.sleep(0)
        got.append(cookies)

    t = make({"refresh": refresh_tok(), "access": access(30)}, on_cookies_update=on_update)
    await _gql.execute(t, "viewer")
    assert len(got) == 1


async def test_reactive_viewer_null(routed):
    router = routed(Router(graphql=lambda c: FakeResponse(json=VIEWER_OK if n_of(c.get("access")) == 1 else VIEWER_NULL)))
    t = make({"token": refresh_tok(), "refresh": refresh_tok(), "access": access(600)})
    data = await _gql.execute(t, "viewer")
    assert router.kinds() == ["graphql", "refresh", "graphql"]
    assert data["viewer"] is not None


async def test_reactive_unauthenticated_code(routed):
    router = routed(Router(graphql=lambda c: FakeResponse(json={"data": {"chats": {"edges": []}}} if n_of(c.get("access")) == 1 else UNAUTH)))
    t = make({"token": refresh_tok(), "refresh": refresh_tok(), "access": access(600)})
    data = await _gql.execute(t, "userChats", {"pagination": {"first": 1}})
    assert data == {"chats": {"edges": []}} and router.count("refresh") == 1


async def test_no_storm_when_refresh_does_not_help(routed):
    router = routed(Router(graphql=lambda c: FakeResponse(json=UNAUTH)))
    t = make({"token": refresh_tok(), "refresh": refresh_tok(), "access": access(600)})
    for _ in range(4):
        with pytest.raises(GraphQLError):
            await _gql.execute(t, "userChats", {})
    assert router.count("refresh") == 1


async def test_legacy_token(routed):
    legacy = jwt(role="USER", sid="old", rev=1, iat=1, exp=int(WALL) + 1000)
    ended = []
    router = routed(Router(
        graphql=lambda c: FakeResponse(json=VIEWER_NULL),
        refresh=lambda n: FakeResponse(401, json={"message": "Unauthorized"}, headers={"X-Auth-Refresh": "skip"}, url=_http.REFRESH_URL)
    ))
    t = make({"token": legacy}, on_session_ended=lambda: ended.append(1))
    assert (await _gql.execute(t, "viewer")) == {"viewer": None}
    assert router.kinds() == ["graphql", "refresh"] # skip — запрос не повторяем
    assert cookie_dict(router.calls[1])["refresh"] == legacy
    assert not ended
    await _gql.execute(t, "viewer")
    assert router.count("refresh") == 1


async def test_session_ended(routed, wall):
    ended = []
    router = routed(Router(
        graphql=lambda c: FakeResponse(json=UNAUTH),
        refresh=lambda n: FakeResponse(401, json={"message": "Unauthorized"}, url=_http.REFRESH_URL)
    ))

    async def on_end():
        ended.append(1)

    t = make({"token": refresh_tok(), "refresh": refresh_tok(), "access": access(600)}, on_session_ended=on_end)
    for _ in range(3):
        with pytest.raises(GraphQLError):
            await _gql.execute(t, "userChats", {})
    assert ended == [1]
    assert router.count("refresh") == 2 # переспросили один раз, прежде чем решить
    wall["t"] += _http.SESSION_ENDED_BLOCK + 1
    with pytest.raises(GraphQLError):
        await _gql.execute(t, "userChats", {})
    assert router.count("refresh") == 4


async def test_concurrent_single_refresh(routed):
    router = routed(Router(delay=0.05))
    t = make({"token": refresh_tok(), "refresh": refresh_tok(), "access": access(10)}, max_concurrent_requests=4)
    results = await asyncio.gather(*[_gql.execute(t, "viewer") for _ in range(6)])
    assert router.count("refresh") == 1
    assert all(r["viewer"] for r in results)


async def test_clock_skew(routed, wall):
    router = routed(Router(refresh=lambda n: refreshed(n, ttl=900, skew=3600)))
    t = make({"refresh": refresh_tok(), "access": access(10)})
    await _gql.execute(t, "viewer")
    assert 880 < t._access_expires_at - WALL <= 900
    await _gql.execute(t, "viewer")
    assert router.count("refresh") == 1


async def test_upload_retried_after_refresh(routed, monkeypatch):
    router = routed(Router(graphql=lambda c: FakeResponse(json={"data": {"x": 1}} if n_of(c.get("access")) == 1 else UNAUTH)))
    monkeypatch.setitem(_gql.QUERIES, "testUpload", "mutation testUpload($file: Upload!) { x }")
    t = make({"refresh": refresh_tok(), "access": access(600)})
    data = await _gql.upload(t, "testUpload", {"file": None}, {"variables.file": ("a.png", "image/png", b"123")})
    assert data == {"x": 1} and router.count("refresh") == 1 and router.count("graphql") == 2


async def test_iat_guard(routed):
    routed(Router())
    t = make({"token": refresh_tok(2), "refresh": refresh_tok(2)})
    newer = t.cookies["token"]
    old = jwt(sid="s1", rev=1, iat=int(WALL) - 3600, exp=int(WALL) + 1000)
    t._absorb_cookies(FakeResponse(200, headers={"set-cookie": [f"token={old}; Path=/"]}))
    assert t.cookies["token"] == newer


def test_client_accepts_refresh_only_cookies():
    client = Client(cookies=f"refresh={refresh_tok()}; __ddg1_=d")
    assert client.cookies["refresh"]
    with pytest.raises(TypeError):
        Client(cookies="__ddg1_=d")


async def test_client_passes_callbacks(routed):
    routed(Router())
    got = []
    client = Client(cookies={"refresh": refresh_tok(), "access": access(10)}, on_cookies_update=got.append)
    assert await client.ensure_fresh_access() is True
    assert len(got) == 1 and client.cookies["access"] == got[0]["access"]
    assert await client.refresh_session() == "failed" # только что продлили — без шквала запросов


def test_jar_cleanup():
    from curl_cffi import AsyncSession
    session = AsyncSession()
    for name in ("token", "access", "refresh", "__ddg8_"):
        session.cookies.set(name, "jar", domain=".playerok.com")
    _http._drop_jar_auth_cookies(session)
    assert sorted(c.name for c in session.cookies.jar) == ["__ddg8_"]


async def test_ws_connect_uses_fresh_cookies(monkeypatch, routed):
    routed(Router())
    client = Client(cookies={"token": refresh_tok(), "refresh": refresh_tok(), "access": access(10)})
    seen = {}

    class FakeWsSession:
        def __init__(self, **kw):
            pass

        async def ws_connect(self, url, headers=None, timeout=None):
            seen["cookie"] = headers["cookie"]
            return object()

    monkeypatch.setattr(source_mod, "AsyncSession", FakeWsSession)
    src = EventSource(client, True, False)
    await src._connect()
    assert n_of(dict(c.split("=", 1) for c in seen["cookie"].split("; "))["access"]) == 1


async def test_update_cookies_takes_newer_tokens_without_echo():
    notified = []
    client = Client(cookies=f"access={access(900, 0)}; refresh={refresh_tok(0)}; token={refresh_tok(0)}; __ddg1_=d",
                    on_cookies_update=notified.append)
    newer = {"access": access(900, 5), "refresh": refresh_tok(5), "token": refresh_tok(5), "__ddg9_": "x"}
    assert client.update_cookies(newer) is True
    assert n_of(client.cookies["access"]) == 5 and n_of(client.cookies["refresh"]) == 5
    assert client.cookies["__ddg1_"] == "d" and "__ddg9_" not in client.cookies
    assert client._transport._access_expires_at == int(WALL) + 900
    transport = client._transport
    assert transport._notified_version == transport._cookies_version
    transport._bind_loop()
    await transport._notify_cookies_update()
    assert notified == []


def test_update_cookies_ignores_older_and_same_tokens():
    client = Client(cookies=f"access={access(900, 5)}; refresh={refresh_tok(5)}")
    assert client.update_cookies({"access": access(900, 1), "refresh": refresh_tok(1)}) is False
    assert n_of(client.cookies["access"]) == 5
    assert client.update_cookies(f"access={access(900, 5)}; refresh={refresh_tok(5)}") is False
    assert client.update_cookies({"access": "", "foo": "bar"}) is False


async def test_update_cookies_unblocks_refresh_after_session_ended():
    client = Client(cookies=f"refresh={refresh_tok(0)}")
    client._transport._refresh_blocked_until = float("inf")
    assert client.update_cookies({"refresh": refresh_tok(3)})
    assert client._transport._refresh_blocked_until == 0.0


def test_update_cookies_from_threads_is_consistent():
    import threading
    client = Client(cookies=f"access={access(900, 0)}; refresh={refresh_tok(0)}")

    def worker(n):
        client.update_cookies({"access": access(900, n), "refresh": refresh_tok(n)})

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(1, 40)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert n_of(client.cookies["access"]) == 39 and n_of(client.cookies["refresh"]) == 39
