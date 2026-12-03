"""The reserve the plant reports keeping (``Inputs.reserve_soc``).

A plant may keep a reserve above its configured one, and change it itself: in winter,
when PV cannot fill the battery, it holds a backup reserve for a grid outage, and only
what lies above it is cycled. Where the plant reports that reserve, it is the battery's
floor for the whole run, so the battery offers only what it holds above it; PV it does
not use at once still charges the battery. Given and unknown, it is the ``reserve_soc``
cause (R-7).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from microgrid.engine import (
    Cause,
    Engine,
    EngineConfig,
    Inputs,
    LiveReading,
    Pricing,
    Served,
    Valuation,
    ValuationKind,
)
from microgrid.engine import series as ts
from microgrid.engine.extend import SlotFlow
from microgrid.plant import Plant, PlantConfig
from microgrid.plant.examples import example_mapping, example_plant
from test_battery_reserve import BERLIN, HOUR, MIN, NOW, _battery_kw, _config, _inputs, _meters

#: The example plant's configured reserve is 0.1, its capacity 12 kWh; it reports
#: keeping 0.4 back, and holds 0.45.
REPORTED = 0.4
SOC = 0.45


def _reserve(value: float | None, at: datetime = NOW) -> ts.Series[float]:
    return ts.Series.of([(at - 6 * HOUR, value)], known_until=at)


def _with(reserve: ts.Series[float] | None, soc: float = SOC) -> Inputs:
    return replace(_inputs(soc=soc), reserve_soc=reserve)


def _lowest_soc(engine: Engine, inputs: Inputs) -> float:
    """The lowest SOC the run projects in any scenario."""
    valuation = engine.value(inputs, at=NOW)
    assert valuation.model is not None
    return min(
        flow.soc_end
        for trace in valuation.model.flows
        for flow in trace
        if flow.soc_end is not None
    )


def test_the_battery_offers_only_what_it_holds_above_the_reported_reserve() -> None:
    """At 45 % against a reported 40 %, the battery has 0.6 kWh to give, not the 4.2 kWh
    above the configured 10 %: the run is the one on a plant keeping 40 %, it never
    projects the battery below 40 %, fewer slots are the battery's, and nothing is
    degraded."""
    config = _config()
    engine = Engine(config)
    blind = engine.value(_with(None), at=NOW)
    reported = engine.value(_with(_reserve(REPORTED)), at=NOW)
    assert reported.kind is ValuationKind.STORED_VALUE_V1
    assert reported.degraded == ()
    assert reported.inputs[Cause.RESERVE_SOC].usable
    assert reported.inputs[Cause.RESERVE_SOC].as_of == NOW - 6 * HOUR
    assert Cause.RESERVE_SOC not in blind.inputs

    held = Engine(replace(config, plant=config.plant.with_reserve(REPORTED)))
    expected = held.value(_with(None), at=NOW)
    assert [s.marginal_cost for s in reported.slots] == [s.marginal_cost for s in expected.slots]
    assert [s.supply for s in reported.slots] == [s.supply for s in expected.slots]

    assert _lowest_soc(engine, _with(_reserve(REPORTED))) == pytest.approx(REPORTED)
    assert _lowest_soc(engine, _with(None)) < REPORTED - 0.1

    def battery_slots(valuation: Valuation) -> int:
        return sum(s.regime == "battery" for s in valuation.slots)

    assert battery_slots(reported) < battery_slots(blind)


@pytest.mark.parametrize("reserve", [0.0, 0.05, 0.1])
def test_a_reported_reserve_at_or_below_the_configured_one_changes_nothing(
    reserve: float,
) -> None:
    engine = Engine(_config())
    blind = engine.value(_with(None), at=NOW)
    reported = engine.value(_with(_reserve(reserve)), at=NOW)
    assert reported.degraded == ()
    assert [s.marginal_cost for s in reported.slots] == [s.marginal_cost for s in blind.slots]
    assert [s.supply for s in reported.slots] == [s.supply for s in blind.slots]


def test_a_reserve_given_in_percent_by_mistake_is_unknown() -> None:
    """A reserve beyond 0-1 (40 passed for 0.4) is unknown, as an SOC would be."""
    valuation = Engine(_config()).value(_with(_reserve(40.0)), at=NOW)
    assert valuation.kind is ValuationKind.FALLBACK_IMPORT
    assert Cause.RESERVE_SOC in valuation.degraded


@pytest.mark.parametrize(
    "reserve",
    [
        _reserve(None),  # the entity unavailable
        ts.Series.of([(NOW - 6 * HOUR, REPORTED)], known_until=NOW - HOUR),  # gone quiet
        ts.Series.of([], known_until=NOW),  # nothing read yet
    ],
)
def test_a_reserve_given_and_unknown_falls_back(reserve: ts.Series[float]) -> None:
    """Given, the reserve is an input like the SOC: unknown, the battery may hold back
    anything, so the valuation is the import price (R-7)."""
    valuation = Engine(_config()).value(_with(reserve), at=NOW)
    assert valuation.kind is ValuationKind.FALLBACK_IMPORT
    assert valuation.degraded == (Cause.RESERVE_SOC,)
    assert not valuation.inputs[Cause.RESERVE_SOC].usable


@pytest.mark.parametrize("reserve", [0.95, 1.0])
def test_a_reserve_at_saturation_keeps_everything(reserve: float) -> None:
    """A reserve at or above saturation keeps all the battery holds: it offers
    nothing."""
    valuation = Engine(_config()).value(_with(_reserve(reserve), soc=0.95), at=NOW)
    assert valuation.kind is ValuationKind.STORED_VALUE_V1
    for slot in valuation.slots:
        assert _battery_kw(slot.supply) == pytest.approx(0.0, abs=1e-6)
        assert slot.regime == "import"


def test_surplus_pv_still_charges_the_battery_above_the_reserve() -> None:
    """At the reported reserve on a bright day, PV the house does not use charges the
    battery, which then serves the house down to the reserve again: the room above
    the reserve is the plant's to cycle."""
    bright = ts.Quantiles({0.1: 2.5, 0.5: 3.0, 0.9: 3.5})
    midday = NOW.replace(hour=11)  # 12:03 CET
    inputs = replace(
        _inputs(soc=REPORTED, at=midday),
        pv=ts.Series.of(
            [
                (
                    midday - HOUR,
                    ts.Forecast(
                        tuple(
                            ts.Interval(
                                midday.replace(minute=0, second=0) - HOUR + i * 30 * MIN,
                                midday.replace(minute=0, second=0) - HOUR + (i + 1) * 30 * MIN,
                                bright,
                            )
                            for i in range(4)
                        ),
                        midday - HOUR,
                        "test",
                    ),
                )
            ],
            known_until=midday + HOUR,
        ),
        reserve_soc=_reserve(REPORTED, midday),
    )
    valuation = Engine(_config()).value(inputs, at=midday)
    assert valuation.kind is ValuationKind.STORED_VALUE_V1
    assert valuation.model is not None
    first = valuation.model.flows[0][0]
    assert first.pv_to_battery > 1.0
    assert first.soc_end is not None and first.soc_end > REPORTED
    assert valuation.slots[0].regime not in ("export", "curtail")


