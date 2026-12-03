"""The plant model against the meters: ``microgrid.engine.analysis.ground_truth``, on
neutral data: the example plant, a European zone."""

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from engine_fixtures import EXAMPLE_PLANT, config_of, plant_of
from legacy_dispatch import NativePlant, simulate
from microgrid.engine.analysis.ground_truth import (
    GAP,
    HORIZON,
    Projection,
    Projector,
    Recording,
    clock,
    dc_bus_inputs,
    meters_plant,
    net_inverter_kw,
    project_against_meters,
    routing_class,
    session_holds,
)
from microgrid.engine.analysis.scoring import soc_end
from microgrid.engine.extend import Flows, SlotDispatch, SlotFlow
from microgrid.engine.series import SLOT, slot_starts
from microgrid.plant import (
    WORKING_KW,
    Battery,
    BatteryPart,
    Conversion,
    HoldRule,
    Inverter,
    Load,
    Plant,
    PlantConfig,
    PvArray,
)
from microgrid.plant.examples import example_plant

TZ = ZoneInfo("Europe/Berlin")
DAY = date(2026, 6, 10)
PLANT = plant_of(EXAMPLE_PLANT)


def _project(native: NativePlant) -> Projector:
    def run(
        starts: Sequence[datetime],
        pv: Sequence[float],
        load: Sequence[float],
        soc: float,
        /,
        *,
        dc_load: Sequence[float] | None = None,
        held_at_start: bool | None = None,
    ) -> tuple[SlotFlow, ...]:
        return simulate(native, starts, pv, load, soc, step=SLOT)

    return run


def _keeping(native: NativePlant) -> Callable[[float, SlotFlow | None], Projector]:
    """``native``'s projector on its battery keeping a reserve (it has no export window
    to carry)."""

    def keeping(floor: float, after: SlotFlow | None) -> Projector:
        return _project(replace(native, battery=replace(native.battery, reserve_soc=floor)))

    return keeping


def _simulated(
    starts: Sequence[datetime],
    pv: Sequence[float],
    load: Sequence[float],
    soc: float,
    reserve: Sequence[float] | None,
) -> list[SlotFlow]:
    """The example plant over the slots, keeping each slot's ``reserve`` where above its
    own, and on from where it changes."""
    if reserve is None:
        return list(simulate(EXAMPLE_PLANT, starts, pv, load, soc, step=SLOT))
    own = EXAMPLE_PLANT.battery.reserve_soc
    flows: list[SlotFlow] = []
    begin = 0
    for k in range(1, len(starts) + 1):
        if k == len(starts) or reserve[k] != reserve[begin]:
            battery = replace(EXAMPLE_PLANT.battery, reserve_soc=max(own, reserve[begin]))
            flows += simulate(
                replace(EXAMPLE_PLANT, battery=battery),
                starts[begin:k],
                pv[begin:k],
                load[begin:k],
                soc,
                step=SLOT,
            )
            soc = soc_end(flows[-1])
            begin = k
    return flows


