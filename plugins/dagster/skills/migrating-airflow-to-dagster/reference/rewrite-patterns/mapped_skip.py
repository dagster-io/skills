"""Pattern: mapped instances that SKIP (AirflowSkipException in the mapped task or a `.map()` transform, exit 99). Airflow drops them from the mapped result (success values only) and skips the task below when ALL skip.
Dagster (verified): `Out(is_required=False)` on the mapped op, nothing yielded for a skipped item; index-keyed values sorted in the collector; a `None` return would be a value, not a skip."""
import dagster as dg

ITEMS = {"v": ["skip_hello", "hi", "skip_hallo", "hola", "hey"]}


@dg.op(out=dg.DynamicOut(is_required=False))
def fan_out_indexed():
    for i, s in enumerate(ITEMS["v"]):
        yield dg.DynamicOutput((i, s), mapping_key=str(i))                      # the key is the index: Airflow's map_index


def transform(string: str) -> str:                                                # the original `.map()` function / task body, verbatim: it raises where Airflow skips
    if string.startswith("skip"):
        raise SkipItem(f"Skipping {string}")
    return "Say " + string + "!"


class SkipItem(Exception):
    """stands for AirflowSkipException"""


@dg.op(out=dg.Out(is_required=False))                                             # optional: an item that skips yields no output
def process_item(item):
    i, s = item
    try:
        value = transform(s)
    except SkipItem:
        return                                                                    # generator without a yield: no output, the item is dropped (its step ends success; Dagster has no per-item skipped state)
    yield dg.Output((i, value))


@dg.op
def collect_ordered(results: list) -> list:
    return [v for _, v in sorted(results)]                                        # successes in index order, skipped items absent: what Airflow's XCom pull returns


@dg.graph_asset
def mapped_with_skips() -> list:
    return collect_ordered(fan_out_indexed().map(process_item).collect())          # every item skipped: the collector is skipped and the asset is not materialized (Airflow: downstream skipped)


defs = dg.Definitions(assets=[mapped_with_skips])