def test_a_plant_without_a_battery_takes_no_reserve() -> None:
    config = EngineConfig(plant=Plant(example_plant("pv_only", BERLIN)), horizon=6 * HOUR)
    inputs = replace(
        _inputs(), soc=None, dispatch_as_modelled=None, lots=None, reserve_soc=_reserve(0.4)
    )
    with pytest.raises(ValueError, match="reserve"):
        Engine(config).value(inputs, at=NOW)


def test_the_live_value_falls_back_when_the_reserve_goes_unknown() -> None:
    engine = Engine(_config())
    valuation = engine.value(_with(_reserve(REPORTED)), at=NOW)
    later = NOW + 10 * MIN
    meters = _meters(battery_kw=-0.6, grid_kw=0.0, at=later)
    live_inputs = Inputs(
        prices=None,
        soc=ts.Series.of([(later - 2 * MIN, SOC)], known_until=later),
        dispatch_as_modelled=ts.Series.of([(later - 3 * HOUR, True)], known_until=later),
        meters=meters,
        measured_load=ts.Series.of([(later - 30 * MIN, 0.6)], known_until=later),
        reserve_soc=ts.Series.of(
            [(NOW - 6 * HOUR, REPORTED), (later - MIN, None)], known_until=later
        ),
    )
    live = engine.live(live_inputs, at=later, valuation=valuation, valid_until=NOW + HOUR)
    assert live.kind is ValuationKind.FALLBACK_IMPORT
    assert Cause.RESERVE_SOC in live.degraded
    assert live.marginal_cost == live.p_import

    known = replace(live_inputs, reserve_soc=_reserve(REPORTED, later))
    value = engine.live(known, at=later, valuation=valuation, valid_until=NOW + HOUR)
    assert value.kind is ValuationKind.STORED_VALUE_V1
    assert value.degraded == ()


