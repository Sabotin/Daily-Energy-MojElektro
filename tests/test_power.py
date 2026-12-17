"""Zgodovina moči: ključ izbire, meje vprašanja, enote in vsota po četrt urah (brez zapisovalnika)."""

import pytest

from custom_components.daily_energy_mojelektro import power

Q = 900
T0 = 1_768_509_900  # 2026-01-15 20:45:00 UTC
NOW = 1_768_564_800  # 2026-01-16 12:00:00 UTC
US = 1_000_000


def _sum(rows, start=T0, quarters=5, horizon=NOW, since=None, runs=None):
    found = power.Sum(start, start + quarters * Q, horizon, since, [(0, None, False)] if runs is None else runs)
    for row in rows:
        found.feed(*row)
    found.close()
    return found.result()


def test_key_is_stable_and_changes_with_the_selection():
    first = power.key("sensor.vticnica_moc", None)
    assert first == power.key("sensor.vticnica_moc", None) == power.key("sensor.vticnica_moc", 0)
    assert power.KEY.fullmatch(first) and len(first) == 16
    assert "vticnica" not in first
    assert power.key("sensor.druga_moc", None) != first
    # ista entiteta, izbrana znova po zamenjavi, ima drug ključ
    assert power.key("sensor.vticnica_moc", 1_768_500_000) != first


@pytest.mark.parametrize(
    ("frame", "out"),
    [
        ({"id": 7, "pkey": "example1", "from": T0, "to": T0 + Q}, (7, "example1", T0, T0 + Q)),
        ({"id": 7, "pkey": "example1", "from": T0 + 0.5, "to": "x"}, None),
        ({"id": 0, "pkey": "example1", "from": T0, "to": T0 + Q}, None),
        ({"id": 2**53, "pkey": "example1", "from": T0, "to": T0 + Q}, None),
        ({"id": 7.0, "pkey": "example1", "from": T0, "to": T0 + Q}, None),
        ({"id": True, "pkey": "example1", "from": T0, "to": T0 + Q}, None),
        ({"id": "7", "pkey": "example1", "from": T0, "to": T0 + Q}, None),
        ({"pkey": "example1", "from": T0, "to": T0 + Q}, None),
        ({"id": 7, "from": T0, "to": T0 + Q}, None),
        ({"id": 7, "pkey": "", "from": T0, "to": T0 + Q}, None),
        ({"id": 7, "pkey": "a" * 65, "from": T0, "to": T0 + Q}, None),
        ({"id": 7, "pkey": "sensor.x", "from": T0, "to": T0 + Q}, None),
        ({"id": 7, "pkey": "example1", "from": None, "to": T0 + Q}, None),
        ({"id": 7, "pkey": "example1", "from": T0, "to": float("inf")}, None),
        ({"id": 7, "pkey": "example1", "from": T0, "to": True}, None),
    ],
)
def test_request(frame, out):
    assert power.request(frame) == out


@pytest.mark.parametrize(
    ("start", "end", "out"),
    [
        (T0, T0 + 5 * Q, (T0, T0 + 5 * Q)),
        (float(T0), float(T0 + Q), (T0, T0 + Q)),
        (T0 - 100 * Q, T0, (T0 - 100 * Q, T0)),
        (T0 - 101 * Q, T0, None),
        (T0, T0, None),
        (T0 + Q, T0, None),
        (T0 + 1, T0 + Q, None),
        (T0, T0 + Q + 60, None),
        (T0 + 0.5, T0 + Q, None),
        # najdlje 13 dni nazaj: jesenski dan s 25 urami ne pade ven
        (NOW - 13 * 86400, NOW - 13 * 86400 + Q, (NOW - 13 * 86400, NOW - 13 * 86400 + Q)),
        (NOW - 13 * 86400 - Q, NOW - 13 * 86400, None),
        # konec do 900 s pred uro Home Assistanta
        (NOW, NOW + Q, (NOW, NOW + Q)),
        (NOW + Q, NOW + 2 * Q, None),
    ],
)
def test_bounds(start, end, out):
    assert power.bounds(start, end, NOW) == out


@pytest.mark.parametrize(
    ("value", "unit", "out"),
    [
        ("2400", "W", 2400.0),
        ("2.4", "kW", 2400.0),
        ("0", "W", 0.0),
        ("-300", "W", -300.0),
        ("0.0024", "MW", 2400.0),
        ("unavailable", "W", None),
        ("unknown", "W", None),
        (None, "W", None),
        ("on", "W", None),
        ("nan", "W", None),
        ("inf", "kW", None),
        ("2400", None, None),
        ("2400", "kWh", None),
        ("2400", "V", None),
    ],
)
def test_watts(value, unit, out):
    assert power.watts(value, unit) == out


def test_constant_power_fills_whole_quarters():
    # 2,4 kW 75 minut, vmes enkrat znova sporočeno: pet četrt ur po 600 Wh
    rows = [(T0 - 300, None, 0.0), (T0, T0 + 1800, 2400.0), (T0 + 4500, None, 0.0)]
    assert _sum(rows) == ([600, 600, 600, 600, 600], [900, 900, 900, 900, 900])
    # isto v vrsticah vsako minuto
    minute = [(T0 - 300, None, 0.0), *((T0 + 60 * i, None, 2400.0) for i in range(75)), (T0 + 4500, None, 0.0)]
    assert _sum(minute) == ([600, 600, 600, 600, 600], [900, 900, 900, 900, 900])


