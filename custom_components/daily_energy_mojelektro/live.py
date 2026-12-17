# Daily Energy for Moj Elektro
# Copyright (c) 2026 Sabotin (https://github.com/Sabotin). All rights reserved.
# Personal, non-commercial use through HACS only. Copying, modifying, sharing or reusing
# any part of this file without written permission is not allowed. See LICENSE.
"""Merilnik v živo: za vsak vir (merilnik hiše ali naprava) ena povezava WebSocket na porabim.

Pošilja samo vrednosti izbranih entitet (moč, števca energije, moči in napetosti faz), na vprašanje porabim pa stanja
števcev iz zapisovalnika in, za napravo, energijo po četrt urah iz zapisane moči (power.py). Četrturne podatke naredi
porabim. Naslov povezave je skrivnost: nikoli v dnevniku in nikoli nazaj kartici.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
import hashlib
import json
import logging
import math
import random
import re
import time
from typing import TYPE_CHECKING, Any

import aiohttp

from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import Event, HomeAssistant, callback, valid_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_state_change_event, async_track_state_report_event
from homeassistant.helpers.storage import Store
from homeassistant.util.unit_conversion import ElectricPotentialConverter, EnergyConverter, PowerConverter

from . import api, const, power
from .const import DOMAIN, VERSION

if TYPE_CHECKING:
    from homeassistant.core import State

_LOGGER = logging.getLogger(__name__)

# Vir "h" je merilnik hiše; naprava ima id, ki ga da porabim (črke in številke, največ 24)
HOUSE = "h"
SOURCE = re.compile(r"[A-Za-z0-9]{1,24}")
HOUSE_KEYS = ("p", "ei", "eo", "pa", "pb", "pc", "va", "vb", "vc")
DEVICE_KEYS = ("p", "ei")
REQUIRED = frozenset({"p", "ei"})
COUNTERS = ("ei", "eo")
CLASS = {
    "p": "power",
    "ei": "energy",
    "eo": "energy",
    "pa": "power",
    "pb": "power",
    "pc": "power",
    "va": "voltage",
    "vb": "voltage",
    "vc": "voltage",
}
CONVERT = {
    "power": (PowerConverter, UnitOfPower.WATT),
    "energy": (EnergyConverter, UnitOfEnergy.WATT_HOUR),
    "voltage": (ElectricPotentialConverter, UnitOfElectricPotential.VOLT),
}
# naslov: /ha/live/ in 43 znakov na istem porabim kot vse drugo (const.LIVE_BASE)
TOKEN = r"/ha/live/[A-Za-z0-9_-]{43}"

PING = 15
# moč največ vsakih toliko sekund, dokler porabim ne pove svojega (hiša, naprava)
RATE_HOUSE = 15
RATE_DEVICE = 60
RATE_MAX = 900
# števca največ vsakih 10 s in najmanj vsakih 150 s, dokler sta na voljo
COUNTER_MIN = 10
COUNTER_MAX = 150
# točk vsakega števca v odgovoru span (stanje da eno ali dve: last_updated in last_reported s since)
ROWS = 1500
FRAME_MAX = 262_144
OPEN_TIMEOUT = 30
CLOSE_TIMEOUT = 5
# čakanje pred ponovno povezavo: hitro 5 s do 5 min, počasi (4005, 503) 60 s do 15 min, 429 15 min; vsako × 1 do 2
FAST = (5, 300)
SLOW = (60, 900)
TOO_MANY = 900
# povezava, ki je živela minuto, vrne čakanje na začetek
LIVED = 60
# vprašanja get v vrsti; porabim po 60 s brez odgovora vpraša znova
GETS = 4
# vprašanja pget naenkrat: eno bere, druga dobijo busy; več se jih prezre
PGETS = 4


def store(hass: HomeAssistant, entry_id: str) -> Store:
    """Viri enega vnosa: {"meters": {merilno mesto: {"sources": {vir: {"sensors", "url"}}}}}."""
    return Store(hass, 1, f"{DOMAIN}_live.{entry_id}", private=True)


def valid_url(url: Any) -> bool:
    """Samo naslov na istem porabim, kamor gre ključ: wss (ws) z istim gostiteljem in vrati, /ha/live/ in 43 znakov."""
    return isinstance(url, str) and re.fullmatch(re.escape(const.LIVE_BASE) + TOKEN, url) is not None


def valid_source(source: Any) -> bool:
    return isinstance(source, str) and SOURCE.fullmatch(source) is not None


def _device_class(hass: HomeAssistant, entity_id: str) -> str | None:
    state = hass.states.get(entity_id)
    if state is not None and state.attributes.get(ATTR_DEVICE_CLASS):
        return state.attributes[ATTR_DEVICE_CLASS]
    entry = er.async_get(hass).async_get(entity_id)
    return None if entry is None else entry.device_class or entry.original_device_class


def picked(hass: HomeAssistant, source: str, sensors: Any) -> dict[str, str] | None:
    """Izbrane entitete v vrstnem redu ključev, ali None, kadar izbira ni dovoljena: samo obstoječe entitete sensor.
    pravega razreda (moč, energija, napetost), p in ei obvezna, naprava samo p in ei."""
    keys = HOUSE_KEYS if source == HOUSE else DEVICE_KEYS
    if not isinstance(sensors, dict) or not REQUIRED <= sensors.keys() or not sensors.keys() <= set(keys):
        return None
    for key, entity_id in sensors.items():
        if not isinstance(entity_id, str) or not entity_id.startswith("sensor.") or not valid_entity_id(entity_id):
            return None
        if _device_class(hass, entity_id) != CLASS[key]:
            return None
    return {key: sensors[key] for key in keys if key in sensors}


def number(value: Any, unit: Any, key: str) -> float | int | None:
    """Stanje v W, Wh ali V (iz enote entitete), zaokroženo na tisočinke; None, kadar ni število ali enota ni znana."""
    if value in (None, STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    try:
        found = float(value)
    except (TypeError, ValueError):
        return None
    converter, target = CONVERT[CLASS[key]]
    if not math.isfinite(found) or unit not in converter.VALID_UNITS:
        return None
    try:
        found = round(converter.convert(found, unit, target), 3)
    except HomeAssistantError:
        return None
    if not math.isfinite(found):
        return None
    return int(found) if found.is_integer() else found


def reading(state: State | None, key: str, now: float) -> list[Any]:
    """[ts, vrednost]: ts je zadnje poročilo stanja (last_reported); manjkajoča entiteta je [zdaj, null]."""
    if state is None:
        return [round(now, 3), None]
    return [round(state.last_reported_timestamp, 3), number(state.state, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT), key)]


def hello(sensors: dict[str, str], history: dict[str, Any] | None = None) -> dict[str, Any]:
    """Prvo sporočilo povezave: ključi vira in za vsak števec prvih 8 znakov sha256 njegovega id-ja (porabim tako ve, da
    je števec zamenjan, in skoka ne šteje kot energijo; imen entitet ne dobi). `history`: polja zgodovine moči naprave
    (phist, pkey, pfrom), kadar jo vir ponuja; starejši porabim jih prezre."""
    return {
        "t": "hello",
        "v": 1,
        "ha": VERSION,
        "has": [key for key in HOUSE_KEYS if key in sensors],
        "ids": {key: hashlib.sha256(sensors[key].encode()).hexdigest()[:8] for key in COUNTERS if key in sensors},
        **(history or {}),
    }


def rate(value: Any) -> int | None:
    """Sekunde iz {"t": "rate", "s": N}: celo število od 1 do 900, sicer None (sporočilo se prezre)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value != int(value):
        return None
    return int(value) if 1 <= value <= RATE_MAX else None


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# stanje iz zapisovalnika: (last_updated, last_reported, last_changed, vrednost ali None); celo = obe točke, sicer samo
# druga (stanje, ki velja ob from)
Row = tuple[float, float, float, Any, bool]