def _recording(
    days: int = 1,
    soc: float = 0.5,
    load_kw: float = 0.7,
    reserve: Callable[[int], float] | None = None,
) -> Recording:
    """Meters as the example plant says they would read: what a perfect model of it
    reproduces. ``reserve``: the reserve the plant reported at each slot, by its index,
    and kept."""
    start = datetime.combine(DAY, time(), TZ).astimezone(UTC)
    end = datetime.combine(DAY + timedelta(days=days), time(), TZ).astimezone(UTC)
    starts = list(slot_starts(start, end))

    def pv_at(at: datetime) -> float:
        local = at.astimezone(TZ)
        hour = local.hour + local.minute / 60
        return max(0.0, 6.0 * (1 - abs(hour - 13) / 6))

    pv = [pv_at(at) for at in starts]
    load = [load_kw] * len(starts)
    native = EXAMPLE_PLANT
    kept = None if reserve is None else [reserve(i) for i in range(len(starts))]
    modelled = _simulated(starts, pv, load, soc, kept)
    capacity = native.battery.capacity_kwh
    flows = []
    for flow, kw in zip(modelled, load, strict=True):
        moving = flow.pv_to_battery + flow.grid_to_battery + flow.battery_to_load
        draw = native.standby_kw + (native.working_kw if moving > WORKING_KW else 0.0)
        flows.append(
            Flows(
                consumed=kw + draw,
                pv_to_load=flow.pv_to_load,
                battery_to_load=flow.battery_to_load,
                grid_to_load=flow.grid_to_load,
                pv_to_battery=flow.pv_to_battery,
                grid_to_battery=flow.grid_to_battery,
                pv_export=flow.pv_export,
                battery_export=0.0,
            )
        )
    return Recording(
        starts=tuple(starts),
        flows=tuple(flows),
        stored_after=tuple(soc_end(f) * capacity for f in modelled),
        stored_before=soc * capacity,
        p_import=(0.30,) * len(starts),
        p_export=(0.08,) * len(starts),
        pv_kw=tuple(pv),
        house_kw=tuple(load),
        grid_import_kw=tuple(f.grid_to_load + f.grid_to_battery for f in modelled),
        grid_export_kw=tuple(f.pv_export for f in modelled),
        reserve_soc=None if kept is None else tuple(kept),
    )


def _run(
    rec: Recording,
    labels: dict[date, tuple[str, ...]] | None = None,
    *,
    keeping: Callable[[float, SlotFlow | None], Projector] | None = None,
) -> Projection:
    return project_against_meters(
        rec,
        pinned=PLANT,
        plant=PLANT,
        project=_project(EXAMPLE_PLANT),
        tz=TZ,
        labels=labels or {},
        dc_draws=[0.0] * len(rec.starts),
        keeping=keeping,
    )


def test_a_perfect_model_matches_the_meters() -> None:
    found = _run(_recording(days=3))
    assert [day.reasons for day in found.days] == [(), (), ()]
    for day in found.days:
        assert day.pairs is not None and day.soc_max_pp == pytest.approx(0.0, abs=1e-9)
        for model, meters in day.pairs.values():
            assert model == pytest.approx(meters, abs=1e-9)
    runs = found.runs
    assert len(runs) == 3 * 24  # from every hour
    assert all(run.start.minute == 0 for run in runs)
    assert runs[0].full and not runs[-1].full  # the last run reaches the window's end
    assert all(len(r.soc_errors) <= HORIZON for r in runs)
    assert all(error == pytest.approx(0.0, abs=1e-9) for r in runs for _, error in r.soc_errors)


def test_the_callers_labels_pass_through_and_a_silent_stretch_adds_the_gap() -> None:
    """The labels are the caller's, opaque; the function adds only :data:`GAP`, where the
    telemetry was silent, and a day with it does not run."""
    rec = _recording(days=2)
    silent = list(rec.flows)
    silent[30] = None  # the first day's 05:00 local
    rec = replace(rec, flows=tuple(silent))
    second = DAY + timedelta(days=1)
    found = _run(rec, {DAY: ("a label",), second: ("another",)})
    first, other = found.days
    assert first.reasons == (GAP, "a label") and first.pairs is None
    assert other.reasons == ("another",) and other.pairs is not None
    of_day = {DAY: (GAP, "a label"), second: ("another",)}
    assert found.runs
    for run in found.runs:
        assert run.start.astimezone(TZ).date() in run.touched
        assert run.reasons == tuple(sorted({r for d in run.touched for r in of_day[d]}))


def test_a_dc_bus_plant_model_needs_the_dc_bus_meter() -> None:
    bus = config_of(EXAMPLE_PLANT, connection="dc_bus")
    assert bus.battery is not None and bus.hybrid is not None
    plant = Plant(
        replace(
            bus,
            loads=(*bus.loads, Load("dc_load", "dc_bus")),
            battery=replace(bus.battery, dc_charge_kw=5.0, dc_discharge_kw=5.0),
            hybrid=replace(bus.hybrid, ac_rating_kw=10.0),
        )
    )
    rec = _recording()
    with pytest.raises(ValueError, match="DC-bus load's meter"):
        project_against_meters(
            rec,
            pinned=PLANT,
            plant=plant,
            project=_project(EXAMPLE_PLANT),
            tz=TZ,
            labels={},
            dc_draws=[0.0] * len(rec.starts),
        )


