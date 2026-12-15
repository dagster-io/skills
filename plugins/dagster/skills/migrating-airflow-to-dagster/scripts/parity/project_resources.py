"""The resources a merged project gives every asset, collected the way `dg` loads the project's `defs/` folder."""
import importlib
import re
from pathlib import Path

import dagster as dg

_DEFS_MODULE = re.compile(r"^\s*@(?:dg\.|dagster\.)?definitions\b|=\s*(?:dg\.|dagster\.)?Definitions\(", re.M)


def _definitions_of(value):
    if isinstance(value, dg.Definitions):
        return value
    if type(value).__name__ != "LazyDefinitions" or getattr(value, "has_context_arg", False):
        return None  # a function that takes a ComponentLoadContext cannot be called here: its resources are not collected
    return value()


def _project_root(defs_dir: Path) -> Path:
    """The folder `{{ project_root }}` resolves to: the nearest one with a pyproject.toml or setup.py, else the folder above `src/`."""
    for d in defs_dir.parents:
        if (d / "pyproject.toml").is_file() or (d / "setup.py").is_file():
            return d
    return defs_dir.parents[2] if defs_dir.parents[1].name == "src" else defs_dir.parents[1]


def project_resources(pkg: str, own_stem: str | None = None) -> tuple[dict, list[str]]:
    """Resources from every `@dg.definitions` / `Definitions` module directly under `<pkg>.defs` (plus `own_stem`, the DAG module under test)
    and from the components under `defs/registry_resources/`. Returns the resources and the stems of the modules read. A module that fails to import raises RuntimeError, as it would fail `dg`."""
    defs_dir = Path(next(iter(importlib.import_module(f"{pkg}.defs").__path__)))
    resources: dict = {}
    loaded: list[str] = []
    for f in sorted(defs_dir.glob("*.py")):
        if f.stem == "__init__" or (f.stem != own_stem and not _DEFS_MODULE.search(f.read_text(errors="replace"))):
            continue  # a sibling DAG module is not part of this run (its assets would collide)
        try:
            module = importlib.import_module(f"{pkg}.defs.{f.stem}")
        except Exception as e:
            raise RuntimeError(f"the project's definitions module defs/{f.name} failed to load: {type(e).__name__}: {str(e)[:300]}") from e
        loaded.append(f.stem)
        for value in list(vars(module).values()):
            defs = _definitions_of(value)
            if defs is not None:
                resources.update(dict(defs.resources or {}))
    if (defs_dir / "registry_resources" / "defs.yaml").is_file():
        try:
            resources.update(dict(dg.load_defs(importlib.import_module(f"{pkg}.defs.registry_resources"), project_root=_project_root(defs_dir)).resources or {}))
        except Exception as e:
            raise RuntimeError(f"the project's defs/registry_resources failed to load: {type(e).__name__}: {str(e)[:300]}") from e
    return resources, loaded
