"""The integration's parts on their own: when a valuation is published, the measured
series, the battery's lots against the library's offline ledger, and the recorder read
as recorded history."""

from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from custom_components.microgrid.issuing import Basis, IssuePolicy, LastIssue, Reason, decide
from custom_components.microgrid.lots import SETTLE, LotsTracker
from custom_components.microgrid.recorder_history import RecorderHistory, run_in_recorder
from custom_components.microgrid.telemetry import Telemetry
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from pytest_homeassistant.components.recorder.common import (
    async_wait_recording_done,
)

from ha_fixtures import REPO
from microgrid.cli.dataset import DatasetHistory, read_dataset
from microgrid.cli.history import LotsError
from microgrid.cli.offline import (
    dataset_bindings,
    dataset_lots_async,
    load_setup,
    with_recorded_prices,
)
from microgrid.cli.sources.config import Measured
from microgrid.engine import Assessment, ValuationKind
from microgrid.engine.series import Series, slot_floor

T0 = datetime(2026, 10, 22, 10, 0, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def _basis(price: float = 0.3, pv: datetime | None = T0) -> Basis:
    return Basis(pv_issued_at=pv, prices={T0: (price, 0.05)}, load_issued_at=T0)


OK = Assessment(ValuationKind.STORED_VALUE_V1, ())


def test_a_valuation_is_published_on_a_new_basis_or_its_timer() -> None:
    policy = IssuePolicy()
    assert decide(policy, T0, None, _basis(), OK) is Reason.FORECAST_BASIS
    last = LastIssue(T0, T0 + policy.valid_for, _basis(), OK)
    assert decide(policy, T0 + 30 * timedelta(seconds=1), last, _basis(0.4), OK) is None
    assert decide(policy, T0 + 2 * MINUTE, last, _basis(), OK) is None
    assert decide(policy, T0 + 2 * MINUTE, last, _basis(0.4), OK) is Reason.FORECAST_BASIS
    assert decide(policy, T0 + 2 * MINUTE, last, _basis(pv=T0 + MINUTE), OK) is (
        Reason.FORECAST_BASIS
    )
    fallback = Assessment(ValuationKind.FALLBACK_IMPORT, ("battery_soc",))
    assert decide(policy, T0 + 2 * MINUTE, last, _basis(), fallback) is Reason.FORECAST_BASIS
    assert decide(policy, T0 + 10 * MINUTE, last, _basis(), OK) is Reason.LIVE
    assert decide(policy, T0 + 30 * MINUTE, last, _basis(), OK) is Reason.FORECAST_BASIS
    with pytest.raises(ValueError, match="min_interval"):
        IssuePolicy(refresh=timedelta(minutes=40))


def test_a_new_reserve_is_a_new_basis() -> None:
    """The plant raising its reserve (ahead of a storm, say) is published within the
    minute, not at the next refresh."""
    policy = IssuePolicy()
    held = Basis(pv_issued_at=T0, prices={T0: (0.3, 0.05)}, load_issued_at=T0, reserve=0.4)
    last = LastIssue(T0, T0 + policy.valid_for, held, OK)
    assert decide(policy, T0 + 2 * MINUTE, last, held, OK) is None
    raised = Basis(pv_issued_at=T0, prices={T0: (0.3, 0.05)}, load_issued_at=T0, reserve=0.6)
    assert decide(policy, T0 + 2 * MINUTE, last, raised, OK) is Reason.FORECAST_BASIS


def test_measured_states_become_series_in_the_engines_units() -> None:
    measured = Measured(
        soc="sensor.soc",
        meters={"pv": "sensor.pv"},
        house="sensor.house",
        dispatch="select.mode",
        modelled_modes=("Self use",),
    )
    telemetry = Telemetry(measured, {"pv": "pv", "grid": "grid"})
    assert set(telemetry.meters) == {"pv"}  # the grid named no entity
    telemetry.add("sensor.pv", ("1500", "W", T0))
    telemetry.add("sensor.pv", ("unavailable", None, T0 + MINUTE))
    telemetry.add("sensor.soc", ("55", "%", T0))
    telemetry.add("sensor.house", ("0.8", "kW", T0))
    telemetry.add("select.mode", ("Self use", None, T0))
    telemetry.add("select.mode", ("Backup", None, T0 + MINUTE))
    now = T0 + 2 * MINUTE
    pv = telemetry.meters["pv"].series(now)
    assert pv is not None and [s.value for s in pv.samples] == [1.5, None]
    soc = telemetry.soc.series(now) if telemetry.soc is not None else None
    assert soc is not None and soc.samples[0].value == pytest.approx(0.55)
    dispatch = telemetry.dispatch_series(now)
    assert dispatch is not None and [s.value for s in dispatch.samples] == [True, False]
    telemetry.prune(now, timedelta(seconds=30))
    assert [s.value for s in telemetry.meters["pv"].samples] == [None]  # the one in force
    always = Telemetry(Measured(soc="sensor.soc", dispatch_as_modelled=True), {})
    found = always.dispatch_series(now)
    assert found is not None and found.samples[0].value is True
    assert always.reserve_series(now) is None  # none configured


def test_the_reserve_is_a_fraction_and_unknown_until_it_reports() -> None:
    telemetry = Telemetry(Measured(soc="sensor.soc", reserve="number.backup_soc"), {})
    waiting = telemetry.reserve_series(T0)
    assert waiting is not None and waiting.samples == ()  # configured, not yet reported
    telemetry.add("number.backup_soc", ("40", "%", T0))
    telemetry.add("number.backup_soc", ("unavailable", None, T0 + MINUTE))
    found = telemetry.reserve_series(T0 + 2 * MINUTE)
    assert found is not None and [s.value for s in found.samples] == [0.4, None]


async def test_the_tracker_keeps_the_lots_the_offline_ledger_gives() -> None:
    """Run in over the example dataset, the tracker holds what the library's offline
    ledger holds at the same slot."""
    setup = load_setup(REPO / "examples" / "dataset")
    dataset = with_recorded_prices(read_dataset(REPO / "examples" / "dataset"))
    expected = await dataset_lots_async(setup, dataset)
    assert expected is not None
    slot = setup.engine.config.slot
    first, last = expected.samples[0].at - slot, expected.samples[-1].at
    tracker = LotsTracker(
        DatasetHistory(dataset), dataset_bindings(setup, dataset), slot, run_in=last - first
    )
    await tracker.update(last + SETTLE)
    assert tracker.through == last
    held = tracker.current(last + SETTLE)
    want = expected.samples[-1].value
    assert held is not None and want is not None
    assert {s: round(a.kwh, 9) for s, a in held.held.items()} == {
        s: round(a.kwh, 9) for s, a in want.held.items()
    }
    assert tracker.current(last + 4 * slot) is None  # stale after three slots
    # Due once the slot under way has ended and settled, whatever second a refresh runs.
    assert tracker.due(last + slot) == last
    assert tracker.due(last + slot + SETTLE) == last + slot


async def test_the_recorder_reads_as_recorded_history(
    recorder_mock: object, hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(T0)
    hass.states.async_set("sensor.pv", "1000", {"unit_of_measurement": "W"})
    await async_wait_recording_done(hass)
    freezer.move_to(T0 + 5 * MINUTE)
    hass.states.async_set("sensor.pv", "2000", {"unit_of_measurement": "W"})
    await async_wait_recording_done(hass)
    freezer.move_to(T0 + 10 * MINUTE)
    hass.states.async_set("sensor.pv", "unavailable", {"unit_of_measurement": "W"})
    await async_wait_recording_done(hass)
    history = RecorderHistory(hass, {"sensor.pv": "W"})
    start, end = T0 + MINUTE, T0 + 20 * MINUTE
    # As the coordinator reads it: off the event loop, in the recorder's executor.
    power = await run_in_recorder(
        hass, lambda: history.power_series("sensor.pv", start, end, carry_in=timedelta(days=1))
    )
    assert [(s.at, s.value) for s in power.samples] == [
        (start, 1.0),  # the state in force at the start
        (T0 + 5 * MINUTE, 2.0),
        (T0 + 10 * MINUTE, None),
    ]
    assert power.known_until == end
    beats = await history.sample_times("sensor.pv", start, end, carry_in=MINUTE)
    assert beats == (T0 + 5 * MINUTE, T0 + 10 * MINUTE)
    assert slot_floor(T0 + 9 * MINUTE, timedelta(minutes=10)) == T0


async def test_a_recorded_price_is_read_per_kwh(
    recorder_mock: object, hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A recorded price in another energy unit is read per kWh; an entity that is not a
    price is read as it is; a unit that is not a price's is named."""
    freezer.move_to(T0)
    hass.states.async_set("sensor.buy", "85", {"unit_of_measurement": "EUR/MWh"})
    hass.states.async_set("sensor.odd", "3", {"unit_of_measurement": "EUR/MWh"})
    hass.states.async_set("sensor.bad", "3", {"unit_of_measurement": "kW"})
    await async_wait_recording_done(hass)
    hass.states.async_set("sensor.plain", "0.3")
    await async_wait_recording_done(hass)
    units = {"sensor.buy": "EUR/MWh", "sensor.odd": "EUR/MWh", "sensor.bad": "kW"}
    units["sensor.plain"] = ""  # no unit: per kWh already
    history = RecorderHistory(hass, units, ("sensor.buy", "sensor.bad", "sensor.plain"))
    start, end = T0 + MINUTE, T0 + 20 * MINUTE

    def read(entity: str) -> Callable[[], Coroutine[Any, Any, Series[float]]]:
        return lambda: history.numeric_series(entity, start, end, carry_in=timedelta(days=1))

    buy = await run_in_recorder(hass, read("sensor.buy"))
    assert [s.value for s in buy.samples] == [0.085]
    odd = await run_in_recorder(hass, read("sensor.odd"))
    assert [s.value for s in odd.samples] == [3.0]
    plain = await run_in_recorder(hass, read("sensor.plain"))
    assert [s.value for s in plain.samples] == [0.3]
    with pytest.raises(LotsError, match=r"sensor\.bad"):
        await run_in_recorder(hass, read("sensor.bad"))


def test_the_battery_floor_draws_only_above_the_reserve_the_plant_reports() -> None:
    """The floor sensor prices the next kWh drawn down to the reserve the plant reports:
    with the battery holding 5 kWh of 12 (42 %) and 45 % reported, nothing is drawable;
    with none reported it is the lots' cost; unreadable, it is unknown."""
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from custom_components.microgrid.sensor import _floor
    from homeassistant.util import dt as dt_util

    from microgrid.engine import EngineConfig
    from microgrid.engine.ledger import Amount, Lots, Source
    from microgrid.plant import Plant
    from microgrid.plant.examples import example_plant

    plant = Plant(example_plant("ac_coupled_hybrid", ZoneInfo("Europe/Berlin")))
    now = dt_util.utcnow()
    lots = Lots(now, {Source.PV: Amount(5.0, 2.0)}, Amount())
    snapshot = SimpleNamespace(lots=lots)

    def floor(reserve: str | None) -> float | None:
        measured = Measured(soc="sensor.soc", reserve="number.backup" if reserve else None)
        telemetry = Telemetry(measured, {})
        if reserve is not None:
            telemetry.add("number.backup", (reserve, "%", now - MINUTE))
        coordinator = SimpleNamespace(
            setup=SimpleNamespace(plant=plant, engine=EngineConfig(plant=plant)),
            telemetry=telemetry,
            vouched_until=lambda at: at,
        )
        return _floor(snapshot, coordinator)  # type: ignore[arg-type]

    assert floor(None) is not None
    assert floor("10") == floor(None)
    assert floor("45") is None
    assert floor("100") is None
    assert floor("unavailable") is None