def page(series: dict[str, list[Row]], more: dict[str, bool], points: int) -> tuple[dict[str, list[list[Any]]], float | None]:
    """Ena stran odgovora span (pogodba v2.3). `series`: za vsak števec najprej stanje, ki velja ob from (samo njegova
    druga točka), nato stanja z last_updated v [from, to] po času; `more`: poizvedba je bila prekinjena za zadnjim stanjem.
    Stanje da točko [last_updated, vrednost] in, kadar je bilo kasneje znova sporočeno nespremenjeno, še
    [last_reported, vrednost, since] (since = last_changed; obe gresta vedno v isti odgovor). Vrne točke stanj z
    last_updated < next (največ `points` točk vsakega števca) in next: last_updated prvega izpuščenega stanja ali None."""
    cut = None
    for key, found in series.items():
        edge, total = None, 0
        for updated, reported, _, value, whole in found:
            count = 0 if value is None else (1 if whole else 0) + (1 if reported > updated else 0)
            if total + count > points:
                edge = updated
                break
            total += count
        else:
            if more.get(key) and found and found[-1][4]:
                edge = found[-1][0]
        if edge is not None:
            cut = edge if cut is None else min(cut, edge)
    sent: dict[str, list[list[Any]]] = {}
    for key, found in series.items():
        sent[key] = []
        for updated, reported, changed, value, whole in found:
            if value is None or (cut is not None and updated >= cut):
                continue
            if whole:
                sent[key].append([updated, value])
            if reported > updated:
                sent[key].append([reported, value, changed])
    return sent, cut


