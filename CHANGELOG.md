# Changelog

Each user-visible change, under the release it ships in.

## [Unreleased]

## [0.2.2] - 2026-12-18

### Fixed

- PV a load takes from the battery's charge costs the export only where the battery would
  fill and spill ([#42](https://github.com/eman/microgrid/issues/42)). On a day it does
  not, the default rule (`battery_value = "stored_cost"`) priced that kWh at the export
  although none was given up; it now costs what makes it up (the later import, less the
  losses and wear spared), as under `"replacement"`. `marginal_cost`, `pv_value` and the
  `pv` step of `supply` rise in those slots. Where the battery does fill, the kWh costs the
  export when it fills, not the export now, through the charge's losses and wear in the two
  slots: about the same on a flat export price, different on one that varies, and about 0
  where that PV would be curtailed. What a battery kWh costs is unchanged. The model is
  `pricing/1.5`.

## [0.2.1] - 2026-12-04

### Added

- The reserve the plant reports keeping, as an input: `Inputs.reserve_soc`, the SOC
  the plant will not discharge below now (its backup reserve, which a plant may raise
  itself in winter, when PV cannot fill the battery). Where it is above the plant
  file's `reserve_soc`, it is the battery's floor for the whole run: the battery offers
  only what it holds above it, and PV the house does not use still charges it. Given
  and unknown, the valuation falls back, naming the new cause `reserve_soc` (R-7); not
  given, nothing changes. The `microgrid` command reads it from `[measured] reserve`
  in a `sources/1` file (`now`, `fetch`) and from a dataset's `reserve_soc` entry
  (`value`, `live`, `replay`, `check-plant`); `check-plant` runs the model on it from
  where it was reported on, and both it and `replay` read the meters' battery held at
  it as empty, so a raised reserve is no longer scored as the model's error. The
  scoring takes it as `reserve` (`price_flows`, `importing`, `realise`, `price_hour`,
  `observed_regime`, `routing_class`; `scoring.reserve_floors`, read as the engine
  reads it by `scoring.reported_reserve` within `SOC_TOLERANCE`, now public), the
  ground truth as `Recording.reserve_soc`, a `keeping` projector and `soc_tolerance`,
  and the readers as `Bindings.reserve` (`ReserveSetting`, read no further than the
  entry is known) and `Recorded.reserve`. Past a reserve change the model goes on from
  its own slot, projected as far as its dispatch reads ahead (`Plant.reads_ahead_to`),
  so a reserve reported later changes nothing before it: `Plant.project(after=...)`
  carries that slot's hold rules' sessions (`SlotDispatch.hold_sessions`) and an export
  window it stopped (`SlotDispatch.export_stopped_until`). The Home Assistant integration from the measured
  form's new "Battery reserve the plant keeps" entity, which publishes a new
  valuation within the minute when the reserve changes. A `LiveSession` reads it from
  `LiveReading.reserve_soc` when opened with `Engine.live_session(reserve=True)`.
  The integration's battery floor sensor draws down to the reported reserve too, and
  is unknown while it cannot be read. `Plant.with_reserve` keeps grid-charge windows
  and hold rules at or below the new floor (it dropped them): they never act on a
  battery at or above it, and still act on one that starts below a reported reserve.
  A `PlantConfig` made in code may therefore have them; a plant file is still refused
  them. All additive: `sources/1`,
  `dataset/1`, `valuation/2` (a new cause), `engine-api/6` and `pricing/1.4` are
  unchanged.

## [0.2.0] - 2026-11-16

### Fixed

- A valuation no longer offers the battery's energy when the plant holds the battery
  above its configured reserve, as when a discharge cut-off is raised on the plant
  itself. The valuation reads the meters at its moment, as the live value does. Where
  they show the house importing though the battery could serve it, and the plant
  model's own first slot does not hold the battery, the run takes the measured SOC as
  the battery's floor: the battery's step and regime are left only where the
  projection fills it above that floor, and `degraded` names the new cause
  `battery_reserve` (the valuation stays `stored_value_v1`). Before, a battery idle at
  the plant's floor was offered at its full power in every slot, at the price of what
  it held (eman/microgrid#31). The model is `pricing/1.4`.

### Changed

- `engine-api/6`: the plant-model port (`PlantModel`) has `with_reserve(soc)`, the same
  plant keeping a higher floor; a plant model of a client's own adds it
  ([Write a plant model](docs/how-to/own-plant-model.md)), and
  `assert_plant_model_contract` checks it. `Inputs.meters` is read by valuations, not
  only by the live value: the Home Assistant integration and the `microgrid` command's
  `value`, `replay` (the meters vouched by the heartbeat) and `now` (the meters' recent
  history) pass them. Once the meters no longer show the hold, the live value runs on
  the configured plant, not the valuation's floor. `valuation/2` gains the cause `battery_reserve`.

## [0.1.5] - 2026-11-15

### Fixed

- The Home Assistant integration's battery lots read the recorded prices an imported
  `sources/1` file names (`[measured]`'s `import_price` and `export_price`), which the
  recorder already holds; before, they read only the integration's own price sensors,
  which a new install has no history for, and priced what the battery held at the
  import. The measured entities' form shows the recorded import and export prices
  (both or neither), and keeps a file's inverter; a recorded price is read per kWh from
  its entity's unit, and one in another currency than Home Assistant's is named.
- EMHASS's load forecast (`from = "emhass"`) reads a renamed sensor's rows under its own
  name (`value_key` defaults to the entity's object id, `p_load_forecast_48h` for
  `sensor.p_load_forecast_48h`), as EMHASS keys them; before, it looked for
  `p_load_forecast` and found no row.

## [0.1.4] - 2026-11-15

### Added

- The Home Assistant integration's plant builder asks only what a battery's
  specification states (capacity, limits, reserve, inverter rating) and proposes it
  from the Energy dashboard's battery sensors over the last week; its efficiencies and
  the inverter's draw take the library's defaults.
- `microgrid.cli.seen`: a battery's rating as its meters show it (the most it charged
  and discharged, its capacity from the energy it took against its SOC).
- The Home Assistant integration's setup proposes what Home Assistant already knows: the
  price, PV and load forecast integrations installed (TariffKit, Nord Pool, Amber,
  Tibber, Octopus, ENTSO-E, OpenEI, Solcast, EMHASS, Predbat), each read at once where
  it needs nothing more; the measured entities and the battery's capacity the Energy
  dashboard names. Each meter's sign is checked against two days of the recorder's
  history and, where the records say it reads the other way, set on confirmation. A
  plant file and a `sources/1` file can be imported together. A plant is set up once.
- `microgrid.cli.signs`: each meter's sign, told from what the meters recorded (PV and
  DC-bus loads positive, the battery against its SOC, the grid by the balance).
- A Home Assistant integration (`custom_components/microgrid`, installed from Home Assistant's
  Marketplace, from a release's `microgrid.zip`; Home Assistant 2026.11 or later): the plant (`plant/2`, pasted or built step by step),
  its measured entities and its sources configured in Home Assistant, each checked by
  the library and each source read once before it is kept. It publishes the valuation
  (its slots in an unrecorded attribute), the live value (marginal cost, surplus,
  regime, values by source), the prices in force and the battery's floor as entities,
  a problem sensor, and `microgrid.get_valuation` (`valuation/2`, the live value); runs
  the battery's ledger over the recorder's history; raises a repair issue for a source
  that keeps failing. *Run it in Home Assistant* documents it.
- Price readers for more Home Assistant integrations, in `sources/1`: Nord Pool
  (`from = "nordpool"`), Amber Electric (`amber`), Tibber (`tibber`), Octopus Energy
  (`octopus`), ENTSO-E (`entsoe`) and OpenEI (`openei`), each reading what the
  integration publishes. OpenEI publishes no rate past the next change, so its prices,
  and the valuation's horizon, end there.
- `from = "action"`: any input from an action whose response holds rows, as an entity's
  attribute would.
- A fixed `export` price per kWh, for prices whose source publishes the import alone
  (an entity's or an action's rows, and the named readers with no export price).
  Import and export prices from separate entities are split at each change of either.
- A forecast read from a source has each interval that starts or ends inside an engine
  slot split where the slots begin, so quarter-hour prices are priced at 10-minute
  slots, each slot at the mean of its pieces.
- `microgrid.cli.sources.api.HomeAssistantApi`: what a reader asks of Home Assistant.
  The readers take any client that answers it, and import without an HTTP client.
  `read.read_forecast`, `read.source_name`, `config.forecast_source` and
  `config.measured_source` are public.

### Changed (documentation)

- The documentation and the module docstrings no longer rebut what nobody said:
  denials, disclaimers and contrasts with an alternative the text never raised are gone
  ("not the average one", "never guessed", "not one class per topology", "fetches
  none", "Pure: no I/O", ...). A contrast stays where the text argues it, as *The
  marginal price* does the average cost.
  - *Scope* keeps what a client brings and what the library can't model; its *Prices
    energy, models no load* and *No I/O* sections are gone.
  - *The plant model*'s section is *It models the plant's own rules*; *Replay*'s is
    *What a replay reads*; *The make-up rule*'s *What the rule does not decide* is
    *Grid charging*. R-5 is *Marginal*.
  - Nothing is "yours to decide", "yours to add" or "the client's to correct": each
    says who does what. No "your": *Describe a plant*, *Run a first valuation*, *Write
    a plant model*, *Get prices from live sources*, and the text speaks of a plant, the
    meters, the recorder.

## [0.1.3] - 2026-10-18

### Changed (documentation)

- The README, the documentation's home page, the install page and the package
  docstrings no longer say that the plant model stands alone; how to use it without the
  prices is its how-to (*Use the plant model on its own*).

## [0.1.2] - 2026-10-18

### Fixed (documentation)

- The documentation's home page: *What makes it different* is *How it prices*; the
  parts name `microgrid.plant`, the plant model, apart from `microgrid.engine`; the
  line saying to install from the git repository is gone (it is on PyPI).

## [0.1.1] - 2026-10-18

### Changed (documentation)

- The README, the documentation's home page and the package's summary say what the
  library takes and returns, without the "data in, data out" slogan; why it does no I/O
  is in *Scope* (`docs/methodology/scope.md`).

## [0.1.0] - 2026-10-18

The first version, under the MIT license.

### Added (library)

- **The plant model, `microgrid.plant`.** A plant described as data (`plant/2`): PV
  arrays of either coupling, a battery on its own inverter or on a hybrid's DC bus,
  loads on either bus, the grid's limits, grid-charge and export windows, hold rules
  and the meters. `Plant.project` runs it slot by slot. It stands alone: importing it
  loads none of the price code. Four example plants (`microgrid.plant.examples`), and
  a port for a plant model of your own (`microgrid.plant.port`: `PlantModel`,
  `Storage`), checked by `microgrid.engine.testing.assert_plant_model_contract`.
- **The price model, `microgrid.engine`.** Marginal prices from inputs given as time
  series (`Inputs`: prices, PV forecast quantiles, the load forecast, the SOC, the
  battery's lots). For each slot it gives:
  - the marginal cost, and the same for a dull day (the PV forecast's p10);
  - the regime, the certainties and the surplus;
  - the supply stack;
  - the value of a PV kWh and of a battery kWh diverted to a flexible load.

  `Engine.value` gives these as a valuation (`valuation/2`). `Engine.live_session`
  gives a live value between valuations.
  - **A battery kWh** is priced at the running average cost of what the battery holds
    (`Pricing.battery_value = "stored_cost"`), or by the make-up rule (`"replacement"`).
  - **Missing or stale inputs** move values toward the import price, and the valuation
    names them in `degraded`.
  - **Configuration:** `engine/2`.
- **Series and units** (`microgrid.engine.series`, `microgrid.engine.units`).
  - Forecasts are series of issues, read as a client had them at a moment.
  - Units are converted at the edge.
  - Money is in the prices' currency, never converted, and no name says one.
- **The battery's lots** (`microgrid.engine.ledger`): what the battery holds by source,
  and what it cost.
- **Analysis** (`microgrid.engine.analysis`): the plant model scored against its meters,
  and valuations scored against what each kWh realised.

### Added (command)

- **`microgrid` on a dataset** (`dataset/1`): `value`, `live`, `replay`, `check-plant`,
  `ledger`, `fit-battery`, `config check` and `schema`. A dataset whose prices name two
  currencies is refused.
- **`microgrid` on live sources** (`sources/1`, the `sources` extra): `sources`, `now` and
  `fetch`. Each input comes from a provider's Home Assistant integration (TariffKit,
  Solcast, EMHASS, Predbat) or an entity.
- **The example dataset** (`examples/dataset`): a synthetic week of an example plant in
  Europe/Berlin, across the DST change, with the outputs it is expected to give.

### Added (releases)

- **Versions and releases:** semantic versioning, explained beside the formats', the
  API's and the model's versions (`docs/reference/versions.md`); `microgrid --version`
  prints the release with the API (`engine-api/5`) and the model (`pricing/1.3`) it
  carries. Releases are published to
  PyPI from a tag (`vX.Y.Z`).

### Added (documentation)

- **The documentation:** the methodology and the library's requirements (R-1 to R-9),
  the concepts, how-to guides and the reference, published with each release at
  `https://eman.github.io/microgrid/`.
