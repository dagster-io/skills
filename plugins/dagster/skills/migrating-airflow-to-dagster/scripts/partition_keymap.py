"""Airflow 3 partition mappers over keys the producer chooses (dynamic partitions) or that need several assets aligned, as Dagster code.

Two halves:

* `spec_from_mapper` (converter side): a serialized Airflow mapper (IdentityMapper, AllowedKeyMapper, FixedKeyMapper, ProductMapper, StartOf{Hour,Day,Month,Year}Mapper,
  RollupMapper with SegmentWindow / DayWindow / WeekWindow / MonthWindow and WaitForAll / MinimumCount, FanOutMapper) becomes a JSON-able spec, or a precise reason it is not converted.
* `RUNTIME` (emitted into the converted project's runtime.py): the same mapper semantics in plain Python (`af_key_down`, `af_key_up`), a `dg.PartitionMapping` subclass
  (`AfKeyMapping`: which upstream partitions a downstream partition reads, and the reverse) and `af_keymap_tick`, the sensor body that registers the downstream dynamic
  partition keys and requests the runs when Airflow's scheduler would queue one (every event for a one-to-one mapping, the window complete for a rollup, every
  asset aligned on one key for a per-asset mapper config).
"""
from __future__ import annotations

from typing import Any

TEMPORAL = {"StartOfHourMapper": "hour", "StartOfDayMapper": "day", "StartOfMonthMapper": "month", "StartOfYearMapper": "year"}
WINDOWS = {"DayWindow": "day", "WeekWindow": "week", "MonthWindow": "month"}


