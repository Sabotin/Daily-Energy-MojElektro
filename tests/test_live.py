"""Merilnik v živo: ukazi live_get, live_set in live_del, povezave na lažni porabim, zaprtja, zavrnitve in zgodovina."""

import asyncio
import hashlib
import json
import math
import time
import types
from unittest.mock import patch

import aiohttp
from aiohttp import WSMsgType, web
import pytest

from homeassistant.core import HomeAssistant

from custom_components.daily_energy_mojelektro import const, live
from custom_components.daily_energy_mojelektro.const import DOMAIN, TOKEN_URL, VERSION

A = "A" * 43
B = "b" * 42 + "_"
D = "D" * 21 + "-" * 22
NEW_TOKEN = {"access_token": "access-2", "refresh_token": "refresh-2", "token_type": "Bearer", "expires_in": 3600}
HOUSE = {"p": "sensor.hisa_moc", "ei": "sensor.hisa_odjem"}
FULL = {
    **HOUSE,
    "eo": "sensor.hisa_oddaja",
    "pa": "sensor.faza_a",
    "pb": "sensor.faza_b",
    "pc": "sensor.faza_c",
    "va": "sensor.napetost_a",
    "vb": "sensor.napetost_b",
    "vc": "sensor.napetost_c",
}
PLUG = {"p": "sensor.vticnica_moc", "ei": "sensor.vticnica_energija"}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(request):
    """Zapisovalnik se mora pripraviti pred hass: test z recorder_mock ga dobi prvi."""
    if "recorder_mock" in request.fixturenames:
        request.getfixturevalue("recorder_mock")
    request.getfixturevalue("enable_custom_integrations")


class FakeLine:
    def __init__(self, token: str, ws: web.WebSocketResponse, headers: dict) -> None:
        self.token = token
        self.ws = ws
        self.headers = headers
        self.frames: list[str] = []
        self.code: int | None = None
        self.done = False

    def json(self) -> list[dict]:
        return [json.loads(f) for f in self.frames if f != "ping"]

    async def send(self, frame) -> None:
        await self.ws.send_str(frame if isinstance(frame, str) else json.dumps(frame))

    async def close(self, code: int) -> None:
        await self.ws.close(code=code, message=b"x")


class FakePorabim:
    """porabim, kot ga vidi povezava: /ha/live/<žeton> odgovori z dogovorjenim statusom ali odpre WebSocket."""

    def __init__(self) -> None:
        self.opens: list[dict] = []
        self.refuse: dict[str, list[int]] = {}
        self.lines: list[FakeLine] = []
        self.base = ""

    def url(self, token: str) -> str:
        return f"{self.base}/ha/live/{token}"

    async def handle(self, request: web.Request) -> web.StreamResponse:
        token = request.match_info["token"]
        self.opens.append({"token": token, "headers": dict(request.headers)})
        if self.refuse.get(token):
            status = self.refuse[token].pop(0)
            return web.Response(status=status, text='{"error":"x"}')
        ws = web.WebSocketResponse(autoping=False)
        await ws.prepare(request)
        line = FakeLine(token, ws, dict(request.headers))
        self.lines.append(line)
        async for msg in ws:
            if msg.type is WSMsgType.TEXT:
                line.frames.append(msg.data)
        line.code = ws.close_code
        line.done = True
        return ws

    def open_lines(self, token: str) -> list[FakeLine]:
        return [line for line in self.lines if line.token == token]


async def until(check, timeout: float = 5) -> None:
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.01)


@pytest.fixture
def waits(monkeypatch):
    """Čakanja pred ponovno povezavo: zapisana, brez čakanja; po 20 obstane (ne vrti se v prazno)."""
    found: list[float] = []

    async def _wait(seconds: float) -> None:
        found.append(seconds)
        if len(found) > 20:
            await asyncio.Event().wait()
        await asyncio.sleep(0)

    monkeypatch.setattr(live, "_wait", _wait)
    return found