def test_state_at_the_left_edge_and_changes_inside_a_quarter():
    rows = [(T0 - 7, None, 1000.0), (T0 + 300, None, 2000.0), (T0 + 600, None, 0.0), (T0 + 1000, None, 360.0)]
    wh, sec = _sum(rows, quarters=2)
    # 1000 W 300 s + 2000 W 300 s + 0 W 300 s = 250 Wh; 0 W 100 s + 360 W 800 s = 80 Wh
    assert (wh, sec) == ([250, 80], [900, 900])


def test_no_history_is_all_null():
    assert _sum([], quarters=3) == ([None, None, None], [0, 0, 0])


def test_partial_cover_is_never_scaled_up():
    # prvo stanje 10 minut po začetku: pred njim ni dokaza
    assert _sum([(T0 + 600, None, 1200.0), (T0 + Q, None, 0.0)], quarters=2) == ([100, 0], [300, 900])


def test_measured_zero_has_cover_and_unavailable_has_none():
    rows = [(T0, None, 0.0), (T0 + Q, None, None), (T0 + 2 * Q, None, 0.0)]
    assert _sum(rows, quarters=3) == ([0, None, 0], [900, 0, 900])


def test_power_above_zero_holds_an_hour_after_its_last_write():
    # ena vrstica brez poročil: 3 600 s, potem nič več
    assert _sum([(T0, None, 1000.0)], quarters=6) == ([250, 250, 250, 250, None, None], [900, 900, 900, 900, 0, 0])
    # poročilo pri 30 minutah podaljša za uro od poročila
    assert _sum([(T0, T0 + 1800, 1000.0)], quarters=7) == ([250] * 6 + [None], [900] * 6 + [0])
    # 0 velja, dokler je zapisana
    assert _sum([(T0, None, 0.0)], quarters=6) == ([0] * 6, [900] * 6)


def test_negative_power_counts_as_measured_zero():
    assert _sum([(T0, None, -300.0), (T0 + Q, None, 400.0), (T0 + 2 * Q, None, 0.0)], quarters=2) == ([0, 100], [900, 900])


def test_nothing_across_a_stop_of_home_assistant():
    # tek do T0 + 300, naslednji od T0 + 1500: stanje velja do konca svojega teka, v novem šele od nove vrstice
    runs = [(0, (T0 + 300) * US, False), ((T0 + 1500) * US, None, False)]
    rows = [(T0 - 60, None, 1200.0), (T0 + 1560, None, 1200.0), (T0 + 2 * Q, None, 0.0)]
    assert _sum(rows, quarters=2, runs=runs) == ([100, 80], [300, 240])
    # tudi izmerjena 0 ne gre čez izpad
    rows = [(T0 - 60, None, 0.0), (T0 + 1560, None, 0.0)]
    assert _sum(rows, quarters=2, runs=runs) == ([0, 0], [300, 240])


def test_a_run_that_did_not_close_ends_at_its_last_recorded_state():
    # izpad napajanja: tek se konča z zadnjim stanjem, ki je bilo v njem še zapisano (tu ob vrstici sami), naslednji
    # se začne pri T0 + 1500; zadnja vrstica velja do svojega poročila
    runs = [(0, (T0 - 60) * US, True), ((T0 + 1500) * US, None, False)]
    rows = [(T0 - 60, T0 + 120, 600.0), (T0 + 1560, None, 0.0)]
    assert _sum(rows, quarters=2, runs=runs) == ([20, 0], [120, 240])
    # druga entiteta je pisala še do T0 + 720: do tja velja tudi ta vrstica
    runs = [(0, (T0 + 720) * US, True), ((T0 + 1500) * US, None, False)]
    assert _sum(rows, quarters=2, runs=runs) == ([120, 0], [720, 240])
    # vrstica z naslednico v istem teku velja do nje
    rows = [(T0 - 60, None, 600.0), (T0 + 600, T0 + 660, 0.0), (T0 + 1560, None, 0.0)]
    assert _sum(rows, quarters=2, runs=runs) == ([100, 0], [720, 240])


def test_rows_outside_every_known_run_cover_only_to_their_report():
    assert _sum([(T0, T0 + 90, 400.0)], quarters=1, runs=[]) == ([10], [90])
    assert _sum([(T0, None, 400.0)], quarters=1, runs=[((T0 + 5000) * US, None, False)]) == ([None], [0])


def test_nothing_before_the_selection_and_nothing_after_the_horizon():
    rows = [(T0 - 60, None, 1200.0)]
    assert _sum(rows, quarters=2, since=T0 + 600) == ([100, 300], [300, 900])
    assert _sum(rows, quarters=2, horizon=T0 + 600) == ([200, None], [600, 0])
    assert _sum(rows, quarters=2, horizon=T0 - 5) == ([None, None], [0, 0])


def test_a_quarter_over_the_limit_is_no_evidence():
    assert _sum([(T0, None, 50_000.0), (T0 + Q, None, 50_004.0), (T0 + 2 * Q, None, 0.0)], quarters=2) == ([12500, None], [900, 0])


def test_rounding_once_to_a_tenth_and_whole_seconds_down():
    # 100 W 899,6 s = 24,988… Wh → 25,0; pokritih 899 celih sekund
    assert _sum([(T0 + 0.4, None, 100.0), (T0 + Q, None, 0.0)], quarters=1) == ([25], [899])
    # manj kot sekunda pokritosti ni dokaz
    assert _sum([(T0 + 899.5, None, 100.0), (T0 + Q, None, None)], quarters=1) == ([None], [0])
    assert _sum([(T0, None, 333.5), (T0 + Q, None, 0.0)], quarters=1) == ([83.4], [900])