def test_the_live_value_follows_the_reserve_the_plant_reports_now() -> None:
    """The plant drops its reserve after the issue: the live value runs on the plant
    keeping the reserve it reports now, so the battery serves the house again."""
    engine = Engine(_config())
    # Issued with the battery at the reported reserve: nothing above it to give.
    valuation = engine.value(_with(_reserve(REPORTED), soc=REPORTED), at=NOW)
    assert valuation.slots[0].regime == "import"
    later = NOW + 10 * MIN

    def live_at(reserve: float) -> Served:
        inputs = Inputs(
            prices=None,
            soc=ts.Series.of([(later - 2 * MIN, REPORTED)], known_until=later),
            dispatch_as_modelled=ts.Series.of([(later - 3 * HOUR, True)], known_until=later),
            meters=_meters(battery_kw=-0.6, grid_kw=0.0, at=later),
            measured_load=ts.Series.of([(later - 30 * MIN, 0.6)], known_until=later),
            reserve_soc=_reserve(reserve, later),
        )
        value = engine.live(inputs, at=later, valuation=valuation, valid_until=NOW + HOUR)
        assert value.kind is ValuationKind.STORED_VALUE_V1
        return Served.BATTERY if value.regime == "battery" else Served.GRID

    assert live_at(REPORTED) is Served.GRID
    assert live_at(0.1) is Served.BATTERY


def _tapering_config() -> EngineConfig:
    """The example plant counting full at 95 %: its measured SOC goes above that."""
    mapping = example_mapping("ac_coupled_hybrid", BERLIN)
    battery = mapping["battery"]
    assert isinstance(battery, dict)
    battery["saturation_soc"] = 0.95
    plant = Plant(PlantConfig.from_mapping(mapping, tz=BERLIN))
    return EngineConfig(plant=plant, pricing=Pricing(scenarios=3), horizon=6 * HOUR)


@pytest.mark.parametrize("soc", [0.95, 0.97, 1.0])
@pytest.mark.parametrize("reserve", [0.96, 1.0])
def test_a_reserve_above_saturation_offers_nothing_above_saturation(
    soc: float, reserve: float
) -> None:
    """A reserve the model cannot take as it stands (above saturation) leaves the
    battery nothing to give, however far the SOC lies above saturation."""
    valuation = Engine(_tapering_config()).value(
        replace(_inputs(soc=soc), reserve_soc=_reserve(reserve)), at=NOW
    )
    assert valuation.kind is ValuationKind.STORED_VALUE_V1
    for slot in valuation.slots:
        assert _battery_kw(slot.supply) == pytest.approx(0.0, abs=1e-6)
        assert slot.regime == "import"
        assert slot.marginal_cost == pytest.approx(slot.p_import)


def _reading(at: datetime, soc: float, reserve: float | None = None) -> LiveReading:
    """The battery serving the house's 0.6 kW."""
    return LiveReading(
        at=at,
        load_kw=0.6,
        soc=soc,
        dispatch_as_modelled=True,
        meters={"pv": 0.2, "grid": 0.0, "battery": -0.6},
        reserve_soc=reserve,
    )


def test_a_released_hold_returns_to_the_reported_reserve_not_the_configured_one() -> None:
    """The valuation ran on a hold at 60 % the meters showed, over a reported 40 %.
    Once the meters show the battery serving again, a live value not given the reserve
    returns to the plant keeping 40 %, not the plant file's 10 %: at 38 % it imports."""
    engine = Engine(_config())
    held = _inputs(_meters(battery_kw=0.0, grid_kw=0.6), soc=0.6)
    valuation = engine.value(replace(held, reserve_soc=_reserve(REPORTED)), at=NOW)
    assert Cause.BATTERY_RESERVE in valuation.degraded
    session = engine.live_session()
    for k in range(11):
        value = session.update(_reading(NOW + k * MIN, 0.38), valuation, NOW + HOUR)
    assert value.kind is ValuationKind.STORED_VALUE_V1
    assert value.regime == "import"
    assert value.marginal_cost == value.p_import