def _kind(m: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    if not m:
        return "IdentityMapper", {}
    return str(m.get("__type", "")).rsplit(".", 1)[-1], m.get("__var") or {}


def spec_from_mapper(m: dict[str, Any] | None) -> tuple[list[Any] | None, str | None]:
    """(spec, None) or (None, why it is not converted)."""
    kind, a = _kind(m)
    if kind == "IdentityMapper":
        return ["identity"], None
    if kind == "AllowedKeyMapper":
        return ["allowed", list(a.get("allowed_keys") or [])], None
    if kind == "FixedKeyMapper":
        return ["fixed", a.get("downstream_key")], None
    if kind == "ProductMapper":
        subs = []
        for x in a.get("mappers") or []:
            s, why = spec_from_mapper(x)
            if s is None:
                return None, why
            subs.append(s)
        return ["product", a.get("delimiter") or "|", subs], None
    if kind in TEMPORAL:
        for f in ("input_format", "output_format"):
            if "%z" in str(a.get(f) or ""):
                return None, f"{kind} with a timezone directive (%z) in its {f}"
        return ["temporal", TEMPORAL[kind], a.get("input_format") or "%Y-%m-%dT%H:%M:%S", a.get("output_format") or {"hour": "%Y-%m-%dT%H", "day": "%Y-%m-%d", "month": "%Y-%m", "year": "%Y"}[TEMPORAL[kind]]], None
    if kind in ("RollupMapper", "FanOutMapper"):
        up, why = spec_from_mapper(a.get("upstream_mapper"))
        if up is None:
            return None, why
        wk, wa = _kind(a.get("window"))
        if wk == "SegmentWindow":
            win: list[Any] = ["segment", sorted(wa.get("segments") or [])]
        elif wk in WINDOWS:
            win = [WINDOWS[wk], (wa.get("direction") or "forward")]
            if up[0] != "temporal":
                return None, f"{kind} with {wk} over a non-temporal upstream mapper"
        else:
            return None, f"{kind} with {wk} (converted: SegmentWindow, DayWindow, WeekWindow, MonthWindow)"
        if kind == "RollupMapper":
            pk, pa = _kind(a.get("wait_policy"))
            if pk in ("WaitForAll", "IdentityMapper"):
                wait: list[Any] = ["all"]
            elif pk == "MinimumCount":
                wait = ["min", int(pa.get("n"))]
            else:
                return None, f"RollupMapper with the wait policy {pk}"
            return ["rollup", up, win, wait], None
        down_m = a.get("downstream_mapper")
        down, why = spec_from_mapper(down_m)
        if down is None:
            return None, why
        return ["fanout", up, win, down, a.get("max_downstream_keys") or 1000], None
    return None, f"partition mapper {kind} (converted: Identity, AllowedKey, FixedKey, Product, StartOfHour/Day/Month/Year, Rollup and FanOut over segment, day, week and month windows)"


def static_down_keys(spec: list[Any]) -> list[str] | None:
    """The finite set of downstream keys a mapper can produce (a static partition set), or None (dynamic)."""
    k = spec[0]
    if k == "allowed":
        return list(spec[1])
    if k == "fixed":
        return [spec[1]]
    if k == "rollup":
        return static_down_keys(spec[1])
    if k == "fanout":
        if spec[2][0] == "segment" and spec[3][0] in ("identity", "allowed"):
            return list(spec[2][1])
        return None
    return None


def is_rollup(spec: list[Any]) -> bool:
    return spec[0] == "rollup"


def describe(spec: list[Any]) -> str:
    k = spec[0]
    if k == "identity":
        return "the same key"
    if k == "allowed":
        return f"the same key, only {spec[1]}"
    if k == "fixed":
        return f"every key onto {spec[1]!r}"
    if k == "product":
        return f"a key of {len(spec[2])} segments split on {spec[1]!r}: " + ", then ".join(describe(s) for s in spec[2])
    if k == "temporal":
        return f"the start of the {spec[1]} ({spec[3]})"
    if k == "rollup":
        w = spec[2]
        what = f"the segments {w[1]}" if w[0] == "segment" else f"every member of a {w[0]}"
        return f"a rollup: {describe(spec[1])}; the downstream key waits for {what}" + ("" if spec[3][0] == "all" else f" (the run starts when {spec[3][1]} have arrived)")
    if k == "fanout":
        w = spec[2]
        return f"a fan-out: one upstream key to {('the segments ' + str(w[1])) if w[0] == 'segment' else 'every member of a ' + w[0]}"
    return k


RUNTIME = '''

# ---- partition mappers over keys chosen at run time (Airflow 3 PartitionedAssetTimetable with a non-identity mapper) ----------------------------------------
import datetime as _dtm
import json
from typing import NamedTuple, Optional

from dagster._core.definitions.partitions.mapping.partition_mapping import UpstreamPartitionsResult


class AfKeyError(ValueError):
    """The mapper rejects the key (Airflow's scheduler logs it and queues no downstream run)."""


def _af_norm(unit, dt):
    if unit == "hour":
        return dt.replace(minute=0, second=0, microsecond=0)
    if unit == "day":
        return dt.replace(hour=0, minute=0, second=0, microsecond=0)
    if unit == "month":
        return dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return dt.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)


def af_key_down(spec, key):
    """Airflow's `mapper.to_downstream(key)`: a list of downstream keys (AfKeyError when the mapper rejects the key)."""
    k = spec[0]
    if k == "identity":
        return [key]
    if k == "allowed":
        if key not in spec[1]:
            raise AfKeyError(f"key {key!r} not in allowed keys {spec[1]}")
        return [key]
    if k == "fixed":
        return [spec[1]]
    if k == "product":
        segs = key.split(spec[1])
        if len(segs) != len(spec[2]):
            raise AfKeyError(f"expected {len(spec[2])} segments in key {key!r}, got {len(segs)}")
        outs = []
        for sub, seg in zip(spec[2], segs):
            r = af_key_down(sub, seg)
            if len(r) != 1:
                raise AfKeyError("product child mappers must return a single key")
            outs.append(r[0])
        return [spec[1].join(outs)]
    if k == "temporal":
        try:
            dt = _dtm.datetime.strptime(key, spec[2])
        except ValueError as e:
            raise AfKeyError(f"key {key!r} does not match {spec[2]!r}") from e
        return [_af_norm(spec[1], dt).strftime(spec[3])]
    if k == "rollup":
        return af_key_down(spec[1], key)
    if k == "fanout":
        (formatted,) = af_key_down(spec[1], key)
        coarse = _af_decode(spec[1], formatted)
        outs = [_af_format(spec[3], m) for m in _af_window(spec[2], coarse)]
        if len(outs) > spec[4]:
            raise AfKeyError(f"partition fan-out exceeded: {len(outs)} downstream keys, max_downstream_keys={spec[4]}")
        return outs
    raise AfKeyError(f"unknown mapper {k}")


def _af_decode(spec, down_key):
    if spec[0] == "temporal":
        return _dtm.datetime.strptime(down_key, spec[3])
    return down_key


def _af_encode(spec, decoded):
    if spec[0] == "temporal":
        return decoded.strftime(spec[2])
    return decoded


def _af_format(spec, item):
    if spec[0] == "temporal":
        return item.strftime(spec[3])
    if isinstance(item, _dtm.datetime):
        return item.isoformat()
    return str(item)


def _af_window(win, anchor):
    kind = win[0]
    if kind == "segment":
        return list(win[1])
    back = win[1] == "backward"
    if kind in ("day", "week"):
        n, step = (24, _dtm.timedelta(hours=1)) if kind == "day" else (7, _dtm.timedelta(days=1))
        base = anchor - step * (n - 1) if back else anchor
        return [base + step * i for i in range(n)]
    nxt = anchor.replace(year=anchor.year + anchor.month // 12, month=anchor.month % 12 + 1)           # month window: every day of the month, from day 1
    if anchor.day != 1:
        raise AfKeyError(f"MonthWindow expects a period start on day 1, got {anchor.isoformat()}")
    if back:
        prev = anchor.replace(year=anchor.year - (anchor.month == 1), month=(anchor.month - 2) % 12 + 1)
        return [prev + _dtm.timedelta(days=i + 1) for i in range((anchor - prev).days)]
    return [anchor + _dtm.timedelta(days=i) for i in range((nxt - anchor).days)]


def af_key_up(spec, down_key):
    """The upstream keys a rollup's downstream key needs (Airflow's `RollupMapper.to_upstream`); None for a mapper that is not a rollup."""
    if spec[0] != "rollup":
        return None
    decoded = _af_decode(spec[1], down_key)
    return [_af_encode(spec[1], m) for m in _af_window(spec[2], decoded)]


def af_rollup_needed(spec):
    """How many of the window's upstream keys must have arrived: all (WaitForAll), n (MinimumCount(n)) or all but -n (a negative n)."""
    wait = spec[3]
    return None if wait[0] == "all" else wait[1]


def _af_keys(pdef, store):
    return list(pdef.get_partition_keys(dynamic_partitions_store=store))


def _af_whitelist(cls):
    try:
        from dagster._serdes import whitelist_for_serdes
        return whitelist_for_serdes(cls)
    except Exception:                                                  # noqa: BLE001  not a public API: without it the mapping still works, only code-location snapshots need it
        return cls


@_af_whitelist
class AfKeyMapping(dg.PartitionMapping, NamedTuple("_AfKeyMapping", [("spec_json", str), ("upstream_to_airflow", Optional[str])])):
    """A downstream partition and the upstream partitions it reads, by the rules of an Airflow partition mapper (the spec is that mapper as JSON).
    `upstream_to_airflow` names how the upstream's Dagster key becomes the key Airflow's mapper sees: None (the key as is) or the time grain of a Dagster time partition."""

    def _spec(self):
        return json.loads(self.spec_json)

    def _airflow_key(self, key):
        return af_airflow_time_key(self.upstream_to_airflow, key) if self.upstream_to_airflow else key

    def get_downstream_partitions_for_partitions(self, upstream_partitions_subset, upstream_partitions_def, downstream_partitions_def, current_time=None, dynamic_partitions_store=None):
        out = set()
        spec = self._spec()
        for key in upstream_partitions_subset.get_partition_keys():
            try:
                out.update(af_key_down(spec, self._airflow_key(key)))
            except (AfKeyError, ValueError):
                continue                                               # the mapper rejects this key: no downstream partition reads it
        have = set(_af_keys(downstream_partitions_def, dynamic_partitions_store))
        return downstream_partitions_def.empty_subset().with_partition_keys(out & have)

    def validate_partition_mapping(self, upstream_partitions_def, downstream_partitions_def):
        self._spec()

    def get_upstream_mapped_partitions_result_for_partitions(self, downstream_partitions_subset, downstream_partitions_def, upstream_partitions_def, current_time=None, dynamic_partitions_store=None):
        spec = self._spec()
        wanted = set()
        have = set(_af_keys(upstream_partitions_def, dynamic_partitions_store))
        down = list(downstream_partitions_subset.get_partition_keys()) if downstream_partitions_subset is not None else []
        for d in down:
            ups = af_key_up(spec, d)
            if ups is not None:
                wanted.update(ups)
        if not any(af_key_up(spec, d) is not None for d in down):
            for u in have:                                             # not a rollup: the upstream partitions whose mapped keys include this one
                try:
                    if set(af_key_down(spec, self._airflow_key(u))) & set(down):
                        wanted.add(u)
                except (AfKeyError, ValueError):
                    continue
        missing = sorted(wanted - have)
        return UpstreamPartitionsResult(
            partitions_subset=upstream_partitions_def.empty_subset().with_partition_keys(sorted(wanted & have)),
            required_but_nonexistent_subset=dg.StaticPartitionsDefinition(missing or ["_"]).empty_subset().with_partition_keys(missing))

    @property
    def description(self):
        return f"Airflow partition mapper: {self.spec_json}"


def af_airflow_time_key(grain, key):
    """A Dagster time-partition key as the key an Airflow producer records (`%Y-%m-%dT%H:%M:%S`)."""
    fmt = "%Y-%m-%d-%H:%M" if grain == "hourly" else "%Y-%m-%d"
    return _dtm.datetime.strptime(key, fmt).strftime("%Y-%m-%dT%H:%M:%S")


def af_keymap_tick(context, cfg):
    """One sensor tick: read the upstream assets' new partition materializations, map each key, register the downstream keys (dynamic set) and return the run requests.
    cfg: {"ups": [{"key": [...], "spec": spec, "time": grain or None}], "mode": "each" | "rollup" | "align", "down_dynamic": name or None, "down_static": [keys] or None}."""
    inst = context.instance
    st = json.loads(context.cursor) if context.cursor else {"ev": {}, "pend": {}}
    ev, pend = st["ev"], st["pend"]
    requests, add_keys = [], []
    known_dyn = set(inst.get_dynamic_partitions(cfg["down_dynamic"])) if cfg.get("down_dynamic") else set()

    def emit(down_key, rid):
        if cfg.get("down_static") is not None and down_key not in cfg["down_static"]:
            context.log.warning(f"downstream key {down_key!r} is not a partition of the asset; skipped")
            return
        if cfg.get("down_dynamic") and down_key not in known_dyn and down_key not in add_keys:
            add_keys.append(down_key)
        requests.append(dg.RunRequest(run_key=f"{rid}:{down_key}", partition_key=down_key))

    for i, up in enumerate(cfg["ups"]):
        name = "/".join(up["key"])
        res = inst.fetch_materializations(dg.AssetRecordsFilter(asset_key=dg.AssetKey(up["key"]), after_storage_id=ev.get(name, 0)), limit=500, ascending=True)
        for rec in res.records:
            ev[name] = max(ev.get(name, 0), rec.storage_id)
            if not rec.partition_key:
                continue
            try:
                akey = af_airflow_time_key(up["time"], rec.partition_key) if up.get("time") else rec.partition_key
                downs = af_key_down(up["spec"], akey)
            except (AfKeyError, ValueError) as e:
                context.log.warning(f"partition key {rec.partition_key!r} of {name}: {e}; no downstream run is queued for it")
                continue
            for d in downs:
                if cfg["mode"] == "each":
                    emit(d, rec.storage_id)
                elif cfg["mode"] == "rollup":
                    pend.setdefault(d, {})[akey] = rec.storage_id
                else:
                    pend.setdefault(d, {})[str(i)] = rec.storage_id
    if cfg["mode"] == "rollup":
        spec = cfg["ups"][0]["spec"]
        for d in sorted(pend):
            required = af_key_up(spec, d) or []
            arrived = {k: v for k, v in pend[d].items() if k in required}
            n = af_rollup_needed(spec)
            need = len(required) if n is None else (n if n > 0 else len(required) + n)
            if required and len(arrived) >= need:
                emit(d, max(arrived.values()))
                del pend[d]
    elif cfg["mode"] == "align":
        for d in sorted(pend):
            if len(pend[d]) == len(cfg["ups"]):
                emit(d, max(pend[d].values()))
                del pend[d]
    cursor = json.dumps({"ev": ev, "pend": pend}, sort_keys=True)
    if not requests:
        return dg.SensorResult(cursor=cursor, skip_reason=dg.SkipReason("no upstream partition has completed a downstream key"))
    return dg.SensorResult(run_requests=requests, cursor=cursor,
                           dynamic_partitions_requests=[dg.AddDynamicPartitionsRequest(partitions_def_name=cfg["down_dynamic"], partition_keys=add_keys)] if add_keys else [])
'''