def _history(
    hass: HomeAssistant, entity_id: str, start: float, end: float, limit: int
) -> tuple[list[tuple[float, float, float, str]], bool, tuple[float, float, float, str] | None]:
    """Stanja števca iz zapisovalnika (izvajalec zapisovalnika, nikoli v zanki dogodkov): spremembe z last_updated v
    [start, end] po času in zadnja sprememba pred start, vse s časi, kot so shranjeni. Isti izbor kot zgodovina Home
    Assistanta (history.state_changes_during_period: last_changed = last_updated), a z last_changed in last_reported;
    stanja ob začetku zgodovina ne vrne z njima."""
    from sqlalchemy import or_, select  # noqa: PLC0415

    from homeassistant.components.recorder import get_instance  # noqa: PLC0415
    from homeassistant.components.recorder.db_schema import States  # noqa: PLC0415
    from homeassistant.components.recorder.util import session_scope  # noqa: PLC0415

    changed = or_(States.last_changed_ts == States.last_updated_ts, States.last_changed_ts.is_(None))
    columns = (States.last_updated_ts, States.last_reported_ts, States.last_changed_ts, States.state)
    with session_scope(hass=hass, read_only=True) as session:
        metadata_id = get_instance(hass).states_meta_manager.get(entity_id, session, False)
        if metadata_id is None:
            return [], False, None
        found = session.execute(
            select(*columns)
            .where(States.metadata_id == metadata_id, changed, States.last_updated_ts >= start, States.last_updated_ts <= end)
            .order_by(States.last_updated_ts)
            .limit(limit)
        ).all()
        before = session.execute(
            select(*columns)
            .where(States.metadata_id == metadata_id, changed, States.last_updated_ts < start)
            .order_by(States.last_updated_ts.desc())
            .limit(1)
        ).first()
    rows = [_times(row) for row in found]
    return rows, len(found) >= limit, None if before is None else _times(before)


def _times(row: Any) -> tuple[float, float, float, str]:
    """Zapisovalnik hrani last_reported in last_changed samo, kadar se razlikujeta od last_updated."""
    updated = row[0]
    return updated, row[1] or updated, row[2] or updated, row[3]


def _session(hass: HomeAssistant) -> aiohttp.ClientSession:
    return async_get_clientsession(hass)


async def _wait(seconds: float) -> None:
    await asyncio.sleep(seconds)


class Backoff:
    """Čakanje pred ponovno povezavo: prvo, nato dvojno do največ, vsako × naključno od 1 do 2."""

    def __init__(self, first: float, most: float) -> None:
        self.first = self.step = first
        self.most = most

    def next(self) -> float:
        wait = self.step * random.uniform(1, 2)
        self.step = min(self.step * 2, self.most)
        return wait

    def reset(self) -> None:
        self.step = self.first