def test_a_session_reads_the_reserve_it_is_opened_for() -> None:
    engine = Engine(_config())
    valuation = engine.value(_with(_reserve(REPORTED), soc=REPORTED), at=NOW)
    session = engine.live_session(reserve=True)
    for k in range(11):
        value = session.update(_reading(NOW + k * MIN, 0.38, 0.1), valuation, NOW + HOUR)
    # The plant dropped its reserve to the configured 10 %: the battery serves again.
    assert value.kind is ValuationKind.STORED_VALUE_V1
    assert value.regime == "battery"
    unknown = session.update(_reading(NOW + 11 * MIN, 0.38, None), valuation, NOW + HOUR)
    assert unknown.kind is ValuationKind.FALLBACK_IMPORT
    assert Cause.RESERVE_SOC in unknown.degraded
    # A session not opened for it reads none: never the cause.
    plain = engine.live_session()
    for k in range(11):
        value = plain.update(_reading(NOW + k * MIN, 0.38, None), valuation, NOW + HOUR)
    assert Cause.RESERVE_SOC not in value.degraded


def test_the_first_warm_up_does_not_take_a_price_made_on_another_reserve() -> None:
    """Valued on the configured reserve, the battery serving at 45 %; the plant then
    reports 90 %: the warm-up does not publish the valuation's battery price, made on a
    floor the plant no longer keeps."""
    engine = Engine(_config())
    valuation = engine.value(_with(None), at=NOW)
    assert valuation.slots[0].regime == "battery"
    session = engine.live_session(reserve=True)
    value = session.update(_reading(NOW + MIN, SOC, 0.9), valuation, NOW + HOUR)
    assert value.regime == "import"
    assert value.marginal_cost == value.p_import
    # The same reserve as the valuation's: the warm-up takes its price.
    same = engine.live_session(reserve=True)
    warm = same.update(_reading(NOW + MIN, SOC, 0.1), valuation, NOW + HOUR)
    assert warm.kind is ValuationKind.STORED_VALUE_V1
    assert warm.marginal_cost == valuation.slots[0].marginal_cost


def test_a_session_for_the_reserve_runs_on_a_plant_without_a_battery() -> None:
    config = EngineConfig(plant=Plant(example_plant("pv_only", BERLIN)), horizon=6 * HOUR)
    session = Engine(config).live_session(reserve=True)
    reading = LiveReading(
        at=NOW, load_kw=0.6, soc=None, dispatch_as_modelled=None, meters={"pv": 0.2, "grid": 0.4}
    )
    assert session.update(reading, None, None).kind is ValuationKind.UNPRICED


def test_a_grid_charge_window_below_the_reported_reserve_still_charges() -> None:
    """At 20 % with a window to 60 % (01:00-05:00 CET) and 65 % reported: the grid
    charges the battery to 60 % as the plant's window does, and the battery, below the
    reserve, gives none of it."""
    night = datetime(2026, 11, 16, 0, 3, 7, tzinfo=UTC)  # 01:03 CET
    inputs = replace(_inputs(soc=0.2, at=night), reserve_soc=_reserve(0.65, night))
    valuation = Engine(_config()).value(inputs, at=night)
    assert valuation.model is not None
    trace = valuation.model.flows[0]
    assert max(f.soc_end or 0.0 for f in trace) == pytest.approx(0.6)
    assert all(f.battery_out == pytest.approx(0.0, abs=1e-9) for f in trace)


def _going_on_matches(
    plant: Plant,
    starts: list[datetime],
    pv: list[float],
    load: list[float],
    soc: float,
    dc: list[float] | None = None,
) -> None:
    """Split anywhere, a projection going on from its own slot (``after``) is the
    continuous one."""
    from datetime import timedelta

    slot = timedelta(minutes=10)
    n = len(starts)

    def project(i: int, j: int, start_soc: float, after: SlotFlow | None) -> tuple[SlotFlow, ...]:
        return plant.project(
            starts[i:j],
            [slot] * (j - i),
            pv[i:j],
            load[i:j],
            start_soc,
            dc_load_kw=None if dc is None else dc[i:j],
            # As the ground truth passes it: one flag for every rule, which the
            # carried sessions take the place of.
            held_at_start=None if after is None or dc is None else after.dispatch.hold_session,
            after=after,
        )

    whole = project(0, n, soc, None)
    for k in range(1, n):
        head = whole[:k]
        tail = project(k, n, head[-1].soc_end or 0.0, head[-1])
        for one, other in zip(whole[k:], tail, strict=True):
            for name in ("battery_export", "battery_to_load", "grid_to_load", "soc_end"):
                assert getattr(other, name) == pytest.approx(getattr(one, name), abs=1e-9)
            assert other.dispatch.hold_sessions == one.dispatch.hold_sessions
            assert other.dispatch.export_stopped_until == one.dispatch.export_stopped_until