def test_times_read_as_the_local_wall_clock_across_a_dst_change() -> None:
    change = date(2026, 10, 25)  # Europe's fall-back
    assert clock(change, 60, TZ) == "01:00"
    assert clock(change, 180, TZ) == "02:00"  # 02:00-03:00 happens twice


# -- the DC bus, the inverter and the routing --------------------------------------------


def _dc_plant(*, hold_below: float = 0.9) -> Plant:
    """The example plant folded on a hybrid's DC bus with a DC-bus load beside the
    battery: the battery's DC limits, the hybrid's AC rating, and a hold rule."""
    config = config_of(EXAMPLE_PLANT, connection="dc_bus")
    part, hybrid = config.battery, config.hybrid
    assert part is not None and hybrid is not None
    return Plant(
        replace(
            config,
            loads=(*config.loads, Load("dc_load", "dc_bus")),
            battery=replace(part, dc_charge_kw=6.3, dc_discharge_kw=6.3),
            hybrid=replace(hybrid, ac_rating_kw=14.4),
            dispatch=replace(config.dispatch, hold_rules=(HoldRule(1.0, hold_below),)),
        )
    )


AT = datetime(2026, 6, 10, 19, 0, tzinfo=UTC)


def test_the_models_inverter_power_is_out_positive_with_its_own_draw() -> None:
    # Hand-worked.
    working = EXAMPLE_PLANT.standby_kw + EXAMPLE_PLANT.working_kw
    charging = SlotFlow(
        start=AT, soc_start=0.5, soc_end=0.6, pv_to_battery=3.0, inverter_draw=working
    )
    serving = SlotFlow(
        start=AT, soc_start=0.5, soc_end=0.4, battery_to_load=2.0, inverter_draw=working
    )
    idle = SlotFlow(start=AT, soc_start=0.5, soc_end=0.5, inverter_draw=EXAMPLE_PLANT.standby_kw)
    assert net_inverter_kw(PLANT, charging) == pytest.approx(-3.0 - working)  # in
    assert net_inverter_kw(PLANT, serving) == pytest.approx(2.0 - working)  # out
    assert net_inverter_kw(PLANT, idle) == pytest.approx(-EXAMPLE_PLANT.standby_kw)


def test_the_models_inverter_power_is_the_battery_inverters_beside_a_hybrid() -> None:
    # Hand-worked: a hybrid (standby 0.02) beside a battery on its own inverter (0.03,
    # working 0.05). The projection draws both standbys; the battery's converter meters
    # its own draw: 1.1 out to a 1 kW house, less 0.08, is 1.02.
    plant = Plant(
        PlantConfig(
            tz=TZ,
            pv=(PvArray("strings", "dc"),),
            battery=BatteryPart(
                Battery(10.0, 6.0, 6.0, 0.95, 0.95),
                "ac",
                inverter=Inverter(standby_kw=0.03, working_kw=0.05),
            ),
            hybrid=Inverter(standby_kw=0.02, conversion=Conversion(0.97, 0.97, 0.002, 0.002)),
        )
    )
    (flow,) = plant.project([AT], [SLOT], [0.0], [1.0], 0.5)
    assert flow.inverter_draw == pytest.approx(0.10)
    assert net_inverter_kw(plant, flow) == pytest.approx(flow.battery_to_load - 0.08)
    assert net_inverter_kw(plant, flow) == pytest.approx(1.02)