class Pacer:
    """Kdaj gre katera vrednost. Hitre (moč, faze, napetosti) ob spremembi ali poročilu, največ vsakih `rate` s; števca
    ob spremembi največ vsakih 10 s in najmanj vsakih 150 s, dokler sta na voljo. Na začetku in ob hitrejšem `rate` gre
    vse naenkrat. Čas je čas zanke (monotoni), zato se ga da v testih podati."""

    def __init__(self, keys: list[str] | tuple[str, ...], rate_s: int) -> None:
        self.keys = [key for key in HOUSE_KEYS if key in keys]
        self.fast = [key for key in self.keys if key not in COUNTERS]
        self.counters = [key for key in self.keys if key in COUNTERS]
        self.rate = rate_s
        self.dirty: set[str] = set()
        self.everything = True
        self.last_fast = -math.inf
        self.last: dict[str, float] = {}

    def mark(self, key: str) -> bool:
        """Vrne True, kadar je to nova sprememba (budilka mora preračunati rok)."""
        if key in self.dirty:
            return False
        self.dirty.add(key)
        return True

    def set_rate(self, rate_s: int) -> bool:
        """Nov `rate`; hitrejši pošlje vse naenkrat (vrne True)."""
        faster = rate_s < self.rate
        self.rate = rate_s
        if faster:
            self.everything = True
        return faster

    def due(self, now: float, available: Callable[[str], bool]) -> list[str]:
        if self.everything:
            self.everything = False
            self.dirty.clear()
            self.last_fast = now
            self.last = dict.fromkeys(self.counters, now)
            return list(self.keys)
        out = []
        if any(key in self.dirty for key in self.fast) and now - self.last_fast >= self.rate:
            out = [key for key in self.fast if key in self.dirty]
            self.dirty.difference_update(out)
            self.last_fast = now
        for key in self.counters:
            since = now - self.last.get(key, -math.inf)
            if (key in self.dirty and since >= COUNTER_MIN) or (since >= COUNTER_MAX and available(key)):
                out.append(key)
                self.dirty.discard(key)
                self.last[key] = now
        return [key for key in self.keys if key in out]

    def next_at(self, available: Callable[[str], bool]) -> float | None:
        """Najzgodnejši čas, ko bo kaj za poslati (None: nič, dokler ne pride sprememba)."""
        times = []
        if self.everything:
            return -math.inf
        if any(key in self.dirty for key in self.fast):
            times.append(self.last_fast + self.rate)
        for key in self.counters:
            last = self.last.get(key, -math.inf)
            if key in self.dirty:
                times.append(last + COUNTER_MIN)
            elif available(key):
                times.append(last + COUNTER_MAX)
        return min(times) if times else None


