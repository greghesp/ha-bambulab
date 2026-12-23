# PyBambu Interface Hardening Plan (Coordinator Layer)

## Goal
Prepare `pybambu` to be consumed as a standalone PyPI package by removing Home Assistant-side direct state reach-in patterns and replacing them with explicit property-based access.

This document is a **review/planning artifact only**. No runtime code changes are included.

## Scope Reviewed
- `custom_components/bambu_lab/coordinator.py`
- `custom_components/bambu_lab/definitions.py`
- `custom_components/bambu_lab/sensor.py`
- `custom_components/bambu_lab/diagnostics.py`
- `custom_components/bambu_lab/pybambu/bambu_client.py`
- `custom_components/bambu_lab/pybambu/models.py`

## Key Finding
There are effectively **no direct underscore-prefixed member reads** from HA coordinator code into `pybambu` internals today.

The main interface problem is instead:
- direct traversal of mutable object graphs (for example `ams.data`, `external_spool`, `custom_filaments`), and
- direct writes from HA into model state (for example `print_job.start_time = ...`).

Those patterns create tight coupling and make `pybambu` harder to expose as a clean package API.

## Variable Access Inventory To Convert

## 1) `BambuClient.slicer_settings` graph access

### Current accesses
- `coordinator.py`: `self.client.slicer_settings.filaments.items()`
- `definitions.py`: `self.coordinator.client.slicer_settings.custom_filaments`

### Variables involved
- `BambuClient.slicer_settings`
- `SlicerSettings.custom_filaments`
- `SlicerSettings.filaments` (already a property in `models.py`, but consumed via nested graph)

### Why this is fragile
HA depends on internal object topology (`client -> slicer_settings -> ...`) instead of a narrow, stable client API.

### Proposed interface
- `BambuClient.filaments` (property; returns read-only mapping view)
- `BambuClient.custom_filaments` (property alias if both concepts are needed)
- Optional `BambuClient.get_filament_info(filament_id)` helper for high-level consumers

---

## 2) `AMSList.data` direct dictionary traversal

### Current accesses
- `coordinator.py`: loops and indexing through `self.get_model().ams.data[...]`
  - locating AMS by serial
  - obtaining tray references
  - building HA `DeviceInfo`
  - stale-device cleanup

### Variables involved
- `AMSList.data`
- downstream nested members from entries in `data`: `serial`, `model`, `hw_version`, `sw_version`, `tray`

### Why this is fragile
HA currently knows container shape (`dict[int, AMSInstance]`) and indexing semantics. Any internal representation change would break HA.

### Proposed interface
- `AMSList.instances` (read-only iterable/list of AMS instances)
- `AMSList.get(index)`
- `AMSList.find_by_serial(serial)`
- `AMSList.get_tray(ams_index, tray_index)`
- `AMSList.iter_present()` or equivalent helper to skip `None`

---

## 3) `Device.external_spool` direct list traversal

### Current accesses
- `coordinator.py`: `len(self.get_model().external_spool)` and `for ... in self.get_model().external_spool`

### Variables involved
- `Device.external_spool` (list)

### Why this is fragile
HA is coupled to fixed list shape/order semantics (`[left, right]`) and indexing behavior.

### Proposed interface
- `Device.external_spools` (read-only tuple/list view)
- `Device.get_external_spool(index)`
- `Device.external_spool_count`
- Optional `Device.iter_external_spools()`

---

## 4) Direct model mutation from HA: `PrintJob.start_time`

### Current access
- `sensor.py`: `job.start_time = dt_value`

### Variables involved
- `PrintJob.start_time` (set from HA restore logic)

### Why this is fragile
HA is mutating pybambu state directly. This bypasses invariants/events and couples HA to model internals.

### Proposed interface
- `PrintJob.set_start_time(value, source="ha_restore")`
- or `Device.apply_restored_start_time(value)` as the boundary method

This keeps restore semantics explicit and lets `pybambu` enforce validation/normalization.

---

## 5) Diagnostics reaches into raw storage fields

### Current accesses
- `diagnostics.py`: `coordinator.data.push_all_data`
- `diagnostics.py`: `coordinator.data.get_version_data`
- `diagnostics.py`: generic recursion via `obj.__dict__`

### Variables involved
- `Device.push_all_data`
- `Device.get_version_data`
- arbitrary object attributes via `__dict__`

### Why this is fragile
Diagnostics currently assumes field names and object internals instead of using a supported serialization contract.

### Proposed interface
- `Device.last_push_all_data` (property)
- `Device.last_get_version_data` (property)
- `Device.to_diagnostics_dict(redact_safe=False)` or targeted export helpers

---

## Conversion Plan

## Phase 0: API Contract Definition
- Freeze intended public API surface for `BambuClient`, `Device`, `AMSList`, `PrintJob`, and diagnostics exports.
- Define naming and mutability policy (read-only property vs setter/method).
- Mark legacy graph paths as transitional.

## Phase 1: Add New Properties/Methods In `pybambu` (Non-breaking)
- Add the properties/methods listed above while keeping existing fields for compatibility.
- For returned collections, expose read-only views where possible.
- Add docstrings indicating these are the supported package API.

## Phase 2: Migrate HA Call Sites To New Interface
- Update `coordinator.py` to stop reaching through `ams.data`, `external_spool`, and nested `client.slicer_settings` graph.
- Update `definitions.py` filament lookup to use `BambuClient`-level properties.
- Update `sensor.py` restore flow to call a setter/boundary method instead of writing `start_time` directly.
- Update `diagnostics.py` to use explicit diagnostic-export properties/methods.

## Phase 3: Compatibility + Deprecation Window
- Keep legacy fields available for at least one release cycle.
- Add deprecation warnings in `pybambu` when old paths are touched by HA code.
- Announce timeline for internal-field access removal.

## Phase 4: Enforcement
- Remove HA references to legacy internals.
- Optionally make legacy attributes private or return immutable proxies.

## Phase 5: Test Coverage
- Add/adjust unit tests proving HA uses only supported properties/methods.
- Add regression tests for:
  - AMS lookup and tray access via new API
  - external spool selection logic via new API
  - filament data merge via new API
  - restore start-time flow through explicit setter
  - diagnostics export through public serialization contract

## Suggested Execution Order
1. Add `BambuClient` filament facade properties.
2. Add `AMSList` read APIs and migrate coordinator AMS logic.
3. Add external spool facade and migrate load/unload logic.
4. Add print start-time setter path and migrate sensor restore logic.
5. Add diagnostics export contract and migrate diagnostics.

## Risks / Open Questions
- Whether `custom_filaments` and `filaments` should remain distinct concepts or become one canonical API.
- Whether AMS index values (`<128` vs `>=128` semantics) should remain exposed or be abstracted fully.
- Whether diagnostics should remain deep-object based or become schema-driven for long-term compatibility.

## Definition of Done
- HA coordinator layer no longer depends on mutable/internal object topology.
- HA does not directly mutate pybambu state fields.
- Diagnostics use explicit exported API instead of `__dict__` traversal.
- `pybambu` has a documented, property-based public interface suitable for PyPI consumers.