def test_the_models_inverter_power_on_the_dc_bus_keeps_the_hybrids_own_draw() -> None:
    # Hand-worked: the battery folded on the hybrid's DC bus (no DC-bus load), so the
    # hybrid is its converter and meters its own draw: out to a 1 kW house is 1.0, and
    # idle, 0.
    plant = plant_of(EXAMPLE_PLANT, connection="dc_bus")
    assert plant.config.battery_inverter is plant.config.hybrid
    (serving,) = plant.project([AT], [SLOT], [0.0], [1.0], 0.5)
    (idle,) = plant.project([AT], [SLOT], [0.0], [0.0], 0.5)
    assert net_inverter_kw(plant, serving) == pytest.approx(1.0)
    assert net_inverter_kw(plant, idle) == pytest.approx(0.0)


def test_a_model_without_the_hybrids_ac_is_metered_by_the_batterys_flows() -> None:
    # A plant model that leaves ``SlotDispatch`` at its defaults, its battery on the
    # hybrid's DC bus: the battery's own flows, as on its own inverter.
    plant = plant_of(EXAMPLE_PLANT, connection="dc_bus")
    serving = SlotFlow(
        start=AT, soc_start=0.5, soc_end=0.4, battery_to_load=2.0, inverter_draw=0.09
    )
    assert serving.dispatch.crossing_ac is None
    assert net_inverter_kw(plant, serving) == pytest.approx(2.0 - 0.09)


def test_the_models_inverter_power_counts_the_battery_export() -> None:
    exporting = SlotFlow(
        start=AT,
        soc_start=0.5,
        soc_end=0.4,
        battery_export=3.0,
        inverter_draw=EXAMPLE_PLANT.standby_kw + EXAMPLE_PLANT.working_kw,
    )
    assert net_inverter_kw(PLANT, exporting) == pytest.approx(
        3.0 - EXAMPLE_PLANT.standby_kw - EXAMPLE_PLANT.working_kw
    )


def test_the_models_inverter_power_counts_the_ac_it_takes_for_the_dc_bus() -> None:
    # The battery held (below its hold rule's start), so the grid serves the house (1 kW)
    # and, through the hybrid, the DC-bus load (3 kW): the hybrid's meter reads in all
    # the grid gives beyond the house, its own draw among it.
    plant = _dc_plant()
    (flow,) = plant.project([AT], [SLOT], [0.0], [1.0], 0.2, dc_load_kw=[3.0])
    assert flow.dispatch.held and flow.ac_to_dc_load == pytest.approx(3.0)
    assert net_inverter_kw(plant, flow) == pytest.approx(-(flow.grid_to_load - 1.0))


def test_the_models_inverter_power_counts_dc_pv_crossing_the_hybrid() -> None:
    # Hand-worked, the DC-coupled example with its battery full: the 3 kW of DC PV all
    # cross, giving 0.97 x 3 - 0.002 x 3^2 = 2.892 kW AC; less the hybrid's standby
    # (0.03) the meter reads 2.862 out, the 1 kW house and the 1.862 exported. With the
    # battery at half it takes the PV the house leaves, and what crosses serves the house.
    plant = Plant(example_plant("dc_coupled_hybrid", TZ))
    (full,) = plant.project([AT], [SLOT], [3.0], [1.0], 1.0)
    assert net_inverter_kw(plant, full) == pytest.approx(2.862)
    assert net_inverter_kw(plant, full) == pytest.approx(1.0 + full.pv_export)
    (charging,) = plant.project([AT], [SLOT], [3.0], [1.0], 0.5)
    assert charging.dc_pv_to_battery > 0
    assert net_inverter_kw(plant, charging) == pytest.approx(1.0)


@settings(max_examples=200, deadline=None)
@given(
    pv=st.floats(0.0, 9.0),
    load=st.floats(0.0, 9.0),
    soc=st.floats(0.0, 1.0),
    hour=st.integers(0, 23),
)
def test_the_hybrids_meter_on_the_dc_bus_is_the_batterys_flows_without_dc_pv(
    pv: float, load: float, soc: float, hour: int
) -> None:
    # With AC PV only and no DC-bus load, all that crosses the hybrid is the battery's:
    # what it delivers less what it takes, as for a battery on its own inverter.
    plant = plant_of(EXAMPLE_PLANT, connection="dc_bus")
    at = datetime.combine(DAY, time(hour), TZ).astimezone(UTC)
    (flow,) = plant.project([at], [SLOT], [pv], [load], soc)
    battery = flow.battery_to_load + flow.battery_export - flow.pv_to_battery
    battery -= flow.grid_to_battery
    assert net_inverter_kw(plant, flow) == pytest.approx(battery - flow.inverter_draw, abs=1e-9)


