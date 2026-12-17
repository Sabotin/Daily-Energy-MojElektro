# Daily Energy for Moj Elektro
# Copyright (c) 2026 Sabotin (https://github.com/Sabotin). All rights reserved.
# Personal, non-commercial use through HACS only. Copying, modifying, sharing or reusing
# any part of this file without written permission is not allowed. See LICENSE.
"""Zgodovina moči naprave: na vprašanje porabim (pget) energija po četrt urah iz stanj zapisovalnika (pspan).

Bere samo entiteto moči, ki je izbrana za napravo; porabim entitete ne more imenovati. Iz Home Assistanta gresta samo
energija (Wh) in pokrite sekunde vsake četrt ure, nikoli stanja ali atributi. Kar ni izmerjeno, ostane prazno: brez
ugibanja čez izpad, nedosegljivo stanje, neznano enoto ali zamenjavo entitete.
"""
from __future__ import annotations

import asyncio
from bisect import bisect_right
from datetime import UTC, datetime
import hashlib
import json
import math
import re
import time
from typing import TYPE_CHECKING, Any

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfPower
from homeassistant.util.unit_conversion import PowerConverter

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

# različica zgodovine moči v hello ("phist")
VERSION = 1
QUARTER = 900
# največ četrt ur v enem vprašanju
QUARTERS = 100
# najdlje nazaj (zapisovalnik privzeto hrani 10 dni)
LOOKBACK = 13 * 86400
# konec vprašanja je lahko toliko pred uro Home Assistanta (uri obeh strani se razlikujeta); po `upto` ni pokrito nič
AHEAD = 900
# moč nad 0 velja največ toliko po svojem zadnjem zapisu; 0 velja, dokler je zapisana
HOLD = 3600
# več kot toliko Wh v četrt ure (50 kW) ni meritev naprave
WH_MAX = 12500
# vrstic stanj v enem branju iz zapisovalnika in največ v enem vprašanju
CHUNK = 1_000
ROWS_MAX = 400_000
# vprašanje, ki čaka na vrsto ali bere dlje, dobi busy
READ_TIMEOUT = 40
KEY = re.compile(r"[A-Za-z0-9]{1,64}")
ID_MAX = 2**53 - 1
US = 1_000_000
_LOCK = f"{DOMAIN}_power"

# tek zapisovalnika: (začetek, konec ali None za tek zdaj, zaprt nepravilno), časi v mikrosekundah; konec nepravilno
# zaprtega teka je zadnje stanje katere koli entitete, zapisano v njem (v bazi stoji začetek naslednjega teka)
Run = tuple[int, int | None, bool]