def test_a_projection_going_on_from_a_stopped_export_window_stays_stopped() -> None:
    """A projection that goes on from a slot of its own (the ground truth past a reserve
    change) keeps the export window it stopped: the battery does not export again in
    it, as one projection would not."""
    from datetime import time, timedelta
    from zoneinfo import ZoneInfo

    from microgrid.plant import Battery, BatteryPart, Dispatch, ExportWindow, Inverter, PvArray

    tz = ZoneInfo("America/Los_Angeles")
    plant = Plant(
        PlantConfig(
            tz=tz,
            pv=(PvArray("roof", "ac"),),
            battery=BatteryPart(
                Battery(10.0, 8.0, 8.0, 1.0, 1.0, reserve_soc=0.1), "ac", inverter=Inverter()
            ),
            dispatch=Dispatch(export_windows=(ExportWindow(time(18), time(19), 5.0, 0.2),)),
        )
    )
    slot = timedelta(minutes=10)
    start = datetime(2026, 12, 2, 17, 30, tzinfo=tz).astimezone(UTC)
    starts = [start + k * slot for k in range(12)]
    pv = [0.0] * 6 + [3.0] * 6  # PV after the stop: it does not export again
    _going_on_matches(plant, starts, pv, [0.5] * 12, 0.3)
    flows = plant.project(starts, [slot] * 12, pv, [0.5] * 12, 0.3)
    end = datetime(2026, 12, 2, 19, tzinfo=tz).astimezone(UTC)
    assert any(flow.dispatch.export_stopped_until == end for flow in flows)
    # Without ``after``, from a higher SOC in the window, a projection of its own
    # exports again.
    fresh = plant.project(starts[8:], [slot] * 4, [0.0] * 4, [0.0] * 4, 0.5)
    assert fresh[0].battery_export > 0


def test_a_projection_going_on_carries_each_hold_rules_session() -> None:
    """Two hold rules, one holding (its session began below 50 %), one not (below 20
    %): going on mid-session carries each, so where the first's ends the battery serves
    again, as one projection has it; one flag for both would keep holding."""
    from datetime import timedelta

    from engine_fixtures import EXAMPLE_PLANT, config_of
    from microgrid.plant import HoldRule, Load

    config = config_of(EXAMPLE_PLANT, connection="dc_bus")
    part, hybrid = config.battery, config.hybrid
    assert part is not None and hybrid is not None
    plant = Plant(
        replace(
            config,
            loads=(*config.loads, Load("dc_load", "dc_bus")),
            battery=replace(part, dc_charge_kw=6.3, dc_discharge_kw=6.3),
            hybrid=replace(hybrid, ac_rating_kw=14.4),
            dispatch=replace(config.dispatch, hold_rules=(HoldRule(5.0, 0.5), HoldRule(1.0, 0.2))),
        )
    )
    slot = timedelta(minutes=10)
    starts = [datetime(2026, 12, 2, 20, tzinfo=UTC) + k * slot for k in range(8)]
    dc = [6.0] * 4 + [3.0] * 4
    _going_on_matches(plant, starts, [0.0] * 8, [1.0] * 8, 0.4, dc)
    flows = plant.project(starts, [slot] * 8, [0.0] * 8, [1.0] * 8, 0.4, dc_load_kw=dc)
    assert flows[0].dispatch.hold_sessions == (True, False)
    assert flows[5].dispatch.hold_sessions == (None, False) and not flows[5].dispatch.held


def test_how_far_the_dispatch_reads_ahead() -> None:
    from datetime import time
    from zoneinfo import ZoneInfo

    from microgrid.plant import GridCharge

    tz = ZoneInfo("Europe/Berlin")
    plant = Plant(example_plant("battery_only", tz))
    window = GridCharge(start=time(0), end=time(5), target_soc=0.9, cover_until=time(21))
    plant = Plant(
        replace(plant.config, dispatch=replace(plant.config.dispatch, grid_charge=(window,)))
    )
    at = datetime(2026, 12, 2, 2, tzinfo=tz).astimezone(UTC)
    assert plant.reads_ahead_to(at) == datetime(2026, 12, 2, 21, tzinfo=tz).astimezone(UTC)
    outside = datetime(2026, 12, 2, 12, tzinfo=tz).astimezone(UTC)
    assert plant.reads_ahead_to(outside) == outside