def test_the_battery_serving_the_dc_bus_is_serving() -> None:
    flow = SlotFlow(start=AT, soc_start=0.5, soc_end=0.4, battery_to_dc_load=3.0)
    assert routing_class(_dc_plant(), flow) == "battery serving"


def test_the_meters_are_read_without_the_dc_bus_load() -> None:
    assert meters_plant(PLANT) is PLANT
    assert meters_plant(_dc_plant()).config == plant_of(EXAMPLE_PLANT, connection="dc_bus").config


def test_holds_by_rule_and_an_unknown_start() -> None:
    # Two rules, one session each way; a session whose start SOC is unknown leaves the
    # engine to decide (None).
    two = _dc_plant()
    rules = (HoldRule(1.0, 0.5), HoldRule(5.0, 0.9))
    two = Plant(replace(two.config, dispatch=replace(two.config.dispatch, hold_rules=rules)))
    dc = [0.0, 3.0, 6.0, 6.0, 3.0, 0.0]
    soc: list[float | None] = [0.6, 0.6, 0.6, 0.6, 0.6, 0.6]
    # The 5 kW rule's session (slots 2-3) holds; the 1 kW rule's, from 60 %, does not.
    assert session_holds(two, dc, soc) == [None, False, True, True, False, None]
    soc[1] = None
    assert session_holds(_dc_plant(), dc, soc) == [None, None, None, None, None, None]


def test_dc_bus_inputs_split_a_session() -> None:
    # The house is the load served less the DC-bus load's draw; the DC bus takes the
    # meter where the load drew (unknown where it drew and the meter is), and the hold
    # its start's.
    plant = _dc_plant(hold_below=0.6)
    served = [1.0, 4.0, 4.2, 1.1]
    draws = [0.0, 3.0, 3.1, 0.0]
    dc = [0.2, 2.9, None, 0.3]
    soc: list[float | None] = [0.5, 0.5, 0.52, 0.53]
    house, bus, held = dc_bus_inputs(plant, served, draws, dc, soc)
    assert house == pytest.approx([1.0, 1.0, 1.1, 1.1])
    assert bus == [0.0, 2.9, None, 0.0]
    assert held == [None, True, None, None]


def test_a_dc_bus_plant_model_is_fed_the_session_on_its_bus() -> None:
    """A run inside a session is fed the DC-bus meter and the hold its start says."""
    rec = _recording()
    slot = 60  # an hour's start
    flows = list(rec.flows)
    flow = flows[slot]
    assert flow is not None
    flows[slot] = replace(flow, consumed=flow.consumed + 3.0, grid_to_load=flow.grid_to_load + 3.0)
    dc = [0.1] * len(rec.starts)
    dc[slot] = 2.9
    draws = [0.0] * len(rec.starts)
    draws[slot] = 3.0
    rec = replace(rec, flows=tuple(flows), dc_load_kw=tuple(dc))
    plant = _dc_plant(hold_below=1.0)  # any session holds
    fed: dict[datetime, tuple[list[float] | None, bool | None]] = {}

    def feeding(
        starts: Sequence[datetime],
        pv: Sequence[float],
        load: Sequence[float],
        soc: float,
        /,
        *,
        dc_load: Sequence[float] | None = None,
        held_at_start: bool | None = None,
    ) -> tuple[SlotFlow, ...]:
        fed.setdefault(starts[0], (list(dc_load) if dc_load is not None else None, held_at_start))
        return plant.project(
            starts,
            [SLOT] * len(starts),
            pv,
            load,
            soc,
            dc_load_kw=dc_load,
            held_at_start=held_at_start,
        )

    project_against_meters(
        rec, pinned=PLANT, plant=plant, project=feeding, tz=TZ, labels={}, dc_draws=draws
    )
    bus, held = fed[rec.starts[slot]]
    assert bus is not None and bus[0] == 2.9 and held is True
    before, _ = fed[rec.starts[slot - 6]]
    assert before is not None and before[6] == 2.9 and before[0] == 0.0  # noise is not a draw