@pytest.fixture
async def porabim(socket_enabled, hass, monkeypatch, waits):
    fake = FakePorabim()
    app = web.Application()
    app.router.add_get("/ha/live/{token}", fake.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    fake.base = f"ws://127.0.0.1:{port}"
    monkeypatch.setattr(const, "LIVE_BASE", fake.base)
    session = aiohttp.ClientSession()
    monkeypatch.setattr(live, "_session", lambda hass: session)
    yield fake
    for entry in hass.config_entries.async_entries(DOMAIN):
        await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    await session.close()
    await runner.cleanup()


def _states(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.hisa_moc", "1.5", {"device_class": "power", "unit_of_measurement": "kW"})
    hass.states.async_set("sensor.hisa_odjem", "2345.678", {"device_class": "energy", "unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.hisa_oddaja", "0.012", {"device_class": "energy", "unit_of_measurement": "MWh"})
    for phase, value in (("a", "500"), ("b", "unavailable"), ("c", "-20.5")):
        hass.states.async_set(f"sensor.faza_{phase}", value, {"device_class": "power", "unit_of_measurement": "W"})
    for phase, value in (("a", "231.2"), ("b", "229.9"), ("c", "unknown")):
        hass.states.async_set(f"sensor.napetost_{phase}", value, {"device_class": "voltage", "unit_of_measurement": "V"})
    hass.states.async_set("sensor.vticnica_moc", "12", {"device_class": "power", "unit_of_measurement": "W"})
    hass.states.async_set("sensor.vticnica_energija", "3456", {"device_class": "energy", "unit_of_measurement": "Wh"})
    hass.states.async_set("sensor.temperatura", "21", {"device_class": "temperature", "unit_of_measurement": "°C"})
    hass.states.async_set("light.luc", "on", {"device_class": "power"})


async def _setup(hass: HomeAssistant, entry) -> live.Live:
    _states(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return hass.data[DOMAIN][entry.entry_id].live


async def _ws(hass_ws_client, hass, msg: dict) -> dict:
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(msg)
    return await client.receive_json()


def _set(entry, meter="m1", source="h", sensors=None, **extra) -> dict:
    return {
        "type": f"{DOMAIN}/live_set",
        "entry_id": entry.entry_id,
        "meter": meter,
        "source": source,
        "sensors": HOUSE if sensors is None else sensors,
        **extra,
    }


async def _open(hass, hass_ws_client, entry, porabim, token=A, **kwargs) -> FakeLine:
    msg = await _ws(hass_ws_client, hass, _set(entry, url=porabim.url(token), **kwargs))
    assert msg["success"], msg
    await until(lambda: any(len(line.frames) >= 2 for line in porabim.open_lines(token)))
    return porabim.open_lines(token)[-1]


# --- čiste funkcije ---


@pytest.mark.parametrize(
    ("value", "base"),
    [
        (None, "https://porabim.com"),
        ("http://localhost:8787", "http://localhost:8787"),
        ("http://localhost:8787/", "http://localhost:8787"),
        ("https://dev.example:8443", "https://dev.example:8443"),
        ("ftp://localhost", "https://porabim.com"),
        ("http://localhost/x", "https://porabim.com"),
        ("http://user@localhost", "https://porabim.com"),
        ("http://localhost?x=1", "https://porabim.com"),
        ("", "https://porabim.com"),
    ],
)
def test_porabim_base_from_environment(value, base):
    assert const._porabim(value) == base


def test_live_base_follows_porabim():
    assert const.LIVE_BASE == "wss://porabim.com"


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        (f"wss://porabim.com/ha/live/{A}", True),
        (f"wss://porabim.com/ha/live/{D}", True),
        (f"ws://porabim.com/ha/live/{A}", False),
        (f"https://porabim.com/ha/live/{A}", False),
        (f"wss://evil.example/ha/live/{A}", False),
        (f"wss://porabim.com.evil.example/ha/live/{A}", False),
        (f"wss://porabim.com:444/ha/live/{A}", False),
        (f"wss://porabim.com/ha/live/{A[:42]}", False),
        (f"wss://porabim.com/ha/live/{A}A", False),
        (f"wss://porabim.com/ha/live/{A}\n", False),
        (f"wss://porabim.com/ha/live/{A}?x=1", False),
        (f"wss://porabim.com/api/{A}", False),
        (f"wss://porabim.com/ha/live/{A[:42]}.", False),
        (None, False),
    ],
)
def test_address_guard(url, ok):
    assert live.valid_url(url) is ok


@pytest.mark.parametrize(
    ("source", "ok"),
    [("h", True), ("d7Kq2xZpR4mN", True), ("a" * 24, True), ("a" * 25, False), ("", False), ("d-1", False), ("d\n", False), (5, False)],
)
def test_source_guard(source, ok):
    assert live.valid_source(source) is ok


@pytest.mark.parametrize(
    ("value", "unit", "key", "out"),
    [
        ("1.5", "kW", "p", 1500),
        ("-0.25", "kW", "p", -250),
        ("230.5", "W", "pa", 230.5),
        ("2345.678", "kWh", "ei", 2345678),
        ("0.012", "MWh", "eo", 12000),
        ("3456", "Wh", "ei", 3456),
        ("231.2", "V", "va", 231.2),
        ("unavailable", "W", "p", None),
        ("unknown", "kWh", "ei", None),
        ("abc", "W", "p", None),
        ("nan", "W", "p", None),
        ("inf", "kWh", "ei", None),
        ("5", None, "p", None),
        ("5", "A", "p", None),
        ("5", "kW", "ei", None),
    ],
)
def test_units(value, unit, key, out):
    assert live.number(value, unit, key) == out


@pytest.mark.parametrize(
    ("value", "out"),
    [(1, 1), (60, 60), (900, 900), (15.0, 15), (0, None), (901, None), (1.5, None), (True, None), ("15", None), (None, None), (math.inf, None)],
)
def test_rate(value, out):
    assert live.rate(value) == out


def test_hello_names_counters_by_hash_only():
    sent = live.hello({"p": "sensor.p", "ei": "sensor.kuhinja_energy", "eo": "sensor.out"})
    assert sent == {
        "t": "hello",
        "v": 1,
        "ha": VERSION,
        "has": ["p", "ei", "eo"],
        "ids": {
            "ei": hashlib.sha256(b"sensor.kuhinja_energy").hexdigest()[:8],
            "eo": hashlib.sha256(b"sensor.out").hexdigest()[:8],
        },
    }
    assert "sensor." not in json.dumps(sent["ids"])


def test_pacer_power_at_most_every_rate():
    pacer = live.Pacer(["p", "pa", "ei"], 15)
    assert pacer.due(0, lambda k: True) == ["p", "ei", "pa"]
    pacer.mark("p")
    assert pacer.due(5, lambda k: True) == []
    assert pacer.next_at(lambda k: True) == 15
    pacer.mark("pa")
    assert pacer.due(15, lambda k: True) == ["p", "pa"]
    assert pacer.due(20, lambda k: True) == []
    pacer.mark("p")
    assert pacer.due(29.9, lambda k: True) == []
    assert pacer.due(30, lambda k: True) == ["p"]


@pytest.mark.parametrize("seconds", [1, 60, 900])
def test_pacer_obeys_rate_as_given(seconds):
    pacer = live.Pacer(["p", "ei"], 15)
    pacer.due(0, lambda k: False)
    pacer.set_rate(seconds)
    pacer.due(0, lambda k: False)
    pacer.mark("p")
    assert pacer.due(seconds - 0.01, lambda k: False) == []
    assert pacer.due(seconds, lambda k: False) == ["p"]


def test_pacer_faster_rate_sends_everything_slower_does_not():
    pacer = live.Pacer(["p", "ei", "eo"], 15)
    pacer.due(0, lambda k: True)
    assert pacer.set_rate(60) is False
    assert pacer.due(1, lambda k: True) == []
    assert pacer.set_rate(1) is True
    assert pacer.next_at(lambda k: True) == -math.inf
    assert pacer.due(2, lambda k: True) == ["p", "ei", "eo"]


def test_pacer_counters_at_most_10_at_least_150_seconds():
    pacer = live.Pacer(["p", "ei", "eo"], 15)
    pacer.due(0, lambda k: True)
    pacer.mark("ei")
    assert pacer.due(9, lambda k: True) == []
    assert pacer.next_at(lambda k: True) == 10
    assert pacer.due(10, lambda k: True) == ["ei"]
    # nespremenjen števec gre najmanj vsakih 150 s, dokler je na voljo
    assert pacer.due(149, lambda k: True) == []
    assert pacer.due(150, lambda k: True) == ["eo"]
    assert pacer.due(160, lambda k: True) == ["ei"]
    # nedosegljiv števec brez spremembe ne gre
    assert pacer.due(400, lambda k: False) == []
    assert pacer.next_at(lambda k: False) is None


def test_backoff_doubles_with_jitter_and_resets():
    backoff = live.Backoff(5, 300)
    with patch.object(live.random, "uniform", return_value=1):
        assert [backoff.next() for _ in range(8)] == [5, 10, 20, 40, 80, 160, 300, 300]
    backoff.reset()
    with patch.object(live.random, "uniform", return_value=2):
        assert [backoff.next() for _ in range(3)] == [10, 20, 40]
    slow = live.Backoff(60, 900)
    with patch.object(live.random, "uniform", return_value=1):
        assert [slow.next() for _ in range(6)] == [60, 120, 240, 480, 900, 900]


def _r(updated, value, reported=None, whole=True):
    return (updated, updated if reported is None else reported, updated, value, whole)


def test_page_cuts_at_first_row_left_out():
    ei = [_r(float(t), t * 10) for t in range(10)]
    eo = [_r(t + 0.5, t) for t in range(4)]
    sent, after = live.page({"ei": ei, "eo": eo}, {"ei": False, "eo": False}, 3)
    assert after == 3.0
    assert sent == {"ei": [[0.0, 0], [1.0, 10], [2.0, 20]], "eo": [[0.5, 0], [1.5, 1], [2.5, 2]]}
    # drugi števec odreže prej
    sent, after = live.page({"ei": ei[:2], "eo": eo}, {"ei": False, "eo": False}, 3)
    assert after == 3.5
    assert sent["ei"] == [[0.0, 0], [1.0, 10]]
    # vse poslano
    sent, after = live.page({"ei": ei[:3]}, {"ei": False}, 3)
    assert (sent, after) == ({"ei": [[0.0, 0], [1.0, 10], [2.0, 20]]}, None)
    # poizvedba prekinjena: zadnje stanje gre na naslednjo stran
    sent, after = live.page({"ei": ei[:3]}, {"ei": True}, 3)
    assert (sent["ei"], after) == ([[0.0, 0], [1.0, 10]], 2.0)
    # stanja, ki niso število, se ne pošljejo in ne štejejo
    sent, after = live.page({"ei": [_r(1.0, None), _r(2.0, 5), _r(3.0, 6)]}, {}, 2)
    assert (sent["ei"], after) == ([[2.0, 5], [3.0, 6]], None)


def test_page_adds_last_reported_with_since_and_counts_points():
    """Stanje, ki je bilo znova sporočeno nespremenjeno, da še točko [last_reported, vrednost, since]; šteje se točke,
    obe točki stanja gresta v isti odgovor, next je last_updated prvega izpuščenega stanja."""
    rows = [_r(0.0, 100, 5.0), _r(10.0, 110), _r(20.0, 120, 29.0), _r(30.0, 130)]
    for points, sent, after in [
        (3, [[0.0, 100], [5.0, 100, 0.0], [10.0, 110]], 20.0),
        (4, [[0.0, 100], [5.0, 100, 0.0], [10.0, 110]], 20.0),
        (5, [[0.0, 100], [5.0, 100, 0.0], [10.0, 110], [20.0, 120], [29.0, 120, 20.0]], 30.0),
        (6, [[0.0, 100], [5.0, 100, 0.0], [10.0, 110], [20.0, 120], [29.0, 120, 20.0], [30.0, 130]], None),
    ]:
        assert live.page({"ei": rows}, {}, points) == ({"ei": sent}, after)


def test_page_row_in_effect_at_from_sends_only_its_second_point():
    rows = [_r(-50.0, 90, 12.0, whole=False), _r(20.0, 120), _r(30.0, 130)]
    assert live.page({"ei": rows}, {}, 2) == ({"ei": [[12.0, 90, -50.0], [20.0, 120]]}, 30.0)
    assert live.page({"ei": rows}, {"ei": True}, 5) == ({"ei": [[12.0, 90, -50.0], [20.0, 120]]}, 30.0)


# --- ukazi ---


async def test_get_is_empty_without_sources_and_stores_nothing(hass, linked_entry, hass_ws_client, hass_storage, porabim):
    await _setup(hass, linked_entry)
    msg = await _ws(hass_ws_client, hass, {"type": f"{DOMAIN}/live_get", "entry_id": linked_entry.entry_id})
    assert msg["result"] == {"v": 1, "meters": {}}
    assert await hass.config_entries.async_unload(linked_entry.entry_id)
    await hass.config_entries.async_remove(linked_entry.entry_id)
    await hass.async_block_till_done()
    assert f"{DOMAIN}_live.{linked_entry.entry_id}" not in hass_storage
    assert porabim.opens == []


@pytest.mark.parametrize("command", ["live_get", "live_set", "live_del"])
async def test_unknown_entry(hass, linked_entry, hass_ws_client, porabim, command):
    await _setup(hass, linked_entry)
    msg = {"type": f"{DOMAIN}/{command}", "entry_id": "x", "meter": "m1", "source": "h", "sensors": HOUSE}
    if command == "live_get":
        msg = {"type": f"{DOMAIN}/live_get", "entry_id": "x"}
    if command == "live_del":
        msg.pop("sensors")
    answer = await _ws(hass_ws_client, hass, msg)
    assert answer["error"]["code"] == "not_found"


@pytest.mark.parametrize("command", ["live_set", "live_del"])
async def test_only_admins_change_sources(hass, linked_entry, hass_ws_client, hass_read_only_user, porabim, command):
    await _setup(hass, linked_entry)
    refresh = await hass.auth.async_create_refresh_token(hass_read_only_user, "https://example.com/app")
    client = await hass_ws_client(hass, hass.auth.async_create_access_token(refresh))
    msg = _set(linked_entry, url=porabim.url(A))
    if command == "live_del":
        msg = {"type": f"{DOMAIN}/live_del", "entry_id": linked_entry.entry_id, "meter": "m1", "source": "h"}
    await client.send_json_auto_id(msg)
    answer = await client.receive_json()
    assert answer["error"]["code"] == "unauthorized"
    await client.send_json_auto_id({"type": f"{DOMAIN}/live_get", "entry_id": linked_entry.entry_id})
    assert (await client.receive_json())["result"] == {"v": 1, "meters": {}}
    assert porabim.opens == []


@pytest.mark.parametrize(
    "change",
    [
        {"url": f"wss://evil.example/ha/live/{A}"},
        {"url": f"wss://porabim.com/ha/live/{A}"},
        {"url": "WRONG_SCHEME"},
        {"url": "PATH"},
        {"url": "SHORT"},
        {"url": None},
        {"source": "d-1"},
        {"source": "a" * 25},
        {"sensors": {"p": "light.luc", "ei": "sensor.hisa_odjem"}},
        {"sensors": {"p": "sensor.temperatura", "ei": "sensor.hisa_odjem"}},
        {"sensors": {"p": "sensor.hisa_moc", "ei": "sensor.hisa_moc"}},
        {"sensors": {"p": "sensor.hisa_moc", "ei": "sensor.ni_ga"}},
        {"sensors": {"p": "sensor.hisa_moc"}},
        {"sensors": {"ei": "sensor.hisa_odjem"}},
        {"sensors": {**HOUSE, "x": "sensor.hisa_moc"}},
        {"sensors": {**HOUSE, "va": "sensor.hisa_moc"}},
        {"sensors": {**HOUSE, "eo": 5}},
        {"source": "d7Kq2xZpR4mN", "sensors": {**PLUG, "eo": "sensor.hisa_oddaja"}},
        {"source": "d7Kq2xZpR4mN", "sensors": {**PLUG, "pa": "sensor.faza_a"}},
        {"meter": ""},
        {"meter": "m" * 101},
    ],
)
async def test_set_refuses_and_stores_nothing(hass, linked_entry, hass_ws_client, hass_storage, porabim, change):
    await _setup(hass, linked_entry)
    url = porabim.url(A)
    change = dict(change)
    if change.get("url") == "WRONG_SCHEME":
        change["url"] = url.replace("ws://", "http://")
    elif change.get("url") == "PATH":
        change["url"] = url.replace("/ha/live/", "/ha/livex/")
    elif change.get("url") == "SHORT":
        change["url"] = url[:-1]
    msg = {**_set(linked_entry, url=url), **change}
    answer = await _ws(hass_ws_client, hass, msg)
    assert answer["error"]["code"] == "invalid_format", answer
    assert hass.data[DOMAIN][linked_entry.entry_id].live.get() == {"v": 1, "meters": {}}
    assert f"{DOMAIN}_live.{linked_entry.entry_id}" not in hass_storage
    assert porabim.opens == []


@pytest.mark.parametrize("missing", ["source", "meter", "sensors"])
async def test_set_needs_source_meter_and_sensors(hass, linked_entry, hass_ws_client, porabim, missing):
    await _setup(hass, linked_entry)
    msg = _set(linked_entry, url=porabim.url(A))
    msg.pop(missing)
    assert (await _ws(hass_ws_client, hass, msg))["error"]["code"] == "invalid_format"


async def test_set_without_address_needs_a_stored_one(hass, linked_entry, hass_ws_client, porabim):
    await _setup(hass, linked_entry)
    assert (await _ws(hass_ws_client, hass, _set(linked_entry)))["error"]["code"] == "invalid_format"


async def test_device_class_from_the_registry(hass, linked_entry, hass_ws_client, porabim):
    """Entiteta brez razreda v stanju (npr. nedosegljiva) se preveri po registru entitet."""
    from homeassistant.helpers import entity_registry as er

    await _setup(hass, linked_entry)
    er.async_get(hass).async_get_or_create("sensor", "test", "u1", suggested_object_id="reg_moc", original_device_class="power")
    hass.states.async_set("sensor.reg_moc", "unavailable", {})
    answer = await _ws(hass_ws_client, hass, _set(linked_entry, sensors={"p": "sensor.reg_moc", "ei": "sensor.hisa_odjem"}, url=porabim.url(A)))
    assert answer["success"], answer


async def test_line_opens_with_key_hello_and_every_value(hass, linked_entry, hass_ws_client, hass_storage, porabim):
    live_ = await _setup(hass, linked_entry)
    line = await _open(hass, hass_ws_client, linked_entry, porabim, sensors=FULL)
    headers = line.headers
    assert headers["Authorization"] == "Bearer access-1"
    assert headers["x-porabim-client"] == f"ha/{VERSION}"
    assert len(headers["x-ha-instance"]) == 64
    hello, values = line.json()[:2]
    assert hello == live.hello(FULL)
    assert hello["has"] == ["p", "ei", "eo", "pa", "pb", "pc", "va", "vb", "vc"]
    assert set(hello["ids"]) == {"ei", "eo"}
    assert values["t"] == "r"
    assert {key: value[1] for key, value in values.items() if key != "t"} == {
        "p": 1500,
        "ei": 2345678,
        "eo": 12000,
        "pa": 500,
        "pb": None,
        "pc": -20.5,
        "va": 231.2,
        "vb": 229.9,
        "vc": None,
    }
    state = hass.states.get("sensor.hisa_moc")
    assert values["p"][0] == round(state.last_reported_timestamp, 3)
    assert abs(values["p"][0] - time.time()) < 60
    # live_get: izbira, naslov da/ne, povezava; naslova nikoli
    msg = await _ws(hass_ws_client, hass, {"type": f"{DOMAIN}/live_get", "entry_id": linked_entry.entry_id})
    assert msg["result"] == {"v": 1, "meters": {"m1": {"sources": {"h": {"sensors": FULL, "url": True, "connected": True}}}}}
    assert A not in json.dumps(msg)
    # shramba vnosa, ne možnosti vnosa
    saved = hass_storage[f"{DOMAIN}_live.{linked_entry.entry_id}"]["data"]
    assert saved["meters"]["m1"]["sources"]["h"]["url"] == porabim.url(A)
    assert A not in json.dumps(dict(linked_entry.options))
    assert live_.lines[("m1", "h")].connected


async def test_missing_entity_sends_null_now(hass, linked_entry, hass_ws_client, porabim):
    await _setup(hass, linked_entry)
    line = await _open(hass, hass_ws_client, linked_entry, porabim)
    hass.states.async_remove("sensor.hisa_moc")
    hass.states.async_set("sensor.hisa_odjem", "2346", {"device_class": "energy", "unit_of_measurement": "kWh"})
    await porabim.lines[-1].send({"t": "rate", "s": 1})
    await until(lambda: len(line.json()) >= 3)
    frame = line.json()[2]
    assert frame["p"][1] is None and abs(frame["p"][0] - time.time()) < 5
    assert frame["ei"][1] == 2346000


async def test_rate_faster_sends_everything_at_once(hass, linked_entry, hass_ws_client, porabim):
    await _setup(hass, linked_entry)
    line = await _open(hass, hass_ws_client, linked_entry, porabim, sensors={**HOUSE, "eo": "sensor.hisa_oddaja"})
    # počasnejši ali enak: nič naenkrat
    await line.send({"t": "rate", "s": 60})
    await line.send({"t": "rate", "s": 15.5})
    await line.send({"t": "rate", "s": True})
    await line.send('{"t":"rate","s":2000}')
    await line.send({"t": "zzz", "x": 1})
    await line.send("not json")
    await line.send("pong")
    await line.ws.send_bytes(b"\x00")
    await asyncio.sleep(0.2)
    assert len(line.json()) == 2
    await line.send({"t": "rate", "s": 1, "extra": "ignored"})
    await until(lambda: len(line.json()) >= 3)
    assert set(line.json()[2]) == {"t", "p", "ei", "eo"}
    # s tem rate gre sprememba moči v sekundi
    hass.states.async_set("sensor.hisa_moc", "2.25", {"device_class": "power", "unit_of_measurement": "kW"})
    await until(lambda: any(f.get("p", [0, 0])[1] == 2250 for f in line.json()[3:]), timeout=3)
    assert porabim.open_lines(A) == [line]
    assert len(porabim.opens) == 1


async def test_report_of_an_unchanged_power_is_sent(hass, linked_entry, hass_ws_client, porabim):
    await _setup(hass, linked_entry)
    line = await _open(hass, hass_ws_client, linked_entry, porabim)
    await line.send({"t": "rate", "s": 1})
    await until(lambda: len(line.json()) >= 3)
    before = hass.states.get("sensor.hisa_moc").last_reported_timestamp
    await asyncio.sleep(1.05)
    hass.states.async_set("sensor.hisa_moc", "1.5", {"device_class": "power", "unit_of_measurement": "kW"})
    await until(lambda: any(f.get("p", [0])[0] > round(before, 3) for f in line.json()[3:]), timeout=3)


async def test_ping(hass, linked_entry, hass_ws_client, porabim, monkeypatch):
    monkeypatch.setattr(live, "PING", 0.05)
    await _setup(hass, linked_entry)
    line = await _open(hass, hass_ws_client, linked_entry, porabim)
    await until(lambda: line.frames.count("ping") >= 2)


async def test_set_of_one_source_keeps_the_others(hass, linked_entry, hass_ws_client, porabim):
    live_ = await _setup(hass, linked_entry)
    house = await _open(hass, hass_ws_client, linked_entry, porabim)
    plug = await _open(hass, hass_ws_client, linked_entry, porabim, token=D, source="d7Kq2xZpR4mN", sensors=PLUG)
    house_line = live_.lines[("m1", "h")]
    link = hass.data[DOMAIN][linked_entry.entry_id]
    with patch.object(hass.config_entries, "async_reload") as reload:
        # nova izbira entitet brez naslova: ista povezava naprave se odpre znova, hiša ostane
        msg = await _ws(hass_ws_client, hass, _set(linked_entry, source="d7Kq2xZpR4mN", sensors={"p": "sensor.vticnica_moc", "ei": "sensor.hisa_odjem"}))
        assert msg["success"]
        await until(lambda: len(porabim.open_lines(D)) == 2 and len(porabim.open_lines(D)[1].frames) >= 2)
    reload.assert_not_called()
    assert hass.data[DOMAIN][linked_entry.entry_id] is link
    assert live_.lines[("m1", "h")] is house_line
    assert not house.done and len(porabim.open_lines(A)) == 1
    await until(lambda: plug.done)
    assert plug.code == 1000
    assert porabim.open_lines(D)[1].json()[0]["has"] == ["p", "ei"]
    msg = await _ws(hass_ws_client, hass, {"type": f"{DOMAIN}/live_get", "entry_id": linked_entry.entry_id})
    sources = msg["result"]["meters"]["m1"]["sources"]
    assert sources["d7Kq2xZpR4mN"] == {"sensors": {"p": "sensor.vticnica_moc", "ei": "sensor.hisa_odjem"}, "url": True, "connected": True}
    assert sources["h"]["connected"]


async def test_del_closes_with_1000_and_forgets(hass, linked_entry, hass_ws_client, hass_storage, porabim):
    await _setup(hass, linked_entry)
    line = await _open(hass, hass_ws_client, linked_entry, porabim)
    msg = {"type": f"{DOMAIN}/live_del", "entry_id": linked_entry.entry_id, "meter": "m1", "source": "h"}
    assert (await _ws(hass_ws_client, hass, msg))["result"] == {"ok": True}
    await until(lambda: line.done)
    assert line.code == 1000
    assert hass_storage[f"{DOMAIN}_live.{linked_entry.entry_id}"]["data"] == {"meters": {}}
    # tudi kadar ni ničesar
    assert (await _ws(hass_ws_client, hass, msg))["result"] == {"ok": True}
    await asyncio.sleep(0.1)
    assert len(porabim.opens) == 1


async def test_unload_closes_with_1000_and_reload_opens_again(hass, linked_entry, hass_ws_client, porabim):
    await _setup(hass, linked_entry)
    line = await _open(hass, hass_ws_client, linked_entry, porabim)
    assert await hass.config_entries.async_unload(linked_entry.entry_id)
    await until(lambda: line.done)
    assert line.code == 1000
    assert await hass.config_entries.async_setup(linked_entry.entry_id)
    await until(lambda: len(porabim.open_lines(A)) == 2 and len(porabim.open_lines(A)[1].frames) >= 2)


async def test_remove_entry_deletes_its_sources(hass, linked_entry, hass_ws_client, hass_storage, porabim):
    await _setup(hass, linked_entry)
    await _open(hass, hass_ws_client, linked_entry, porabim)
    key = f"{DOMAIN}_live.{linked_entry.entry_id}"
    assert key in hass_storage
    with patch("custom_components.daily_energy_mojelektro.api.async_revoke"):
        await hass.config_entries.async_remove(linked_entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


async def test_sources_survive_a_restart(hass, linked_entry, hass_storage, porabim):
    hass_storage[f"{DOMAIN}_live.{linked_entry.entry_id}"] = {
        "version": 1,
        "key": f"{DOMAIN}_live.{linked_entry.entry_id}",
        "data": {
            "meters": {
                "m1": {"sources": {"h": {"sensors": HOUSE, "url": porabim.url(A)}, "dX": {"sensors": PLUG, "url": None}}},
                "m2": {"sources": {"bad-id": {"sensors": PLUG, "url": porabim.url(D)}, "dY": {"sensors": {"p": "sensor.vticnica_moc"}, "url": porabim.url(D)}}},
            }
        },
    }
    live_ = await _setup(hass, linked_entry)
    await until(lambda: len(porabim.open_lines(A)) == 1 and len(porabim.open_lines(A)[0].frames) >= 2)
    assert live_.get()["meters"] == {
        "m1": {
            "sources": {
                "h": {"sensors": HOUSE, "url": True, "connected": True},
                "dX": {"sensors": PLUG, "url": False, "connected": False},
            }
        }
    }
    assert porabim.open_lines(D) == []


async def test_address_of_another_base_is_never_opened(hass, linked_entry, hass_storage, porabim):
    """Shranjen naslov drugega porabim (npr. po spremembi spremenljivke za razvoj): ključ ne gre tja."""
    hass_storage[f"{DOMAIN}_live.{linked_entry.entry_id}"] = {
        "version": 1,
        "key": f"{DOMAIN}_live.{linked_entry.entry_id}",
        "data": {"meters": {"m1": {"sources": {"h": {"sensors": HOUSE, "url": f"wss://porabim.com/ha/live/{A}"}}}}},
    }
    live_ = await _setup(hass, linked_entry)
    await asyncio.sleep(0.1)
    assert live_.lines == {}
    assert porabim.opens == []


# --- zaprtja ---


async def test_4002_forgets_the_house_address(hass, linked_entry, hass_ws_client, hass_storage, porabim):
    live_ = await _setup(hass, linked_entry)
    line = await _open(hass, hass_ws_client, linked_entry, porabim)
    await line.close(4002)
    await until(lambda: live_.get()["meters"]["m1"]["sources"]["h"]["url"] is False)
    assert hass_storage[f"{DOMAIN}_live.{linked_entry.entry_id}"]["data"]["meters"]["m1"]["sources"]["h"]["url"] is None
    await asyncio.sleep(0.1)
    assert len(porabim.opens) == 1
    # Poveži znova: nov naslov
    await _open(hass, hass_ws_client, linked_entry, porabim, token=B)
    assert live_.get()["meters"]["m1"]["sources"]["h"]["url"] is True


@pytest.mark.parametrize("how", ["close", "refuse"])
async def test_4002_or_404_deletes_a_device(hass, linked_entry, hass_ws_client, hass_storage, porabim, how):
    live_ = await _setup(hass, linked_entry)
    await _open(hass, hass_ws_client, linked_entry, porabim)
    plug = await _open(hass, hass_ws_client, linked_entry, porabim, token=D, source="dX", sensors=PLUG)
    if how == "close":
        await plug.close(4002)
    else:
        porabim.refuse[D] = [404]
        await plug.close(1001)
    await until(lambda: "dX" not in live_.get()["meters"]["m1"]["sources"])
    assert "dX" not in hass_storage[f"{DOMAIN}_live.{linked_entry.entry_id}"]["data"]["meters"]["m1"]["sources"]
    await asyncio.sleep(0.1)
    assert len(porabim.open_lines(D)) == 1
    assert live_.get()["meters"]["m1"]["sources"]["h"]["connected"]


async def test_404_forgets_the_house_address(hass, linked_entry, hass_ws_client, porabim):
    live_ = await _setup(hass, linked_entry)
    porabim.refuse[A] = [404]
    assert (await _ws(hass_ws_client, hass, _set(linked_entry, url=porabim.url(A))))["success"]
    await until(lambda: live_.get()["meters"]["m1"]["sources"]["h"]["url"] is False)
    await asyncio.sleep(0.1)
    assert len(porabim.opens) == 1


async def test_close_of_an_older_line_is_ignored(hass, linked_entry, hass_ws_client, porabim):
    """Poveži znova: 4002 stare povezave in live_set z novim naslovom v obeh vrstnih redih končata z novim naslovom."""
    live_ = await _setup(hass, linked_entry)
    await _open(hass, hass_ws_client, linked_entry, porabim)
    old = live_.lines[("m1", "h")]
    await _open(hass, hass_ws_client, linked_entry, porabim, token=B)
    await live_.async_forget(old)
    await live_.async_replaced(old)
    saved = live_.meters["m1"]["h"]
    assert saved["url"] == porabim.url(B) and not saved["replaced"]
    assert live_.lines[("m1", "h")].connected


async def test_4001_stays_off_until_set_also_after_reload(hass, linked_entry, hass_ws_client, porabim):
    live_ = await _setup(hass, linked_entry)
    line = await _open(hass, hass_ws_client, linked_entry, porabim)
    await line.close(4001)
    await until(lambda: live_.meters["m1"]["h"]["replaced"])
    assert await hass.config_entries.async_reload(linked_entry.entry_id)
    await asyncio.sleep(0.1)
    assert len(porabim.opens) == 1
    live_ = hass.data[DOMAIN][linked_entry.entry_id].live
    assert live_.get()["meters"]["m1"]["sources"]["h"] == {"sensors": HOUSE, "url": True, "connected": False}
    assert (await _ws(hass_ws_client, hass, _set(linked_entry)))["success"]
    await until(lambda: len(porabim.open_lines(A)) == 2 and len(porabim.open_lines(A)[1].frames) >= 2)


async def test_4006_stops_until_connected_again(hass, linked_entry, hass_ws_client, porabim, waits):
    live_ = await _setup(hass, linked_entry)
    line = await _open(hass, hass_ws_client, linked_entry, porabim)
    await line.close(4006)
    await until(lambda: live_.lines[("m1", "h")].task.done())
    await asyncio.sleep(0.1)
    assert len(porabim.opens) == 1 and waits == []
    assert live_.get()["meters"]["m1"]["sources"]["h"] == {"sensors": HOUSE, "url": True, "connected": False}
    assert await hass.config_entries.async_reload(linked_entry.entry_id)
    await until(lambda: len(porabim.open_lines(A)) == 2)


@pytest.mark.parametrize(
    ("code", "low", "high"),
    [(4005, 60, 120), (1007, 5, 10), (1009, 5, 10), (1000, 5, 10), (1001, 5, 10), (1011, 5, 10), (4999, 5, 10)],
)
async def test_close_waits_and_comes_back(hass, linked_entry, hass_ws_client, porabim, waits, code, low, high):
    await _setup(hass, linked_entry)
    line = await _open(hass, hass_ws_client, linked_entry, porabim)
    await line.close(code)
    await until(lambda: len(porabim.open_lines(A)) == 2 and len(porabim.open_lines(A)[1].frames) >= 2)
    assert len(waits) == 1 and low <= waits[0] <= high


async def test_network_drop_comes_back_fast(hass, linked_entry, hass_ws_client, porabim, waits):
    await _setup(hass, linked_entry)
    line = await _open(hass, hass_ws_client, linked_entry, porabim)
    line.ws._req.transport.close()
    await until(lambda: len(porabim.open_lines(A)) == 2 and len(porabim.open_lines(A)[1].frames) >= 2)
    assert len(waits) == 1 and 5 <= waits[0] <= 10


@pytest.mark.parametrize(("lived", "second"), [(0, (5, 10)), (3600, (10, 20))])
async def test_backoff_resets_after_a_line_lived_a_minute(hass, linked_entry, hass_ws_client, porabim, waits, monkeypatch, lived, second):
    monkeypatch.setattr(live, "LIVED", lived)
    await _setup(hass, linked_entry)
    line = await _open(hass, hass_ws_client, linked_entry, porabim)
    await line.close(1001)
    await until(lambda: len(porabim.open_lines(A)) == 2 and len(porabim.open_lines(A)[1].frames) >= 2)
    await porabim.open_lines(A)[1].close(1001)
    await until(lambda: len(porabim.open_lines(A)) == 3)
    assert 5 <= waits[0] <= 10 and second[0] <= waits[1] <= second[1]


# --- zavrnitve ob odprtju ---


@pytest.mark.parametrize(
    ("status", "low", "high"),
    [(503, 60, 120), (429, 900, 1800), (500, 5, 10), (502, 5, 10), (426, 5, 10)],
)
async def test_refused_open_waits(hass, linked_entry, hass_ws_client, porabim, waits, status, low, high):
    await _setup(hass, linked_entry)
    porabim.refuse[A] = [status]
    assert (await _ws(hass_ws_client, hass, _set(linked_entry, url=porabim.url(A))))["success"]
    await until(lambda: len(porabim.open_lines(A)) == 1 and len(porabim.open_lines(A)[0].frames) >= 2)
    assert len(porabim.opens) == 2
    assert len(waits) == 1 and low <= waits[0] <= high


async def test_503_backs_off_slowly(hass, linked_entry, hass_ws_client, porabim, waits):
    await _setup(hass, linked_entry)
    porabim.refuse[A] = [503, 503, 503]
    assert (await _ws(hass_ws_client, hass, _set(linked_entry, url=porabim.url(A))))["success"]
    await until(lambda: len(porabim.open_lines(A)) == 1)
    assert [60 <= waits[0] <= 120, 120 <= waits[1] <= 240, 240 <= waits[2] <= 480] == [True] * 3


@pytest.mark.parametrize("status", [403])
async def test_403_stops_until_connected_again(hass, linked_entry, hass_ws_client, porabim, waits, status):
    live_ = await _setup(hass, linked_entry)
    porabim.refuse[A] = [status]
    assert (await _ws(hass_ws_client, hass, _set(linked_entry, url=porabim.url(A))))["success"]
    await until(lambda: live_.lines[("m1", "h")].task.done())
    await asyncio.sleep(0.1)
    assert len(porabim.opens) == 1 and waits == []
    assert live_.get()["meters"]["m1"]["sources"]["h"]["url"] is True
    # live_set je "povezan znova": en poskus
    porabim.refuse[A] = [status]
    assert (await _ws(hass_ws_client, hass, _set(linked_entry)))["success"]
    await until(lambda: len(porabim.opens) == 2)
    await asyncio.sleep(0.1)
    assert len(porabim.opens) == 2


async def test_401_refreshes_the_key_once_and_opens_again(hass, linked_entry, hass_ws_client, porabim, aioclient_mock, waits):
    aioclient_mock.post(TOKEN_URL, json=NEW_TOKEN)
    await _setup(hass, linked_entry)
    porabim.refuse[A] = [401]
    assert (await _ws(hass_ws_client, hass, _set(linked_entry, url=porabim.url(A))))["success"]
    await until(lambda: len(porabim.open_lines(A)) == 1 and len(porabim.open_lines(A)[0].frames) >= 2)
    assert [o["headers"]["Authorization"] for o in porabim.opens] == ["Bearer access-1", "Bearer access-2"]
    assert sum(1 for c in aioclient_mock.mock_calls if str(c[1]) == TOKEN_URL) == 1
    assert waits == []


async def test_second_401_stops(hass, linked_entry, hass_ws_client, porabim, aioclient_mock, waits):
    aioclient_mock.post(TOKEN_URL, json=NEW_TOKEN)
    live_ = await _setup(hass, linked_entry)
    porabim.refuse[A] = [401, 401]
    assert (await _ws(hass_ws_client, hass, _set(linked_entry, url=porabim.url(A))))["success"]
    await until(lambda: live_.lines[("m1", "h")].task.done())
    await asyncio.sleep(0.1)
    assert len(porabim.opens) == 2 and waits == []
    assert sum(1 for c in aioclient_mock.mock_calls if str(c[1]) == TOKEN_URL) == 1


async def test_401_after_another_answer_refreshes_again(hass, linked_entry, hass_ws_client, porabim, aioclient_mock, waits):
    """Ena osvežitev velja za zaporedne 401: 401, 503, 401 osveži dvakrat in se odpre."""
    aioclient_mock.post(TOKEN_URL, json=NEW_TOKEN)
    await _setup(hass, linked_entry)
    porabim.refuse[A] = [401, 503, 401]
    assert (await _ws(hass_ws_client, hass, _set(linked_entry, url=porabim.url(A))))["success"]
    await until(lambda: len(porabim.open_lines(A)) == 1 and len(porabim.open_lines(A)[0].frames) >= 2)
    assert len(porabim.opens) == 4
    assert sum(1 for c in aioclient_mock.mock_calls if str(c[1]) == TOKEN_URL) == 2


async def test_refused_refresh_stops_and_asks_to_connect(hass, linked_entry, hass_ws_client, porabim, aioclient_mock, waits):
    aioclient_mock.post(TOKEN_URL, status=400, json={"error": "invalid_grant"})
    live_ = await _setup(hass, linked_entry)
    porabim.refuse[A] = [401]
    assert (await _ws(hass_ws_client, hass, _set(linked_entry, url=porabim.url(A))))["success"]
    await until(lambda: live_.lines[("m1", "h")].task.done())
    assert len(porabim.opens) == 1
    assert hass.data[DOMAIN][linked_entry.entry_id].refused


async def test_expired_key_is_refreshed_before_opening(hass, linked_entry, hass_ws_client, porabim, aioclient_mock):
    aioclient_mock.post(TOKEN_URL, json=NEW_TOKEN)
    await _setup(hass, linked_entry)
    linked_entry.data["token"]["expires_at"] = 0
    await _open(hass, hass_ws_client, linked_entry, porabim)
    assert porabim.opens[0]["headers"]["Authorization"] == "Bearer access-2"


async def test_unreachable_porabim_backs_off(hass, linked_entry, hass_ws_client, porabim, waits, monkeypatch):
    live_ = await _setup(hass, linked_entry)
    monkeypatch.setattr(const, "LIVE_BASE", "ws://127.0.0.1:9")
    url = f"ws://127.0.0.1:9/ha/live/{A}"
    assert (await _ws(hass_ws_client, hass, _set(linked_entry, url=url)))["success"]
    await until(lambda: len(waits) >= 3)
    assert 5 <= waits[0] <= 10 and 10 <= waits[1] <= 20 and 20 <= waits[2] <= 40
    await live_.async_stop()


async def test_address_and_key_never_in_the_log(hass, linked_entry, porabim, aioclient_mock, waits, caplog, monkeypatch):
    caplog.set_level("DEBUG")
    aioclient_mock.post(TOKEN_URL, json=NEW_TOKEN)
    live_ = await _setup(hass, linked_entry)
    porabim.refuse[A] = [401, 401]
    porabim.refuse[B] = [404]
    porabim.refuse[D] = [503, 500]
    assert await live_.async_set("m1", "h", HOUSE, porabim.url(A))
    assert await live_.async_set("m1", "dB", PLUG, porabim.url(B))
    assert await live_.async_set("m1", "dD", PLUG, porabim.url(D))
    await until(lambda: len(porabim.open_lines(D)) == 1 and len(porabim.open_lines(D)[0].frames) >= 2)
    await porabim.open_lines(D)[0].send('{"t":"get","id":1,"from":0,"to":1}')
    await porabim.open_lines(D)[0].close(1007)
    await until(lambda: len(porabim.open_lines(D)) == 2)
    with patch.object(live.Line, "_async_serve", side_effect=RuntimeError(porabim.url(D))):
        await live_.async_set("m2", "dD", PLUG, porabim.url(D))
        await hass.async_block_till_done()
    monkeypatch.setattr(const, "LIVE_BASE", "ws://127.0.0.1:9")
    await live_.async_set("m3", "h", HOUSE, f"ws://127.0.0.1:9/ha/live/{A}")
    await until(lambda: len(waits) >= 6)
    await live_.async_stop()
    # brez dnevnika lažnega porabim (aiohttp.access, aiohttp.server) in testnega nadomestka shrambe, ki izpiše, kar zapiše
    # (pravi Home Assistant tega ne izpisuje)
    fake = ("aiohttp.access", "aiohttp.server", "aiohttp.web", "pytest_homeassistant_custom_component.common")
    text = "\n".join(r.getMessage() for r in caplog.records if r.name not in fake)
    assert "Live line" in text
    for secret in (A, B, D, "/ha/live/", "access-1", "access-2", "refresh-1"):
        assert secret not in text


# --- zgodovina ---


async def test_get_answers_from_the_recorder_in_pages(recorder_mock, hass, linked_entry, hass_ws_client, porabim, monkeypatch):
    from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

    monkeypatch.setattr(live, "ROWS", 3)
    _states(hass)
    # cele sekunde: zapisovalnik 2024.12 vrne čas na mikrosekundo
    start = float(int(time.time()) - 3600)
    kwh = {"device_class": "energy", "unit_of_measurement": "kWh"}
    for i in range(8):
        hass.states.async_set("sensor.hisa_odjem", f"{100 + i}.5", kwh, timestamp=start + i * 10)
        if i == 2:
            # isto stanje znova sporočeno: zapisovalnik hrani last_reported
            hass.states.async_set("sensor.hisa_odjem", "102.5", kwh, timestamp=start + 27)
        if i < 4:
            hass.states.async_set("sensor.hisa_oddaja", f"0.00{i + 1}", {"device_class": "energy", "unit_of_measurement": "MWh"}, timestamp=start + i * 10 + 5)
    hass.states.async_set("sensor.hisa_odjem", "unavailable", kwh, timestamp=start + 85)
    hass.states.async_set("sensor.hisa_odjem", "109", kwh, timestamp=start + 95)
    hass.states.async_set("sensor.hisa_odjem", "109", kwh, timestamp=start + 120)
    await async_wait_recording_done(hass)
    assert await hass.config_entries.async_setup(linked_entry.entry_id)
    await hass.async_block_till_done()
    line = await _open(hass, hass_ws_client, linked_entry, porabim, sensors={**HOUSE, "eo": "sensor.hisa_oddaja"})
    spans = []
    frm = start + 10
    for _ in range(10):
        await line.send({"t": "get", "id": len(spans) + 1, "from": frm, "to": start + 200})
        await until(lambda: sum(1 for f in line.json() if f["t"] == "span") > len(spans))
        spans = [f for f in line.json() if f["t"] == "span"]
        if spans[-1]["next"] is None:
            break
        frm = spans[-1]["next"]
    first = spans[0]
    assert first["id"] == 1
    # 3 točke: 10, 20 in njegovo poročilo 27 (since 20); stanje 30 bi bilo četrta
    assert first["ei"] == [[start + 10, 101500], [start + 20, 102500], [start + 27, 102500, start + 20]]
    assert first["eo"] == [[start + 15, 2000], [start + 25, 3000]]
    assert first["next"] == start + 30
    # stanje zdaj (109 od +95) vzame last_reported iz stanja zdaj (+120): zapisovalnik ga zapiše šele ob naslednji spremembi
    assert [span["ei"] for span in spans] == [
        first["ei"],
        [[start + 30, 103500], [start + 40, 104500], [start + 50, 105500]],
        [[start + 60, 106500], [start + 70, 107500]],
        [[start + 95, 109000], [start + 120, 109000, start + 95]],
    ]
    assert [span["eo"] for span in spans] == [first["eo"], [[start + 35, 4000]], [], []]
    assert [span["next"] for span in spans] == [start + 30, start + 60, start + 95, None]
    # stanje, ki velja ob from: samo njegova druga točka, kadar je last_reported ≥ from
    for ask, ei, eo in [
        ((start + 22, start + 30), [[start + 27, 102500, start + 20], [start + 30, 103500]], [[start + 25, 3000]]),
        ((start + 27, start + 29), [[start + 27, 102500, start + 20]], []),
        ((start + 28, start + 29), [], []),
        ((start + 100, start + 200), [[start + 120, 109000, start + 95]], []),
    ]:
        await line.send({"t": "get", "id": 99, "from": ask[0], "to": ask[1]})
        await until(lambda: sum(1 for f in line.json() if f.get("id") == 99) == 1)
        span = next(f for f in line.json() if f.get("id") == 99)
        line.frames.remove(json.dumps(span, separators=(",", ":")))
        assert span == {"t": "span", "id": 99, "ei": ei, "eo": eo, "next": None}, ask


async def test_get_without_recorder_is_empty(hass, linked_entry, hass_ws_client, porabim):
    await _setup(hass, linked_entry)
    line = await _open(hass, hass_ws_client, linked_entry, porabim)
    await line.send({"t": "get", "id": 7, "from": 0, "to": time.time()})
    await line.send({"t": "get", "id": 8, "from": "x", "to": 1})
    await until(lambda: any(f["t"] == "span" for f in line.json()))
    assert [f for f in line.json() if f["t"] == "span"] == [{"t": "span", "id": 7, "ei": [], "next": None}]


async def test_big_span_is_halved_to_fit_a_frame(hass, linked_entry, hass_ws_client, porabim, monkeypatch):
    monkeypatch.setattr(live, "FRAME_MAX", 400)
    await _setup(hass, linked_entry)
    line_ = hass.data[DOMAIN][linked_entry.entry_id].live
    rows = [(1_700_000_000.0 + i, 1_000_000 + i) for i in range(40)]
    monkeypatch.setattr(live, "_history", lambda *a: ([(ts, ts, ts, str(v)) for ts, v in rows], False, None))
    hass.config.components.add("recorder")
    with patch("homeassistant.components.recorder.get_instance") as instance:
        instance.return_value.async_add_executor_job = lambda fn, *a: asyncio.sleep(0, result=fn(*a))
        line = await _open(hass, hass_ws_client, linked_entry, porabim)
        await line.send({"t": "get", "id": 1, "from": 0, "to": 2e9})
        await until(lambda: any(f["t"] == "span" for f in line.json()))
    span = next(f for f in line.json() if f["t"] == "span")
    assert len(json.dumps(span, separators=(",", ":"))) <= 400
    assert 0 < len(span["ei"]) < 40
    assert span["next"] == rows[len(span["ei"])][0]
    hass.config.components.remove("recorder")
    assert line_.lines


# --- zgodovina moči ---

P0 = 1_768_509_900  # 2026-01-15 20:45:00 UTC
PNOW = 1_768_564_800  # 2026-01-16 12:00:00 UTC
PDAY = 1_768_435_200  # 2026-01-15 00:00:00 UTC
WATT = {"device_class": "power", "unit_of_measurement": "W"}
KW = {"device_class": "power", "unit_of_measurement": "kW"}
PKEY = live.power.key(PLUG["p"], None)
PLUG_HELLO = {
    "t": "hello",
    "v": 1,
    "ha": VERSION,
    "has": ["p", "ei"],
    "ids": {"ei": hashlib.sha256(PLUG["ei"].encode()).hexdigest()[:8]},
}


@pytest.fixture
def clock(monkeypatch):
    """Ura Home Assistanta za zgodovino moči: 2026-01-16 12:00 UTC."""
    monkeypatch.setattr(live.power, "time", types.SimpleNamespace(time=lambda: float(PNOW)))
    monkeypatch.setattr(live, "time", types.SimpleNamespace(time=lambda: float(PNOW), monotonic=time.monotonic))


async def _runs(hass: HomeAssistant, *runs) -> None:
    """Teki zapisovalnika v bazi: (začetek, konec, zaprt nepravilno)."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.db_schema import RecorderRuns
    from homeassistant.components.recorder.util import session_scope
    from homeassistant.util import dt as dt_util

    def add() -> None:
        with session_scope(hass=hass) as session:
            for start, end, crashed in runs:
                at = dt_util.utc_from_timestamp(start)
                session.add(RecorderRuns(start=at, end=dt_util.utc_from_timestamp(end), closed_incorrect=crashed, created=at))

    await get_instance(hass).async_add_executor_job(add)


def _power(hass: HomeAssistant, at: float, value: str, attributes: dict = WATT, entity: str = PLUG["p"]) -> None:
    hass.states.async_set(entity, value, attributes, timestamp=float(at))


async def _plug(hass, hass_ws_client, entry, porabim, token=D, **kwargs) -> FakeLine:
    """Naprava d1 s shranjenimi stanji: zapisovalnik počaka, vnos se naloži, povezava se odpre."""
    from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

    await async_wait_recording_done(hass)
    if entry.entry_id not in hass.data.get(DOMAIN, {}):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return await _open(hass, hass_ws_client, entry, porabim, token, source="d1", sensors=PLUG, **kwargs)


async def _pspan(line: FakeLine, ident: int, count: int = 1) -> dict:
    await until(lambda: sum(1 for f in line.json() if f["t"] == "pspan" and f["id"] == ident) >= count)
    return [f for f in line.json() if f["t"] == "pspan" and f["id"] == ident][-1]


def _ask(ident: int, start: int, end: int, pkey: str = PKEY) -> dict:
    return {"t": "pget", "id": ident, "pkey": pkey, "from": start, "to": end}


async def test_pget_answers_energy_per_quarter_from_recorded_power(recorder_mock, hass, linked_entry, hass_ws_client, porabim, clock):
    _states(hass)
    await _runs(hass, (PDAY, PNOW, False))
    # 2,4 kW 75 minut, po pol ure enkrat znova sporočeno; pet četrt ur po 600 Wh, skupaj 3 000 Wh
    _power(hass, P0 - 300, "0")
    _power(hass, P0, "2400")
    _power(hass, P0 + 1800, "2400")
    _power(hass, P0 + 4500, "0")
    line = await _plug(hass, hass_ws_client, linked_entry, porabim)
    assert line.json()[0] == {**PLUG_HELLO, "phist": 1, "pkey": PKEY}
    await line.send(_ask(7, P0, P0 + 4500))
    assert await _pspan(line, 7) == {
        "t": "pspan",
        "id": 7,
        "pkey": PKEY,
        "from": P0,
        "to": P0 + 4500,
        "wh": [600, 600, 600, 600, 600],
        "sec": [900, 900, 900, 900, 900],
        "upto": PNOW,
    }
    # isti odgovor drugič; vrednosti tečejo naprej
    await line.send(_ask(8, P0, P0 + 4500))
    again = await _pspan(line, 8)
    assert (again["wh"], again["sec"]) == ([600] * 5, [900] * 5)
    # četrt ure pred vklopom je izmerjena 0 šele od prvega stanja (5 minut), pred njim ni dokaza
    await line.send(_ask(9, P0 - 1800, P0))
    before = await _pspan(line, 9)
    assert (before["wh"], before["sec"]) == ([None, 0], [0, 300])


async def test_pget_units_unavailable_and_a_stop_of_home_assistant(recorder_mock, hass, linked_entry, hass_ws_client, porabim, clock):
    _states(hass)
    start = P0 + 4500  # 22:00
    # Home Assistant ugasnjen od 22:50 do 23:10
    await _runs(hass, (PDAY, start + 3000, False), (start + 4200, PNOW, False))
    _power(hass, start, "0")
    _power(hass, start + 1200, "1.2", KW)
    _power(hass, start + 1800, "unavailable")
    _power(hass, start + 2400, "0")
    _power(hass, start + 4500, "300")
    _power(hass, start + 5400, "0")
    line = await _plug(hass, hass_ws_client, linked_entry, porabim)
    await line.send(_ask(1, start, start + 5400))
    reply = await _pspan(line, 1)
    # 0 W; 0 W 5 min + 1,2 kW 10 min; nedosegljivo 10 min + 0 W 5 min; 0 W do izpada; izpad; 300 W zadnjih 15 min
    assert reply["wh"] == [0, 200, 0, 0, None, 75]
    assert reply["sec"] == [900, 900, 300, 300, 0, 900]


async def test_pget_a_run_that_did_not_close_and_the_live_last_report(recorder_mock, hass, linked_entry, hass_ws_client, porabim, clock):
    _states(hass)
    # izpad napajanja ob neznanem času: tek v bazi se konča z začetkom naslednjega (P0 + 1500)
    await _runs(hass, (PDAY, P0 + 1500, True), (P0 + 1500, PNOW, False))
    _power(hass, P0 - 60, "600")
    _power(hass, P0 + 120, "600")
    _power(hass, P0 + 1560, "900")
    # stanje, ki še velja: zadnje poročilo ima samo stanje zdaj (zapisovalnik ga zapiše ob naslednji spremembi)
    _power(hass, P0 + 1560 + 5400, "900")
    line = await _plug(hass, hass_ws_client, linked_entry, porabim)
    await line.send(_ask(1, P0, P0 + 10 * 900))
    reply = await _pspan(line, 1)
    # v teku ni pisal nihče drug: 600 W samo do svojega poročila (120 s); 900 W od +1560 do ure po zadnjem poročilu
    assert reply["sec"] == [120, 240, 900, 900, 900, 900, 900, 900, 900, 900]
    assert reply["wh"] == [20, 60, 225, 225, 225, 225, 225, 225, 225, 225]
    # druga entiteta je v tem teku pisala še pri +1020: tek je živel do tja, 600 W velja do tja
    from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

    hass.states.async_set("sensor.temperatura", "20", {"device_class": "temperature", "unit_of_measurement": "°C"}, timestamp=float(P0 + 1020))
    hass.states.async_set("sensor.temperatura", "22", {"device_class": "temperature", "unit_of_measurement": "°C"}, timestamp=float(P0 + 1700))
    await async_wait_recording_done(hass)
    await line.send(_ask(2, P0, P0 + 2 * 900))
    reply = await _pspan(line, 2)
    assert reply["sec"] == [900, 120 + 240]
    assert reply["wh"] == [150, 20 + 60]


async def test_pget_without_history_is_all_null(recorder_mock, hass, linked_entry, hass_ws_client, porabim, clock):
    _states(hass)
    line = await _plug(hass, hass_ws_client, linked_entry, porabim)
    await line.send(_ask(3, P0, P0 + 2700))
    assert await _pspan(line, 3) == {**_ask(3, P0, P0 + 2700), "t": "pspan", "wh": [None, None, None], "sec": [0, 0, 0], "upto": PNOW}


async def test_pget_reads_in_chunks_and_refuses_too_many_rows(recorder_mock, hass, linked_entry, hass_ws_client, porabim, clock, monkeypatch):
    _states(hass)
    await _runs(hass, (PDAY, PNOW, False))
    for i in range(30):
        _power(hass, P0 - 10 + i * 61, str(100 + 37 * (i % 7)))
    _power(hass, P0 + 1830, "0")
    line = await _plug(hass, hass_ws_client, linked_entry, porabim)
    await line.send(_ask(1, P0, P0 + 1800))
    whole = await _pspan(line, 1)
    assert whole["sec"] == [900, 900] and all(wh > 0 for wh in whole["wh"])
    for ident, chunk in ((2, 1), (3, 2), (4, 7)):
        monkeypatch.setattr(live.power, "CHUNK", chunk)
        await line.send(_ask(ident, P0, P0 + 1800))
        assert {**await _pspan(line, ident), "id": 1} == whole
    monkeypatch.setattr(live.power, "ROWS_MAX", 20)
    await line.send(_ask(5, P0, P0 + 1800))
    assert await _pspan(line, 5) == {**_ask(5, P0, P0 + 1800), "t": "pspan", "error": "toobig"}
    # manjše okno gre
    await line.send(_ask(6, P0, P0 + 900))
    assert (await _pspan(line, 6))["wh"] == whole["wh"][:1]


async def test_pget_refusals(recorder_mock, hass, linked_entry, hass_ws_client, porabim, clock):
    _states(hass)
    line = await _plug(hass, hass_ws_client, linked_entry, porabim)
    for ident, ask, error in [
        (1, _ask(1, P0, P0 + 900, "drugkljuc"), "changed"),
        (2, _ask(2, P0 + 1, P0 + 900), "invalid"),
        (3, _ask(3, P0, P0 + 101 * 900), "invalid"),
        (4, _ask(4, P0 + 900, P0), "invalid"),
        (5, _ask(5, PNOW - 14 * 86400, PNOW - 14 * 86400 + 900), "invalid"),
        (6, _ask(6, PNOW + 900, PNOW + 1800), "invalid"),
    ]:
        await line.send(ask)
        assert await _pspan(line, ident) == {**ask, "t": "pspan", "error": error}
    # brez odgovora: ni id-ja, ključa ali mej; povezava živi naprej
    for bad in [{"t": "pget", "pkey": PKEY, "from": P0, "to": P0 + 900}, {"t": "pget", "id": 0, "pkey": PKEY, "from": P0, "to": P0 + 900},
                {"t": "pget", "id": 9, "from": P0, "to": P0 + 900}, {"t": "pget", "id": 9, "pkey": PKEY, "from": "x", "to": P0}]:
        await line.send(bad)
    await line.send(_ask(10, PNOW - 900, PNOW + 900))
    last = await _pspan(line, 10)
    assert "error" not in last and last["upto"] == PNOW
    assert [f["id"] for f in line.json() if f["t"] == "pspan"] == [1, 2, 3, 4, 5, 6, 10]


async def test_pget_on_the_house_or_without_recorder_is_unavailable(hass, linked_entry, hass_ws_client, porabim):
    await _setup(hass, linked_entry)
    house = await _open(hass, hass_ws_client, linked_entry, porabim)
    plug = await _open(hass, hass_ws_client, linked_entry, porabim, D, source="d1", sensors=PLUG)
    # brez zapisovalnika hello nima polj zgodovine moči (kot 3.1.0)
    assert plug.json()[0] == PLUG_HELLO
    assert "phist" not in house.json()[0] and "pkey" not in house.json()[0]
    for line in (house, plug):
        ask = _ask(1, P0, P0 + 900, "karkoli")
        await line.send(ask)
        assert await _pspan(line, 1) == {**ask, "t": "pspan", "error": "unavailable"}


async def test_house_never_offers_power_history(recorder_mock, hass, linked_entry, hass_ws_client, porabim):
    from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

    _states(hass)
    await async_wait_recording_done(hass)
    assert await hass.config_entries.async_setup(linked_entry.entry_id)
    await hass.async_block_till_done()
    house = await _open(hass, hass_ws_client, linked_entry, porabim)
    assert house.json()[0] == live.hello(HOUSE)
    ask = _ask(1, P0, P0 + 900, live.power.key(HOUSE["p"], None))
    await house.send(ask)
    assert (await _pspan(house, 1))["error"] == "unavailable"


async def test_entity_the_recorder_leaves_out_offers_no_power_history(recorder_mock, hass, linked_entry, hass_ws_client, porabim, monkeypatch):
    from homeassistant.components.recorder import get_instance

    _states(hass)
    monkeypatch.setattr(get_instance(hass), "entity_filter", lambda entity_id: entity_id != PLUG["p"])
    line = await _plug(hass, hass_ws_client, linked_entry, porabim)
    assert line.json()[0] == PLUG_HELLO


async def test_second_pget_while_one_reads_is_busy(recorder_mock, hass, linked_entry, hass_ws_client, porabim, clock, monkeypatch):
    _states(hass)
    gate = asyncio.Event()
    reads = []

    async def slow(hass_, entity_id, start, end, since):
        reads.append((entity_id, start, end, since))
        await gate.wait()
        return {"wh": [1], "sec": [900], "upto": PNOW}

    monkeypatch.setattr(live.power, "async_read", slow)
    line = await _plug(hass, hass_ws_client, linked_entry, porabim)
    await line.send(_ask(1, P0, P0 + 900))
    await until(lambda: reads)
    await line.send(_ask(2, P0 + 900, P0 + 1800))
    assert await _pspan(line, 2) == {**_ask(2, P0 + 900, P0 + 1800), "t": "pspan", "error": "busy"}
    # vrednosti gredo medtem naprej
    count = len(line.json())
    await line.send({"t": "rate", "s": 1})
    hass.states.async_set(PLUG["p"], "40", WATT)
    await until(lambda: len(line.json()) > count)
    assert line.json()[-1]["p"][1] == 40
    gate.set()
    assert (await _pspan(line, 1))["wh"] == [1]
    # samo entiteta moči te naprave, nikoli kaj iz vprašanja
    assert reads == [(PLUG["p"], P0, P0 + 900, None)]
    await line.send(_ask(3, P0, P0 + 900))
    assert (await _pspan(line, 3))["wh"] == [1]


async def test_pget_waiting_for_its_turn_too_long_is_busy(recorder_mock, hass, linked_entry, hass_ws_client, porabim, clock, monkeypatch):
    _states(hass)
    monkeypatch.setattr(live.power, "READ_TIMEOUT", 0.05)
    line = await _plug(hass, hass_ws_client, linked_entry, porabim)
    lock = hass.data.setdefault(live.power._LOCK, asyncio.Lock())
    async with lock:
        await line.send(_ask(1, P0, P0 + 900))
        assert (await _pspan(line, 1))["error"] == "busy"
    monkeypatch.setattr(live.power, "READ_TIMEOUT", 40)
    await line.send(_ask(2, P0, P0 + 900))
    assert "error" not in await _pspan(line, 2)


async def test_failed_read_is_unavailable_and_the_line_lives(recorder_mock, hass, linked_entry, hass_ws_client, porabim, clock, monkeypatch):
    _states(hass)

    def broken(self, hass_):
        raise RuntimeError("db")

    line = await _plug(hass, hass_ws_client, linked_entry, porabim)
    with patch.object(live.power._Read, "chunk", broken):
        await line.send(_ask(1, P0, P0 + 900))
        assert await _pspan(line, 1) == {**_ask(1, P0, P0 + 900), "t": "pspan", "error": "unavailable"}
    await line.send(_ask(2, P0, P0 + 900))
    assert "error" not in await _pspan(line, 2)
    assert not line.done


async def test_replaced_power_entity_gets_a_new_key_and_no_older_history(recorder_mock, hass, linked_entry, hass_ws_client, hass_storage, porabim, clock, monkeypatch):
    _states(hass)
    await _runs(hass, (PDAY, PNOW, False))
    other = "sensor.druga_moc"
    _power(hass, PNOW - 7200, "1000", entity=other)
    _power(hass, PNOW - 7200, "500")
    line = await _plug(hass, hass_ws_client, linked_entry, porabim)
    stored = hass_storage[f"{DOMAIN}_live.{linked_entry.entry_id}"]["data"]["meters"]["m1"]["sources"]["d1"]
    assert "since" not in stored
    # isti p (drug števec ali nov naslov) obdrži ključ in ne dobi začetka
    hass.states.async_set("sensor.drugi_stevec", "1", {"device_class": "energy", "unit_of_measurement": "kWh"})
    msg = await _ws(hass_ws_client, hass, _set(linked_entry, source="d1", sensors={**PLUG, "ei": "sensor.drugi_stevec"}))
    assert msg["success"]
    await until(lambda: len(porabim.open_lines(D)) == 2 and len(porabim.open_lines(D)[-1].frames) >= 2)
    same = porabim.open_lines(D)[-1]
    assert same.json()[0]["pkey"] == PKEY and "pfrom" not in same.json()[0]
    # drug p: nov ključ, pfrom = sekunda zamenjave, pred njo nič
    msg = await _ws(hass_ws_client, hass, _set(linked_entry, source="d1", sensors={"p": other, "ei": PLUG["ei"]}))
    assert msg["success"]
    await until(lambda: len(porabim.open_lines(D)) == 3 and len(porabim.open_lines(D)[-1].frames) >= 2)
    new = porabim.open_lines(D)[-1]
    key = live.power.key(other, PNOW)
    assert new.json()[0] == {**PLUG_HELLO, "phist": 1, "pkey": key, "pfrom": PNOW}
    assert key != PKEY != live.power.key(other, None)
    assert hass_storage[f"{DOMAIN}_live.{linked_entry.entry_id}"]["data"]["meters"]["m1"]["sources"]["d1"]["since"] == PNOW
    await new.send(_ask(1, PNOW - 3600, PNOW, key))
    reply = await _pspan(new, 1)
    assert (reply["wh"], reply["sec"]) == ([None] * 4, [0] * 4)
    # stari ključ na novi povezavi
    await new.send(_ask(3, PNOW - 3600, PNOW, PKEY))
    assert (await _pspan(new, 3))["error"] == "changed"
    # ukaz live_get začetka in ključa ne kaže
    msg = await _ws(hass_ws_client, hass, {"type": f"{DOMAIN}/live_get", "entry_id": linked_entry.entry_id})
    assert msg["result"]["meters"]["m1"]["sources"]["d1"] == {"sensors": {"p": other, "ei": PLUG["ei"]}, "url": True, "connected": True}
    # po ponovnem zagonu isti ključ in začetek
    await hass.config_entries.async_unload(linked_entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(linked_entry.entry_id)
    await until(lambda: len(porabim.open_lines(D)) == 4 and len(porabim.open_lines(D)[-1].frames) >= 2)
    assert porabim.open_lines(D)[-1].json()[0] == new.json()[0]
    # nazaj na prvo entiteto: spet nov ključ (ne prvotni)
    monkeypatch.setattr(live, "time", types.SimpleNamespace(time=lambda: float(PNOW + 60), monotonic=time.monotonic))
    msg = await _ws(hass_ws_client, hass, _set(linked_entry, source="d1", sensors=PLUG))
    assert msg["success"]
    await until(lambda: len(porabim.open_lines(D)) == 5 and len(porabim.open_lines(D)[-1].frames) >= 2)
    back = porabim.open_lines(D)[-1].json()[0]
    assert back["pfrom"] == PNOW + 60 and back["pkey"] == live.power.key(PLUG["p"], PNOW + 60) != PKEY


async def test_reply_never_reaches_a_replacement_line(recorder_mock, hass, linked_entry, hass_ws_client, porabim, clock, monkeypatch):
    _states(hass)
    gate = asyncio.Event()
    started = []
    cancelled = []

    async def slow(hass_, entity_id, start, end, since):
        started.append(entity_id)
        try:
            await gate.wait()
        except asyncio.CancelledError:
            cancelled.append(entity_id)
            raise
        return {"wh": [1], "sec": [900], "upto": PNOW}

    monkeypatch.setattr(live.power, "async_read", slow)
    line = await _plug(hass, hass_ws_client, linked_entry, porabim)
    await line.send(_ask(1, P0, P0 + 900))
    await until(lambda: started)
    # nova izbira med branjem: branje se prekine, nova povezava odgovora ne dobi
    msg = await _ws(hass_ws_client, hass, _set(linked_entry, source="d1", sensors={"p": "sensor.hisa_moc", "ei": PLUG["ei"]}))
    assert msg["success"]
    await until(lambda: len(porabim.open_lines(D)) == 2 and len(porabim.open_lines(D)[-1].frames) >= 2)
    await until(lambda: cancelled == [PLUG["p"]])
    gate.set()
    await asyncio.sleep(0.05)
    assert not any(f["t"] == "pspan" for f in line.json())
    assert not any(f["t"] == "pspan" for f in porabim.open_lines(D)[-1].json())
    # tudi ob odstranitvi in ob zaprtju povezave
    gate.clear()
    new = porabim.open_lines(D)[-1]
    await new.send(_ask(2, P0, P0 + 900, new.json()[0]["pkey"]))
    await until(lambda: len(started) == 2)
    await new.close(1001)
    await until(lambda: len(cancelled) == 2)


async def test_a_server_that_never_asks_sees_the_line_as_before(recorder_mock, hass, linked_entry, hass_ws_client, porabim):
    _states(hass)
    line = await _plug(hass, hass_ws_client, linked_entry, porabim)
    frames = line.json()
    # hello s tremi polji več in vse vrednosti; nič drugega brez vprašanja
    assert {key: value for key, value in frames[0].items() if key not in ("phist", "pkey")} == PLUG_HELLO
    assert frames[1]["t"] == "r" and set(frames[1]) == {"t", "p", "ei"}
    await line.send({"t": "get", "id": 1, "from": 0, "to": time.time()})
    await until(lambda: any(f["t"] == "span" for f in line.json()))
    assert {f["t"] for f in line.json()} == {"hello", "r", "span"}


async def test_source_stored_by_3_1_0_loads_and_offers_history(recorder_mock, hass, linked_entry, hass_storage, porabim):
    from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

    _states(hass)
    await async_wait_recording_done(hass)
    hass_storage[f"{DOMAIN}_live.{linked_entry.entry_id}"] = {
        "version": 1,
        "key": f"{DOMAIN}_live.{linked_entry.entry_id}",
        "data": {"meters": {"m1": {"sources": {
            "d1": {"sensors": PLUG, "url": porabim.url(D), "replaced": False},
            "d2": {"sensors": PLUG, "url": porabim.url(B), "replaced": False, "since": "x"},
            "h": {"sensors": HOUSE, "url": porabim.url(A), "replaced": False, "since": 5},
        }}}},
    }
    assert await hass.config_entries.async_setup(linked_entry.entry_id)
    await until(lambda: all(porabim.open_lines(t) and porabim.open_lines(t)[-1].frames for t in (A, B, D)))
    for token in (D, B):
        assert porabim.open_lines(token)[-1].json()[0] == {**PLUG_HELLO, "phist": 1, "pkey": PKEY}
    assert porabim.open_lines(A)[-1].json()[0] == live.hello(HOUSE)


async def test_pget_now_reads_what_was_written_a_moment_ago(recorder_mock, hass, linked_entry, hass_ws_client, porabim):
    """Brez prestavljene ure: tek zapisovalnika zdaj, stanje tik pred vprašanjem je v odgovoru (čakanje na zapis v bazo)."""
    if time.time() % 900 > 880:
        # ne čez mejo četrt ure
        await asyncio.sleep(900.1 - time.time() % 900)
    _states(hass)
    line = await _plug(hass, hass_ws_client, linked_entry, porabim)
    hass.states.async_set(PLUG["p"], "3600", WATT)
    wrote = time.time()
    await asyncio.sleep(2.2)
    hass.states.async_set(PLUG["p"], "0", WATT)
    zero = time.time()
    start = int(wrote) // 900 * 900
    await line.send(_ask(1, start - 900, start + 900))
    reply = await _pspan(line, 1)
    assert "error" not in reply and abs(reply["upto"] - time.time()) < 5
    # pred to četrt ure nič; v njej 3 600 W (1 Wh na sekundo) od zapisa do stanja 0 ali do cele sekunde ob branju
    assert reply["sec"][0] == 0 and reply["wh"][0] is None
    assert reply["sec"][1] >= 1
    assert abs(reply["wh"][1] - (min(zero, reply["upto"]) - wrote)) <= 0.2


async def test_more_than_four_unanswered_pgets_are_dropped(recorder_mock, hass, linked_entry, hass_ws_client, porabim, clock, monkeypatch):
    _states(hass)
    gate = asyncio.Event()
    asked = []

    async def held(self, ws, ident, pkey, start, end):
        asked.append(ident)
        await gate.wait()

    monkeypatch.setattr(live.Line, "_async_power", held)
    line = await _plug(hass, hass_ws_client, linked_entry, porabim)
    for ident in range(1, 7):
        await line.send(_ask(ident, P0, P0 + 900))
    await line.send({"t": "rate", "s": 1})
    hass.states.async_set(PLUG["p"], "41", WATT)
    await until(lambda: line.json()[-1].get("p", [0, 0])[1] == 41)
    assert asked == [1, 2, 3, 4]
    gate.set()