class Line:
    """Povezava enega vira: odpre se s ključem vnosa, pošilja in se po pravilih pogodbe znova poveže ali ustavi."""

    def __init__(
        self, live: Live, meter: str, source: str, url: str, sensors: dict[str, str], since: int | None = None
    ) -> None:
        self.live = live
        self.hass = live.hass
        self.meter = meter
        self.source = source
        self.url = url
        self.sensors = sensors
        # zgodovina moči: sekunda, ko je ta entiteta moči zamenjala drugo (None: prva izbira), in ključ izbire
        self.since = since
        self.pkey = power.key(sensors["p"], since)
        self.offers = False
        self._busy = False
        self._powers: set[asyncio.Task] = set()
        self.keys: dict[str, list[str]] = {}
        for key, entity_id in sensors.items():
            self.keys.setdefault(entity_id, []).append(key)
        self.task: asyncio.Task | None = None
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.connected = False
        self.closing = False
        self.pacer = Pacer(list(sensors), RATE_HOUSE if source == HOUSE else RATE_DEVICE)
        self._send_lock = asyncio.Lock()
        self._wake = asyncio.Event()

    @property
    def name(self) -> str:
        return f"{self.meter}/{self.source}"

    def start(self) -> None:
        self.task = self.live.link.entry.async_create_background_task(
            self.hass, self._async_run(), f"{DOMAIN} live {self.name}"
        )

    async def async_stop(self) -> None:
        """Zapre povezavo s 1000 in konča nalogo; čakanje ali odpiranje prekine."""
        self.closing = True
        ws = self.ws
        if ws is not None and not ws.closed:
            with suppress(Exception):
                async with asyncio.timeout(CLOSE_TIMEOUT):
                    await ws.close()
        task = self.task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait([task], timeout=CLOSE_TIMEOUT)

    async def _async_run(self) -> None:
        try:
            await self._async_loop()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            # samo vrsta napake: besedilo napak aiohttp vsebuje naslov
            _LOGGER.warning("Live line %s stopped: %s", self.name, type(err).__name__)
        finally:
            self.connected = False

    async def _async_loop(self) -> None:
        fast, slow = Backoff(*FAST), Backoff(*SLOW)
        stale: str | None = None
        retried = False
        while not self.closing:
            try:
                token = await api._async_valid_token(self.hass, self.live.link, stale=stale)  # noqa: SLF001
            except (aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.debug("Live line %s: no key (%s)", self.name, type(err).__name__)
                await _wait(fast.next())
                continue
            stale = None
            if token is None:
                _LOGGER.warning("Live line %s stopped: porabim.com refused the key", self.name)
                return
            try:
                async with asyncio.timeout(OPEN_TIMEOUT):
                    ws = await _session(self.hass).ws_connect(self.url, headers=await self._async_headers(token))
            except aiohttp.WSServerHandshakeError as err:
                status = err.status
                if status != 401:
                    # osvežitev velja za zaporedne 401; drug odgovor vmes jo spet dovoli
                    retried = False
                if status == 401 and not retried:
                    # 401 token_expired in 401 unauthorized se ne ločita (aiohttp ne da telesa): ena osvežitev in en poskus
                    _LOGGER.debug("Live line %s: key refused, refreshing it once", self.name)
                    retried, stale = True, token
                    continue
                if status in (401, 403):
                    _LOGGER.warning("Live line %s stopped until connected again: porabim.com answered %s", self.name, status)
                    return
                if status == 404:
                    _LOGGER.warning("Live line %s stopped: porabim.com no longer knows its address", self.name)
                    await self.live.async_forget(self)
                    return
                if status == 429:
                    wait = TOO_MANY * random.uniform(1, 2)
                elif status == 503:
                    wait = slow.next()
                else:
                    wait = fast.next()
                _LOGGER.debug("Live line %s: porabim.com answered %s, again in %.0f s", self.name, status, wait)
                await _wait(wait)
                continue
            except (aiohttp.ClientError, TimeoutError, OSError) as err:
                wait = fast.next()
                _LOGGER.debug("Live line %s: cannot connect (%s), again in %.0f s", self.name, type(err).__name__, wait)
                await _wait(wait)
                continue
            retried = False
            opened = time.monotonic()
            code = await self._async_serve(ws)
            if time.monotonic() - opened >= LIVED:
                fast.reset()
                slow.reset()
            if self.closing:
                return
            if code == 4001:
                _LOGGER.warning("Live line %s stopped: another Home Assistant took its address", self.name)
                await self.live.async_replaced(self)
                return
            if code == 4002:
                _LOGGER.warning("Live line %s stopped: removed on porabim.com", self.name)
                await self.live.async_forget(self)
                return
            if code == 4006:
                _LOGGER.warning("Live line %s stopped until connected again: access ended", self.name)
                return
            if code == 4005:
                wait = slow.next()
            else:
                if code in (1007, 1009):
                    _LOGGER.warning("Live line %s: porabim.com refused a frame (%s)", self.name, code)
                wait = fast.next()
            _LOGGER.debug("Live line %s closed (%s), again in %.0f s", self.name, code, wait)
            await _wait(wait)

    async def _async_headers(self, token: str) -> dict[str, str]:
        return {
            "authorization": f"Bearer {token}",
            "x-porabim-client": f"ha/{VERSION}",
            "x-ha-instance": await api.async_instance_hash(self.hass),
        }

    async def _async_serve(self, ws: aiohttp.ClientWebSocketResponse) -> int | None:
        """Odprta povezava: hello, vse vrednosti, nato branje; vrne kodo zaprtja (None: omrežje)."""
        self.ws = ws
        # vsaka povezava začne s privzetim rate; porabim pošlje svojega po hello
        self.pacer = Pacer(list(self.sensors), RATE_HOUSE if self.source == HOUSE else RATE_DEVICE)
        gets: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=GETS)
        entities = list(self.keys)
        unsubs = [
            async_track_state_change_event(self.hass, entities, self._changed),
            async_track_state_report_event(self.hass, entities, self._changed),
        ]
        tasks: list[asyncio.Task] = []
        self._busy = False
        try:
            await self._async_send(ws, json.dumps(hello(self.sensors, self._offer()), separators=(",", ":")))
            await self._async_send(ws, self._reading(self.pacer.due(self.hass.loop.time(), self._available)))
            self.connected = True
            tasks = [
                self.hass.async_create_background_task(self._async_pump(ws), f"{DOMAIN} live {self.name} send"),
                self.hass.async_create_background_task(self._async_answer(ws, gets), f"{DOMAIN} live {self.name} get"),
            ]
            async for msg in ws:
                if msg.type is aiohttp.WSMsgType.TEXT:
                    self._frame(msg.data, gets, ws)
                elif msg.type is aiohttp.WSMsgType.ERROR:
                    break
        except (aiohttp.ClientError, ConnectionError) as err:
            _LOGGER.debug("Live line %s: send failed (%s)", self.name, type(err).__name__)
        finally:
            self.connected = False
            for unsub in unsubs:
                unsub()
            for task in (*tasks, *self._powers):
                task.cancel()
            self._powers.clear()
            if not self.closing and not ws.closed:
                with suppress(Exception):
                    async with asyncio.timeout(CLOSE_TIMEOUT):
                        await ws.close()
            self.ws = None
        return ws.close_code

    @callback
    def _changed(self, event: Event) -> None:
        wake = False
        for key in self.keys.get(event.data["entity_id"], ()):
            wake = self.pacer.mark(key) or wake
        if wake:
            self._wake.set()

    def _available(self, key: str) -> bool:
        state = self.hass.states.get(self.sensors[key])
        return state is not None and number(state.state, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT), key) is not None

    def _reading(self, keys: list[str]) -> str:
        now = time.time()
        frame: dict[str, Any] = {"t": "r"}
        for key in keys:
            frame[key] = reading(self.hass.states.get(self.sensors[key]), key, now)
        return json.dumps(frame, separators=(",", ":"))

    async def _async_send(self, ws: aiohttp.ClientWebSocketResponse, text: str) -> None:
        async with self._send_lock:
            await ws.send_str(text)

    def _offer(self) -> dict[str, Any] | None:
        """Polja hello za zgodovino moči: samo naprava (nikoli hiša) in samo, kadar zapisovalnik piše njeno moč."""
        self.offers = self.source != HOUSE and power.offered(self.hass, self.sensors["p"])
        if not self.offers:
            return None
        found: dict[str, Any] = {"phist": power.VERSION, "pkey": self.pkey}
        if self.since is not None:
            found["pfrom"] = self.since
        return found

    def _frame(
        self, data: str, gets: asyncio.Queue[dict[str, Any]], ws: aiohttp.ClientWebSocketResponse | None = None
    ) -> None:
        """Sporočilo porabim: get, pget in rate; pong, neznane vrste, polja in ne-JSON se prezrejo."""
        if data == "pong":
            return
        try:
            frame = json.loads(data)
        except (ValueError, RecursionError):
            return
        if not isinstance(frame, dict):
            return
        if frame.get("t") == "rate":
            if (seconds := rate(frame.get("s"))) is not None:
                self.pacer.set_rate(seconds)
                self._wake.set()
        elif frame.get("t") == "get":
            if "id" not in frame or not _finite(frame.get("from")) or not _finite(frame.get("to")):
                return
            try:
                gets.put_nowait(frame)
            except asyncio.QueueFull:
                _LOGGER.debug("Live line %s: too many history requests, one dropped", self.name)
        elif frame.get("t") == "pget" and ws is not None:
            if (ask := power.request(frame)) is None:
                return
            if len(self._powers) >= PGETS:
                _LOGGER.debug("Live line %s: too many power history requests, one dropped", self.name)
                return
            task = self.hass.async_create_background_task(
                self._async_power(ws, *ask), f"{DOMAIN} live {self.name} pget"
            )
            self._powers.add(task)
            task.add_done_callback(self._powers.discard)

    async def _async_pump(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Pošilja vrednosti, ko jih Pacer dovoli, in ping vsakih 15 s; ena budilka za najbližji rok."""
        loop = self.hass.loop
        ping_at = loop.time() + PING
        try:
            while True:
                self._wake.clear()
                now = loop.time()
                if now >= ping_at:
                    await self._async_send(ws, "ping")
                    ping_at = now + PING
                if keys := self.pacer.due(now, self._available):
                    await self._async_send(ws, self._reading(keys))
                deadline = self.pacer.next_at(self._available)
                deadline = ping_at if deadline is None else min(deadline, ping_at)
                with suppress(TimeoutError):
                    async with asyncio.timeout_at(deadline):
                        await self._wake.wait()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Live line %s: sending stopped (%s)", self.name, type(err).__name__)

    async def _async_answer(self, ws: aiohttp.ClientWebSocketResponse, gets: asyncio.Queue[dict[str, Any]]) -> None:
        """Odgovori na get po vrsti, enega naenkrat; branje in vrednosti tečejo medtem naprej."""
        while True:
            frame = await gets.get()
            try:
                text = await self._async_span(frame)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Live line %s: history not read (%s)", self.name, type(err).__name__)
                continue
            try:
                await self._async_send(ws, text)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Live line %s: history not sent (%s)", self.name, type(err).__name__)
                return

    async def _async_power(
        self, ws: aiohttp.ClientWebSocketResponse, ident: int, pkey: str, start: Any, end: Any
    ) -> None:
        """pspan za pget: energija in pokrite sekunde po četrt urah iz zapisane moči te naprave, ali koda napake. Teče
        ob get in ob vrednostih; odgovor gre samo na povezavo, ki je vprašala."""
        answer: dict[str, Any] = {"t": "pspan", "id": ident, "pkey": pkey, "from": start, "to": end}
        if not self.offers:
            answer["error"] = "unavailable"
        elif pkey != self.pkey:
            answer["error"] = "changed"
        elif (span := power.bounds(start, end, time.time())) is None:
            answer["error"] = "invalid"
        elif self._busy:
            answer["error"] = "busy"
        else:
            self._busy = True
            try:
                answer.update(await power.async_read(self.hass, self.sensors["p"], *span, self.since))
            except power.Refused as err:
                answer["error"] = err.code
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Live line %s: power history not read (%s)", self.name, type(err).__name__)
                answer["error"] = "unavailable"
            finally:
                self._busy = False
        try:
            await self._async_send(ws, json.dumps(answer, separators=(",", ":")))
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Live line %s: power history not sent (%s)", self.name, type(err).__name__)

    async def _async_span(self, frame: dict[str, Any]) -> str:
        """span za get (pogodba v2.3): stanja števcev iz zapisovalnika v [from, to], po straneh z next."""
        start, end = float(frame["from"]), float(frame["to"])
        counters = [key for key in COUNTERS if key in self.sensors]
        series: dict[str, list[Row]] = {key: [] for key in counters}
        more: dict[str, bool] = {}
        if "recorder" in self.hass.config.components and start <= end:
            from homeassistant.components.recorder import get_instance  # noqa: PLC0415

            instance = get_instance(self.hass)
            for key in counters:
                entity_id = self.sensors[key]
                found, more[key], before = await instance.async_add_executor_job(
                    _history, self.hass, entity_id, start, end, ROWS + 1
                )
                state = self.hass.states.get(entity_id)
                unit = None if state is None else state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
                rows: list[Row] = []
                if before is not None:
                    updated, reported, changed, value = self._live(before, state)
                    if reported >= start:
                        rows.append((updated, reported, changed, number(value, unit, key), False))
                for row in found:
                    updated, reported, changed, value = self._live(row, state)
                    rows.append((updated, reported, changed, number(value, unit, key), True))
                series[key] = rows
        points = ROWS
        while True:
            sent, after = page(series, more, points)
            text = json.dumps({"t": "span", "id": frame["id"], **sent, "next": after}, separators=(",", ":"))
            # najmanj 2: stanje z dvema točkama mora iti v odgovor, sicer bi bil next enak from
            if len(text.encode()) <= FRAME_MAX or points <= 2:
                return text
            points //= 2

    @staticmethod
    def _live(row: tuple[float, float, float, str], state: State | None) -> tuple[float, float, float, str]:
        """Zapisovalnik zapiše last_reported zadnjega stanja šele ob naslednji spremembi: stanje, ki še velja (isti
        last_changed kot stanje zdaj; nikoli po last_updated, ki se premakne tudi ob spremembi atributov), vzame
        last_reported iz stanja zdaj."""
        updated, reported, changed, value = row
        if state is not None and abs(state.last_changed_timestamp - changed) < 0.001:
            reported = max(reported, state.last_reported_timestamp)
        return updated, reported, changed, value


class Live:
    """Viri enega vnosa in njihove povezave. Shranjeni v svoji shrambi, ne v možnostih vnosa (sprememba možnosti vnos
    naloži znova); live_set in live_del spremenita samo svoj vir."""

    def __init__(self, hass: HomeAssistant, link: api.PorabimLink) -> None:
        self.hass = hass
        self.link = link
        self.store = store(hass, link.entry.entry_id)
        # merilno mesto → vir → {"sensors", "url", "replaced"} in pri napravi "since", ko je moč zamenjala drugo entiteto
        self.meters: dict[str, dict[str, dict[str, Any]]] = {}
        self.lines: dict[tuple[str, str], Line] = {}
        self.running = False
        self._lock = asyncio.Lock()

    async def async_load(self) -> None:
        data = await self.store.async_load()
        meters = data.get("meters") if isinstance(data, dict) else None
        for meter, item in (meters if isinstance(meters, dict) else {}).items():
            sources = item.get("sources") if isinstance(item, dict) else None
            for source, saved in (sources if isinstance(sources, dict) else {}).items():
                if not valid_source(source) or not isinstance(saved, dict):
                    continue
                sensors = saved.get("sensors")
                keys = HOUSE_KEYS if source == HOUSE else DEVICE_KEYS
                if (
                    not isinstance(sensors, dict)
                    or not REQUIRED <= sensors.keys() <= set(keys)
                    or not all(isinstance(entity_id, str) for entity_id in sensors.values())
                ):
                    continue
                self.meters.setdefault(meter, {})[source] = {
                    "sensors": {key: sensors[key] for key in keys if key in sensors},
                    "url": saved.get("url") if isinstance(saved.get("url"), str) else None,
                    "replaced": saved.get("replaced") is True,
                }
                since = saved.get("since")
                if source != HOUSE and isinstance(since, int) and not isinstance(since, bool) and since > 0:
                    self.meters[meter][source]["since"] = since

    def get(self) -> dict[str, Any]:
        """Odgovor live_get: brez naslova, samo ali ga vir ima in ali je njegova povezava odprta."""
        return {
            "v": 1,
            "meters": {
                meter: {
                    "sources": {
                        source: {
                            "sensors": dict(saved["sensors"]),
                            "url": bool(saved["url"]),
                            "connected": (line := self.lines.get((meter, source))) is not None and line.connected,
                        }
                        for source, saved in sources.items()
                    }
                }
                for meter, sources in self.meters.items()
            },
        }

    @callback
    def start(self) -> None:
        """Ob zagonu Home Assistanta ali vnosa: vsak vir z naslovom dobi svojo povezavo."""
        self.running = True
        for meter, sources in self.meters.items():
            for source in sources:
                self._start(meter, source)

    def _start(self, meter: str, source: str) -> None:
        saved = self.meters[meter][source]
        # naslov drugega porabim (spremenljivka okolja za razvoj) se ne odpre: ključ gre samo na svoj porabim
        if not self.running or saved["replaced"] or not valid_url(saved["url"]):
            return
        line = Line(self, meter, source, saved["url"], dict(saved["sensors"]), saved.get("since"))
        self.lines[(meter, source)] = line
        line.start()

    async def async_stop(self) -> None:
        self.running = False
        lines = list(self.lines.values())
        self.lines.clear()
        await asyncio.gather(*(line.async_stop() for line in lines))

    async def _async_stop_line(self, meter: str, source: str) -> None:
        if (line := self.lines.pop((meter, source), None)) is not None:
            await line.async_stop()

    async def async_set(self, meter: str, source: str, sensors: dict[str, str], url: str | None) -> bool:
        """Shrani izbiro (in nov naslov) in znova zažene samo povezavo tega vira. False: vir nima naslova."""
        async with self._lock:
            old = self.meters.get(meter, {}).get(source)
            url = url or (old["url"] if old else None)
            if not url:
                return False
            self.meters.setdefault(meter, {})[source] = {"sensors": sensors, "url": url, "replaced": False}
            if source != HOUSE and old is not None:
                # zgodovina moči: ista entiteta obdrži svoj začetek, zamenjana ga dobi zdaj (prej je merila nekaj drugega)
                since = old.get("since") if old["sensors"]["p"] == sensors["p"] else int(time.time())
                if since is not None:
                    self.meters[meter][source]["since"] = since
            await self._async_save()
            await self._async_stop_line(meter, source)
            self._start(meter, source)
            return True

    async def async_delete(self, meter: str, source: str) -> None:
        async with self._lock:
            await self._async_stop_line(meter, source)
            sources = self.meters.get(meter)
            if sources is None or sources.pop(source, None) is None:
                return
            if not sources:
                del self.meters[meter]
            await self._async_save()

    def _current(self, line: Line) -> dict[str, Any] | None:
        """Shranjen vir, če je povezava še njegova (isti naslov); zaprtje starejše povezave se prezre."""
        saved = self.meters.get(line.meter, {}).get(line.source)
        return saved if saved is not None and saved["url"] == line.url else None

    async def async_forget(self, line: Line) -> None:
        """4002 ali 404: porabim naslova ne pozna več. Hiša ga pozabi, naprava se izbriše cela."""
        if (saved := self._current(line)) is None:
            return
        if self.lines.get((line.meter, line.source)) is line:
            del self.lines[(line.meter, line.source)]
        if line.source == HOUSE:
            saved["url"] = None
        else:
            sources = self.meters[line.meter]
            del sources[line.source]
            if not sources:
                del self.meters[line.meter]
        await self._async_save()

    async def async_replaced(self, line: Line) -> None:
        """4001: naslov je odprl drug Home Assistant. Brez ponovne povezave, dokler ne pride live_set (tudi po zagonu)."""
        if (saved := self._current(line)) is None:
            return
        saved["replaced"] = True
        await self._async_save()

    async def _async_save(self) -> None:
        # kopija: shramba piše v drugi niti, viri pa se medtem lahko spremenijo
        data = {
            "meters": {
                meter: {"sources": {source: dict(saved, sensors=dict(saved["sensors"])) for source, saved in sources.items()}}
                for meter, sources in self.meters.items()
            }
        }
        await self.store.async_save(data)