def test_a_perfect_model_agrees_on_events_and_routing() -> None:
    found = _run(_recording(days=2))
    events = [run.event for run in found.runs if run.event is not None]
    assert events and all(model == meters for model, meters in events)
    assert found.routing and all(
        key.split(" -> ")[0] == key.split(" -> ")[1] for key in found.routing
    )


def test_a_dc_bus_plant_model_needs_the_draws_outside_the_house_meter() -> None:
    rec = replace(_recording(), dc_load_kw=(0.0,) * 144)
    with pytest.raises(ValueError, match="DC-bus load's draws"):
        project_against_meters(
            rec, pinned=PLANT, plant=_dc_plant(), project=_project(EXAMPLE_PLANT), tz=TZ, labels={}
        )


def _assert_perfect(found: Projection) -> None:
    for day in found.days:
        assert day.reasons == () and day.pairs is not None and day.times is not None
        assert day.soc_max_pp == pytest.approx(0.0, abs=1e-9)
        for model, meters in day.pairs.values():
            assert model == pytest.approx(meters, abs=1e-9)
        for model_at, meters_at in day.times.values():
            assert model_at == meters_at
    assert all(
        error == pytest.approx(0.0, abs=1e-9) for r in found.runs for _, error in r.soc_errors
    )
    events = [run.event for run in found.runs if run.event is not None]
    assert events and all(model == meters for model, meters in events)
    assert all(key.split(" -> ")[0] == key.split(" -> ")[1] for key in found.routing)


def test_a_reported_reserve_is_the_models_floor_and_the_meters_empty() -> None:
    """A plant holding 65 % overnight: the model on its configured reserve runs the
    battery below it and is wrong by the hold; on the reported reserve it is the meters,
    its first empty at 65 % on both sides."""
    rec = _recording(days=2, soc=0.8, reserve=lambda _: 0.65)
    blind = _run(replace(rec, reserve_soc=None))
    assert max(day.soc_max_pp or 0.0 for day in blind.days) > 5.0
    found = _run(rec, keeping=_keeping(EXAMPLE_PLANT))
    _assert_perfect(found)
    first = found.days[0].times
    assert first is not None and first["first empty"][1] is not None  # held at 65 %


def test_a_reserve_raised_mid_window_runs_on_from_where_it_changed() -> None:
    """The reserve the plant reported at or below its own is its own; raised on the
    second day, the model runs on it from there, from its own SOC."""
    per_day = int(timedelta(days=1) / SLOT)
    rec = _recording(days=2, soc=0.8, reserve=lambda i: 0.0 if i < per_day + 18 else 0.65)
    _assert_perfect(_run(rec, keeping=_keeping(EXAMPLE_PLANT)))


def test_an_unknown_reserve_is_a_gap_and_a_raised_one_needs_keeping() -> None:
    rec = _recording(days=2, soc=0.8, reserve=lambda _: 0.65)
    kept = list(rec.reserve_soc or ())
    kept[30] = None
    found = _run(replace(rec, reserve_soc=tuple(kept)), keeping=_keeping(EXAMPLE_PLANT))
    assert found.days[0].reasons == (GAP,) and found.days[1].reasons == ()
    with pytest.raises(ValueError, match="keeping"):
        _run(rec)
    with pytest.raises(ValueError, match="one reported reserve per slot"):
        _run(replace(rec, reserve_soc=(0.65,)), keeping=_keeping(EXAMPLE_PLANT))


