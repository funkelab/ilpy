from __future__ import annotations

import warnings
from enum import IntEnum, auto
from functools import cache

from ._base import SolverBackend

__all__ = ["Preference", "SolverBackend", "create_solver_backend"]

# number of variables used to probe for the size-limited license bundled with pip
# `gurobipy` (capped at 2000). Deliberately well above that cap, so this stays
# valid if Gurobi ever raises it.
_GUROBI_PROBE_SIZE = 10_001


class Preference(IntEnum):
    """Preference for a solver backend.

    A "full" Gurobi license means one that is *not* the size-limited license
    bundled with the `gurobipy` pip wheel. See
    https://support.gurobi.com/hc/en-us/articles/360051597492

    - `Any`: Use Gurobi if a full license is available, otherwise fall back
      to SCIP. The bundled size-limited license is treated as "no license" to
      avoid silent "Model too large" failures on problems with >2000 variables.
    - `Scip`: Use SCIP. Raises if `pyscipopt` is not installed.
    - `Gurobi`: Use Gurobi; requires a full license. Raises otherwise. Use
      `GurobiRestricted` if you only have the bundled pip license.
    - `GurobiRestricted`: Use Gurobi with whatever license resolves
      (including the bundled size-limited pip license). Suitable for small
      problems (<2000 variables); larger ones will fail at solve time.
    - `CuOpt`: Use NVIDIA cuOpt (GPU-accelerated, Apache-2.0). Useful for
      very large MIPs on sites without a Gurobi seat; quadratic
      objectives/constraints are not supported by this backend. Raises if
      ``cuopt-cu12`` is not installed; on hosts where the wheel is present
      but no CUDA device is visible, the underlying ``rmm`` library raises
      ``CUDARuntimeError`` during ``cuopt`` import, which surfaces here as a
      backend-creation failure (no explicit device probe is performed).
    """

    Any = auto()
    Scip = auto()
    Gurobi = auto()
    GurobiRestricted = auto()
    CuOpt = auto()


def create_solver_backend(preference: Preference | str) -> SolverBackend:
    """Create a solver backend based on the preference."""
    if not isinstance(preference, Preference):
        # case-insensitive name lookup (e.g. "cuopt" -> Preference.CuOpt)
        names = {p.name.lower(): p for p in Preference}
        if (key := str(preference).lower()) not in names:
            raise ValueError(
                f"Unknown preference {preference!r}. Options: {', '.join(names)}"
            )
        preference = names[key]

    to_try = []
    if preference in (Preference.Any, Preference.Gurobi):
        problem = _gurobi_license_problem()
        if problem is None:
            to_try.append(("_gurobi", "GurobiSolver"))
        elif preference == Preference.Gurobi:
            raise RuntimeError(f"Gurobi license is not available: {problem}")
        elif isinstance(problem, Exception):
            # a license is configured but broken: don't silently fall back
            warnings.warn(
                "Gurobi license check failed, falling back to other backends: "
                f"{problem}",
                stacklevel=2,
            )
    if preference in (Preference.Any, Preference.Scip):
        to_try.append(("_scip", "ScipSolver"))
    if preference in (Preference.Any, Preference.GurobiRestricted):
        to_try.append(("_gurobi", "GurobiSolver"))
    # CuOpt is opt-in only (not part of `Any`): it requires a CUDA device
    # and the cuopt-cu12 wheel, so callers must request it explicitly.
    if preference == Preference.CuOpt:
        to_try.append(("_cuopt", "CuOptSolver"))

    errors: list[tuple[str, BaseException]] = []
    for modname, clsname in to_try:
        import_mod = f"ilpy.solver_backends.{modname}"
        try:
            mod = __import__(import_mod, fromlist=[clsname])
            cls = getattr(mod, clsname)
            backend = cls()
            assert isinstance(backend, SolverBackend)
            return backend
        except Exception as e:  # pragma: no cover
            errors.append((f"{import_mod}::{clsname}", e))

    raise RuntimeError(  # pragma: no cover
        "Failed to create a solver backend. Tried:\n\n"
        + "\n".join(f"- {name}:\n    {e}" for name, e in errors)
    )


@cache
def _gurobi_license_problem() -> str | Exception | None:
    """Return None if a real (non size-limited) Gurobi license is available.

    Otherwise, return a string describing an expected reason (`gurobipy` not
    installed, or only the size-limited license), or the exception raised for
    any unexpected failure (e.g. an invalid, expired, or version-mismatched
    license, or an unreachable token server).

    Delegates license resolution to gurobipy itself so every documented search
    location is honored — the `GRB_LICENSE_FILE` environment variable, the
    user's home directory, and the platform-specific shared install directory
    (`/opt/gurobi` on Linux, `/Library/gurobi` on macOS, `C:\\gurobi` on
    Windows). See
    https://support.gurobi.com/hc/en-us/articles/360013417211

    The pip/conda `gurobipy` wheel ships with a bundled size-limited license
    (max 2000 variables). We treat that case as "no license" so callers can fall
    back to SCIP for larger problems. License metadata can't tell the two apart
    (e.g. token-server licenses also report `LicenseID == 0`), so we probe the
    limit directly: optimizing a model well over it raises `SIZE_LIMIT_EXCEEDED`
    only under the size-limited license.
    """
    try:
        import gurobipy as gp
    except ImportError:
        return "`gurobipy` is not installed"
    try:
        # empty=True defers license validation until start()
        with gp.Env(empty=True) as env:
            # silence the startup banner and the "Restricted license" notice
            env.setParam("OutputFlag", 0)
            env.start()
            with gp.Model(env=env) as model:
                # TimeLimit=0 makes this a ~ms no-op under a full license
                model.Params.TimeLimit = 0
                model.addVars(_GUROBI_PROBE_SIZE)
                model.optimize()
    except gp.GurobiError as e:
        if e.errno == gp.GRB.Error.SIZE_LIMIT_EXCEEDED:
            return (
                "only the size-limited license bundled with `gurobipy` was found "
                "(use `Preference.GurobiRestricted` for small problems)"
            )
        # drop the traceback: it keeps the probe's Env/Model alive in the cache,
        # and freeing them after gurobipy is torn down segfaults at shutdown
        return e.with_traceback(None)
    except Exception as e:
        return e.with_traceback(None)
    return None
