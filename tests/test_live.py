"""Merilnik v živo: ukazi live_get, live_set in live_del, povezave na lažni porabim, zaprtja, zavrnitve in zgodovina."""

import asyncio
import hashlib
import json
import math
import time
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