class Refused(Exception):
    """Vprašanje brez podatkov: koda gre v odgovor (unavailable, busy, toobig)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def key(entity_id: str, since: int | None) -> str:
    """Ključ izbire moči (pkey): 16 znakov sha256 iz id-ja entitete in sekunde, ko je zamenjala drugo (0: prva izbira).
    Isti po ponovnem zagonu, drug ob vsaki zamenjavi; imena entitete porabim ne dobi."""
    return hashlib.sha256(f"p:{entity_id}:{since or 0}".encode()).hexdigest()[:16]


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def request(frame: dict[str, Any]) -> tuple[int, str, Any, Any] | None:
    """id, pkey, from in to vprašanja pget, kot so prišli; None, kadar nanj ni mogoče odgovoriti (se prezre)."""
    ident, pkey, start, end = frame.get("id"), frame.get("pkey"), frame.get("from"), frame.get("to")
    if isinstance(ident, bool) or not isinstance(ident, int) or not 1 <= ident <= ID_MAX:
        return None
    if not isinstance(pkey, str) or KEY.fullmatch(pkey) is None or not _number(start) or not _number(end):
        return None
    return ident, pkey, start, end


def bounds(start: Any, end: Any, now: float) -> tuple[int, int] | None:
    """Meje vprašanja v celih sekundah ali None (invalid): od vključno, do izključno, obe deljivi z 900, 1 do 100 četrt
    ur, začetek največ 13 dni nazaj, konec največ 900 s pred uro Home Assistanta."""
    if start != int(start) or end != int(end):
        return None
    start, end = int(start), int(end)
    if start % QUARTER or end % QUARTER or not 0 < end - start <= QUARTERS * QUARTER:
        return None
    if start < now - LOOKBACK or end > now + AHEAD:
        return None
    return start, end


def watts(value: Any, unit: Any) -> float | None:
    """Zapisano stanje v W iz enote, zapisane z njim; None, kadar ni število ali enota ni enota moči."""
    if value is None or value in (STATE_UNAVAILABLE, STATE_UNKNOWN) or unit not in PowerConverter.VALID_UNITS:
        return None
    try:
        found = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(found):
        return None
    if unit != UnitOfPower.WATT:
        try:
            found = PowerConverter.convert(found, unit, UnitOfPower.WATT)
        except Exception:  # noqa: BLE001
            return None
    return found if math.isfinite(found) else None


def _us(seconds: float) -> int:
    return round(seconds * US)


class Sum:
    """Energija in pokritost po četrt urah [start, end). Vrstice stanj pridejo po času (feed), zadnja s close.

    Vrstica velja od svojega zapisa do naslednje vrstice, a nikoli čez konec teka zapisovalnika, v katerem je zapisana
    (ugasnjen Home Assistant ni meritev). Tek, ki se ni zaprl pravilno (izpad napajanja), se konča z zadnjim stanjem,
    ki ga je zapisovalnik v njem še zapisal: njegova zadnja vrstica velja do tja ali do svojega zadnjega poročila. Moč
    nad 0 velja največ HOLD po zadnjem poročilu (naprava, ki je obmolknila pod obremenitvijo), moč 0 ali manj šteje kot
    izmerjena 0. Stanje, ki ni število, ne pokrije ničesar. Nič pred `since` (zamenjava entitete) in nič po `horizon`
    (ura ob branju)."""

    def __init__(self, start: int, end: int, horizon: int, since: int | None, runs: list[Run]) -> None:
        self.start = start * US
        self.count = (end - start) // QUARTER
        self.horizon = horizon * US
        self.low = max(start, since or start) * US
        self.high = min(end, horizon) * US
        self.runs = sorted(runs)
        self.starts = [run[0] for run in self.runs]
        self.energy = [0.0] * self.count
        self.covered = [0] * self.count
        self.last: tuple[int, int, float | None] | None = None
        self.rows = 0

    def feed(self, updated: float, reported: float | None, value: float | None) -> None:
        at = _us(updated)
        if self.last is not None:
            self._lay(self.last, at)
        self.last = (at, max(at, _us(reported or updated)), value)
        self.rows += 1

    def close(self) -> None:
        if self.last is not None:
            self._lay(self.last, None)
            self.last = None

    def _until(self, at: int, proof: int, following: int | None) -> int:
        index = bisect_right(self.starts, at) - 1
        run = self.runs[index] if index >= 0 else None
        if run is None or (run[1] is not None and at >= run[1]):
            # zunaj znanih tekov: samo do zadnjega poročila
            bound = proof
        elif run[1] is None:
            bound = self.horizon
        elif following is not None and following < run[1]:
            bound = following
        else:
            bound = max(run[1], proof) if run[2] else run[1]
        return bound if following is None else min(bound, following)

    def _lay(self, row: tuple[int, int, float | None], following: int | None) -> None:
        at, proof, value = row
        if value is None:
            return
        until = self._until(at, proof, following)
        if value > 0:
            until = min(until, proof + HOLD * US)
        begin, until = max(at, self.low), min(until, self.high)
        if until <= begin:
            return
        value = max(value, 0.0)
        quarter = QUARTER * US
        index = (begin - self.start) // quarter
        while begin < until:
            edge = min(until, self.start + (index + 1) * quarter)
            self.energy[index] += value * (edge - begin)
            self.covered[index] += edge - begin
            begin = edge
            index += 1

    def result(self) -> tuple[list[float | int | None], list[int]]:
        """wh (na desetinko, enkrat zaokroženo) in sec (cele pokrite sekunde, navzdol); brez pokritosti null in 0."""
        wh: list[float | int | None] = []
        sec: list[int] = []
        for energy, covered in zip(self.energy, self.covered, strict=True):
            seconds = covered // US
            found = round(energy / US / 3600, 1)
            if seconds == 0 or found > WH_MAX:
                wh.append(None)
                sec.append(0)
                continue
            wh.append(int(found) if found.is_integer() else found)
            sec.append(seconds)
        return wh, sec


def _stamp(found: datetime | None) -> int | None:
    """Čas teka iz zapisovalnika (brez pasu je UTC) v mikrosekundah."""
    if found is None:
        return None
    return _us((found if found.tzinfo else found.replace(tzinfo=UTC)).timestamp())


class _Read:
    """Eno branje: stanje med kosi (kazalec, enote po atributih, vsota). Uporablja ga samo izvajalec zapisovalnika."""

    def __init__(
        self, entity_id: str, start: int, end: int, horizon: int, since: int | None, live: tuple[float, float] | None
    ) -> None:
        self.entity_id = entity_id
        self.start = start
        self.end = end
        self.horizon = horizon
        self.since = since
        self.live = live
        self.metadata_id: int | None = None
        self.sum: Sum | None = None
        self.cursor: tuple[float, int] | None = None
        self.units: dict[int | None, Any] = {None: None}

    def _feed(self, session: Any, rows: list[Any]) -> None:
        from sqlalchemy import select  # noqa: PLC0415

        from homeassistant.components.recorder.db_schema import StateAttributes  # noqa: PLC0415

        assert self.sum is not None
        missing = {row[4] for row in rows} - self.units.keys()
        if missing:
            for attributes_id, shared in session.execute(
                select(StateAttributes.attributes_id, StateAttributes.shared_attrs).where(
                    StateAttributes.attributes_id.in_(missing)
                )
            ).all():
                try:
                    attributes = json.loads(shared) if shared else {}
                except ValueError:
                    attributes = {}
                unit = attributes.get(ATTR_UNIT_OF_MEASUREMENT) if isinstance(attributes, dict) else None
                self.units[attributes_id] = unit
            for attributes_id in missing - self.units.keys():
                self.units[attributes_id] = None
        for _, updated, reported, value, attributes_id in rows:
            if self.live is not None and abs(self.live[0] - updated) < 0.001:
                # zapisovalnik zapiše last_reported stanja, ki še velja, šele ob naslednji spremembi
                reported = max(reported or updated, self.live[1])
            self.sum.feed(updated, reported, watts(value, self.units[attributes_id]))

    def chunk(self, hass: HomeAssistant) -> bool:
        """Naslednji kos vrstic v vsoto; True, ko je prebrano vse. Teče v izvajalcu zapisovalnika."""
        from sqlalchemy import and_, func, or_, select  # noqa: PLC0415

        from homeassistant.components.recorder import get_instance  # noqa: PLC0415
        from homeassistant.components.recorder.db_schema import RecorderRuns, States  # noqa: PLC0415
        from homeassistant.components.recorder.util import session_scope  # noqa: PLC0415

        columns = (States.state_id, States.last_updated_ts, States.last_reported_ts, States.state, States.attributes_id)
        with session_scope(hass=hass, read_only=True) as session:
            if self.sum is None:
                runs: list[Run] = []
                for began, ended, crashed in session.execute(
                    select(RecorderRuns.start, RecorderRuns.end, RecorderRuns.closed_incorrect)
                ).all():
                    first, last = _stamp(began), _stamp(ended)
                    if first is None:
                        continue
                    if crashed and last is not None and last > self.start * US and first < self.end * US:
                        # izpad: v bazi je konec teka začetek naslednjega; zares je tekel do zadnjega zapisanega stanja
                        newest = session.execute(
                            select(func.max(States.last_updated_ts)).where(
                                States.last_updated_ts >= first / US, States.last_updated_ts < last / US
                            )
                        ).scalar()
                        last = first if newest is None else min(last, _us(newest))
                    runs.append((first, last, bool(crashed)))
                self.sum = Sum(self.start, self.end, self.horizon, self.since, runs)
                self.metadata_id = get_instance(hass).states_meta_manager.get(self.entity_id, session, False)
                if self.metadata_id is None:
                    return True
                # stanje, ki velja ob začetku
                before = session.execute(
                    select(*columns)
                    .where(States.metadata_id == self.metadata_id, States.last_updated_ts < self.start)
                    .order_by(States.last_updated_ts.desc(), States.state_id.desc())
                    .limit(1)
                ).first()
                if before is not None:
                    self._feed(session, [before])
                self.cursor = (float(self.start), -1)
            assert self.cursor is not None
            at, state_id = self.cursor
            rows = session.execute(
                select(*columns)
                .where(
                    States.metadata_id == self.metadata_id,
                    States.last_updated_ts < self.end,
                    or_(
                        States.last_updated_ts > at,
                        and_(States.last_updated_ts == at, States.state_id > state_id),
                    )
                    if state_id >= 0
                    else States.last_updated_ts >= at,
                )
                .order_by(States.last_updated_ts, States.state_id)
                .limit(CHUNK)
            ).all()
            self._feed(session, rows)
            if len(rows) >= CHUNK:
                self.cursor = (rows[-1][1], rows[-1][0])
                return False
            # prva vrstica za koncem pove, do kdaj velja zadnja pred njim
            after = session.execute(
                select(*columns)
                .where(States.metadata_id == self.metadata_id, States.last_updated_ts >= self.end)
                .order_by(States.last_updated_ts, States.state_id)
                .limit(1)
            ).first()
            if after is not None:
                self._feed(session, [after])
            return True


def offered(hass: HomeAssistant, entity_id: str) -> bool:
    """Zgodovina moči je na voljo: zapisovalnik teče in entitete ne izpušča."""
    if "recorder" not in hass.config.components:
        return False
    from homeassistant.components.recorder import get_instance  # noqa: PLC0415

    allowed = getattr(get_instance(hass), "entity_filter", None)
    return allowed is None or bool(allowed(entity_id))


async def async_read(hass: HomeAssistant, entity_id: str, start: int, end: int, since: int | None) -> dict[str, Any]:
    """wh, sec in upto za četrt ure [start, end) izbrane entitete moči. Eno branje naenkrat v vsem Home Assistantu, vse
    iz baze v izvajalcu zapisovalnika (nikoli v zanki dogodkov)."""
    if "recorder" not in hass.config.components:
        raise Refused("unavailable")
    from homeassistant.components.recorder import get_instance  # noqa: PLC0415

    instance = get_instance(hass)
    lock: asyncio.Lock = hass.data.setdefault(_LOCK, asyncio.Lock())
    try:
        async with asyncio.timeout(READ_TIMEOUT), lock:
            # vse, kar je bilo zapisano do te sekunde, je po tem čakanju v bazi; po njej odgovor ne pokrije ničesar
            horizon = int(time.time())
            state = hass.states.get(entity_id)
            live = None if state is None else (state.last_updated_timestamp, state.last_reported_timestamp)
            await instance.async_block_till_done()
            read = _Read(entity_id, start, end, horizon, since, live)
            while not await instance.async_add_executor_job(read.chunk, hass):
                assert read.sum is not None
                if read.sum.rows > ROWS_MAX:
                    raise Refused("toobig")
    except TimeoutError:
        raise Refused("busy") from None
    assert read.sum is not None
    read.sum.close()
    wh, sec = read.sum.result()
    return {"wh": wh, "sec": sec, "upto": horizon}