def test_a_reserve_beyond_the_engines_tolerance_is_unknown() -> None:
    """A percent read as a fraction (20 for 20 %), or below 0: unknown, as the engine
    reads it, so a gap; not a floor at saturation or the configured reserve."""
    rec = _recording(days=1, soc=0.8)
    n = len(rec.starts)
    for wrong in (20.0, -0.5):
        found = _run(replace(rec, reserve_soc=(wrong,) * n), keeping=_keeping(EXAMPLE_PLANT))
        assert [day.reasons for day in found.days] == [(GAP,)] and not found.runs
    within = replace(rec, reserve_soc=(1.004,) * n)  # 100.4 %: clamped, so known
    assert _run(within, keeping=_keeping(EXAMPLE_PLANT)).days[0].reasons == ()


def test_a_reserve_at_the_configured_one_leaves_the_meters_as_they_were() -> None:
    """Only a slot whose reserve is unknown leaves the meters' rule: a model input
    missing (PV) does not, with a reserve or without."""
    rec = _recording(days=2, soc=0.8)
    pv = list(rec.pv_kw)
    pv[30] = None
    rec = replace(rec, pv_kw=tuple(pv))
    kept = replace(rec, reserve_soc=(EXAMPLE_PLANT.battery.reserve_soc,) * len(rec.starts))
    assert _run(kept) == _run(rec)


def test_a_run_goes_on_from_its_own_slot_where_the_reserve_changes() -> None:
    """Past a reserve change the model goes on from its own last slot: its hold session
    (not the meters' answer at the session's start) and the export window it stopped;
    and a reserve the model takes lower (at saturation) starts it no higher."""
    rec = _recording(soc=1.0)
    n = len(rec.starts)
    session = range(60, 72)
    flows, dc, draws = list(rec.flows), [0.1] * n, [0.0] * n
    for i in session:
        flow = flows[i]
        assert flow is not None
        flows[i] = replace(flow, consumed=flow.consumed + 3.0, grid_to_load=flow.grid_to_load + 3.0)
        dc[i], draws[i] = 2.9, 3.0
    reserve = [0.0] * n
    reserve[66:] = [0.3] * (n - 66)
    reserve[:6] = [1.0] * 6  # at saturation: the floor just below it
    rec = replace(rec, flows=tuple(flows), dc_load_kw=tuple(dc), reserve_soc=tuple(reserve))
    stopped = rec.starts[-1]
    calls: list[tuple[datetime, float, bool | None, float | None, SlotFlow | None]] = []

    def projector(floor: float | None, after: SlotFlow | None) -> Projector:
        def run(
            starts: Sequence[datetime],
            pv: Sequence[float],
            load: Sequence[float],
            soc: float,
            /,
            *,
            dc_load: Sequence[float] | None = None,
            held_at_start: bool | None = None,
        ) -> tuple[SlotFlow, ...]:
            calls.append((starts[0], soc, held_at_start, floor, after))
            # The model's own answer: no hold, an export window stopped.
            dispatch = SlotDispatch(hold_session=False, export_stopped_until=stopped)
            return tuple(
                SlotFlow(start=at, soc_start=soc, soc_end=soc, dispatch=dispatch) for at in starts
            )

        return run

    project_against_meters(
        rec,
        pinned=PLANT,
        plant=_dc_plant(hold_below=1.0),  # the meters' session start holds
        project=projector(None, None),
        tz=TZ,
        labels={},
        dc_draws=draws,
        keeping=projector,
    )
    # Runs crossing the change go on from their own slot; one starting there (the
    # hour's) starts from the meters, its hold the session start's.
    at_change = [call for call in calls if call[0] == rec.starts[66]]
    going_on = [call for call in at_change if call[4] is not None]
    assert going_on and len(going_on) < len(at_change)
    for _, _, held, floor, after in going_on:
        assert held is False and floor == 0.3
        assert after is not None and after.dispatch.export_stopped_until == stopped
    (fresh,) = [call for call in at_change if call[4] is None]
    assert fresh[2] is True
    firsts = [call for call in calls if call[0] == rec.starts[0]]  # the day's, the hour's
    assert firsts and all(c[1] < 1.0 and c[3] is not None and c[1] == c[3] for c in firsts)
