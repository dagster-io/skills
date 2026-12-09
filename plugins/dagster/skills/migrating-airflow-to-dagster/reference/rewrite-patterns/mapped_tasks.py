"""Pattern: dynamic task mapping (`.expand(...)`). NATIVE: graph asset with `DynamicOut(is_required=False)`, `.map`, `.collect` (below; zero items skips everything below, the run succeeds). FALLBACK: the loop `mapped_in_python`."""
import dagster as dg


def process(item: int) -> int:
    return item * 2


@dg.asset
def mapped_in_python() -> list[int]:
    items = [1, 2, 3]                                                  # the expand() argument: a literal or an upstream value
    return [process(i) for i in items]


ITEMS = {"v": [1, 2, 3], "groups": ["US", "CH"]}                                                  # the expand() argument (the tests change it)


@dg.op(out=dg.DynamicOut(is_required=False))
def fan_out():
    for i in ITEMS["v"]:
        yield dg.DynamicOutput(i, mapping_key=str(i))                       # nothing yielded when ITEMS is empty: everything below is skipped


@dg.op(out=dg.DynamicOut())
def fan_out_required():
    for i in ITEMS["v"]:
        yield dg.DynamicOutput(i, mapping_key=str(i))


@dg.op(retry_policy=dg.RetryPolicy(max_retries=2))                    # per-item retries
def process_item(i: int) -> int:
    return process(i)


@dg.op(out=dg.DynamicOut())
def fan_out_none():
    for i in ITEMS["v"]:
        yield dg.DynamicOutput(i, mapping_key=str(i))


@dg.op
def process_item_no_result(i: int):                                       # mapped task with NO return value (a side effect: a pool-limited call, a print): leave the return UNANNOTATED
    process(i)                                                            # NOT `-> None`: a `None`-annotated (Nothing) mapped output cannot be collected, the collecting step fails with FileNotFoundError (verified)


@dg.op
def collect_none_results(results: list) -> None:
    return None


@dg.graph_asset
def mapped_no_result() -> None:
    return collect_none_results(fan_out_none().map(process_item_no_result).collect())


# --- a MAPPED TASK GROUP (`@task_group ... .expand(country=[...])`): a `@dg.graph` (the group body) mapped over the items; the collected list is in item order (`map_indexes=1` is `collected[1]`) ---
@dg.op(out=dg.DynamicOut(is_required=False))
def fan_out_groups():
    for i, c in enumerate(ITEMS["groups"]):
        yield dg.DynamicOutput((i, c), mapping_key=c.lower())                  # carry the index: the collector restores Airflow's order


@dg.op
def group_extract(item) -> tuple:
    i, country = item
    return i, f"extracted-{country}"                                       # a member task of the group, called once per item


@dg.op
def group_write(extracted: tuple) -> tuple:
    return extracted                                                       # a downstream task in the group (an S3 write, ...): one step per item as well


@dg.graph
def group_body(item):
    return group_write(group_extract(item))


@dg.op
def collect_groups(results: list) -> list:
    return [v for _, v in sorted(results)]                                 # values in item order: [US, CH]; `[1]` is what `map_indexes=1` pulled (Airflow: `[CH]`)


@dg.graph_asset
def mapped_group() -> list:
    return collect_groups(fan_out_groups().map(group_body).collect())


@dg.op
def collect_items(results: list[int]) -> list[int]:
    return sorted(results)


@dg.graph_asset
def mapped_in_graph() -> list[int]:
    return collect_items(fan_out().map(process_item).collect())


@dg.op(out=dg.DynamicOut())
def fan_out_failing():
    for i in [1, 2, 3]:
        yield dg.DynamicOutput(i, mapping_key=str(i))


@dg.op
def process_item_failing(i: int) -> int:
    if i == 2:
        raise RuntimeError("item 2 failed")                              # Airflow: that mapped instance fails, the others run, the task after is upstream_failed
    return i


@dg.graph_asset
def mapped_with_a_failure() -> list[int]:
    return collect_items(fan_out_failing().map(process_item_failing).collect())


# ALTERNATIVE: items known ahead, each a tracked re-runnable unit: DynamicPartitionsDefinition.
items = dg.DynamicPartitionsDefinition(name="mapped_items")


@dg.asset(partitions_def=items)
def per_item(context: dg.AssetExecutionContext) -> str:
    return f"processed {context.partition_key}"


@dg.graph_asset
def mapped_in_graph_runs_on_empty() -> list:
    return collect_items(fan_out_required().map(process_item).collect())   # the default form: with zero items the collecting step still runs, with []


defs = dg.Definitions(assets=[mapped_group, mapped_no_result, mapped_in_python, mapped_in_graph, mapped_in_graph_runs_on_empty, mapped_with_a_failure, per_item])
