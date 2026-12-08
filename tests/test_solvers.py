from __future__ import annotations

import gc
import operator
import os
import weakref
from typing import TYPE_CHECKING, NamedTuple
from unittest.mock import Mock

import numpy.testing as npt
import pytest

import ilpy
from ilpy.expressions import Expression, Variable

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from ilpy._constants import VariableType

# XFAIL gurobi tests if the requested license mode is unavailable:
# - `gurobi` needs a full license
# - `gurobi-restricted` needs at least the bundled/size-limited pip license
#   (which is poisoned if GRB_LICENSE_FILE is set but points to a stale file)
from ilpy.solver_backends import _gurobi_license_problem, create_solver_backend

gu_marks = []
try:
    create_solver_backend(ilpy.Preference.Gurobi)
    import gurobipy as gb

    HAVE_GUROBI = True
except Exception as e:
    gu_marks.append(pytest.mark.xfail(reason=f"Gurobi error: {e}"))
    gb = None
    HAVE_GUROBI = False

gr_marks = []
try:
    create_solver_backend(ilpy.Preference.GurobiRestricted)
except Exception as e:
    gr_marks.append(pytest.mark.xfail(reason=f"Gurobi restricted error: {e}"))

# CuOpt requires the cuopt-cu12 wheel AND a visible CUDA device. Mark
# xfail when either is absent so the suite runs everywhere.
cuopt_marks = []
try:
    create_solver_backend(ilpy.Preference.CuOpt)
except Exception as e:
    cuopt_marks.append(pytest.mark.xfail(reason=f"cuOpt unavailable: {e}"))

PREFS = [
    pytest.param(ilpy.Preference.Scip, id="scip"),
    pytest.param(ilpy.Preference.Gurobi, marks=gu_marks, id="gurobi"),
    pytest.param(
        ilpy.Preference.GurobiRestricted, marks=gr_marks, id="gurobi-restricted"
    ),
    pytest.param(ilpy.Preference.CuOpt, marks=cuopt_marks, id="cuopt"),
]


# just a bunch of variables to use in tests
X = [Variable(f"x{i}", index=i) for i in range(10)]


class Case(NamedTuple):
    objective: Sequence[float] | Expression | ilpy.Objective
    constraints: Iterable[tuple | Expression | ilpy.Constraint] = ()
    sense: ilpy.Sense | str = ilpy.Sense.Minimize
    variable_type: VariableType | str = ilpy.VariableType.Continuous
    expectation: Sequence[float] | None = None


CASES = [
    Case(
        objective=[1, 1, 1, 1, 0.5, 1, 1, 1, 1, 1],
        constraints=[([1, 1, 1, 1, 1, 1, 1, 1, 1, 1], "=", 1)],
        variable_type=ilpy.VariableType.Binary,
        expectation=[0, 0, 0, 0, 1, 0, 0, 0, 0, 0],
    ),
    Case(
        objective=[2, 3],
        constraints=[
            ([3, 2], ilpy.Relation.GreaterEqual, 10),
            ([1, 2], ilpy.Relation.GreaterEqual, 8),
        ],
        expectation=[1, 3.5],
    ),
    Case(
        objective=2 * X[0] + 3 * X[1],
        constraints=[3 * X[0] + 2 * X[1] >= 10, 1 * X[0] + 2 * X[1] >= 8],
        expectation=[1, 3.5],
    ),
    Case(
        objective=X[0] ** 2,
        constraints=[X[0] <= -3],
        expectation=[-3],
    ),
]


@pytest.mark.parametrize("preference", PREFS)
@pytest.mark.parametrize("case", CASES)
def test_solve(preference: ilpy.Preference, case: Case) -> None:
    kwargs = case._asdict()
    expectation = kwargs.pop("expectation")
    mock = Mock()
    try:
        solution = ilpy.solve(**kwargs, preference=preference, on_event=mock)
    except NotImplementedError as e:
        # CuOpt is linear-only: quadratic objectives/constraints raise
        # NotImplementedError. For every other backend a NotImplementedError
        # is a real regression, so only xfail on CuOpt and re-raise otherwise.
        if preference != ilpy.Preference.CuOpt:
            raise
        pytest.xfail(f"CuOpt backend does not support this case: {e}")
    npt.assert_allclose(solution, expectation)
    assert mock.call_count > 0
    assert all(
        "event_type" in x.args[0] and "backend" in x.args[0]
        for x in mock.call_args_list
    )


@pytest.mark.skipif(gb is None, reason="Gurobipy not installed")
@pytest.mark.parametrize("case", CASES)
def test_gurobipy_solve(case: Case) -> None:
    # just a sanity check to ensure that our solutions match gurobipy's
    kwargs = case._asdict()
    expectation = kwargs.pop("expectation")
    npt.assert_allclose(_gurobipy_solve(**kwargs), expectation)


def _gurobipy_solve(
    objective: list[float],
    constraints: list[tuple[list[float], ilpy.Relation | str, float]],
    sense: ilpy.Sense | int = ilpy.Sense.Minimize,
    verbose: bool = False,
    variable_type: ilpy.VariableType | str = ilpy.VariableType.Continuous,
) -> list[float]:
    """Solve a linear program using Gurobipy.

    This is used for testing purposes only: it uses Gurobipy's API directly
    instead of going through ilpy.

    Examples
    --------
    >>> gurobipy_solve([2, 3], [([3, 2], ">=", 10), ([1, 2], ">=", 8)])
    [1.0, 3.5]
    """
    if isinstance(objective, Expression):
        objective = objective.as_objective().get_coefficients()

    n_vars = len(objective)

    model = gb.Model()
    model.params.OutputFlag = int(verbose)

    # map ilpy variable types to gurobipy variable types
    vtype = {
        ilpy.VariableType.Continuous: gb.GRB.CONTINUOUS,
        ilpy.VariableType.Binary: gb.GRB.BINARY,
        ilpy.VariableType.Integer: gb.GRB.INTEGER,
        gb.GRB.CONTINUOUS: gb.GRB.CONTINUOUS,
        gb.GRB.BINARY: gb.GRB.BINARY,
        gb.GRB.INTEGER: gb.GRB.INTEGER,
    }[variable_type]
    # ilpy uses infinite bounds by default, but Gurobi uses 0 to infinity by default
    x = model.addVars(n_vars, lb=-gb.GRB.INFINITY, vtype=vtype)

    # map ilpy senses to gurobipy senses
    _sense = {
        gb.GRB.MINIMIZE: gb.GRB.MINIMIZE,
        gb.GRB.MAXIMIZE: gb.GRB.MAXIMIZE,
        ilpy.Sense.Minimize: gb.GRB.MINIMIZE,
        ilpy.Sense.Maximize: gb.GRB.MAXIMIZE,
    }[sense]
    objective = sum(objective[i] * x[i] for i in range(n_vars))
    model.setObjective(objective, _sense)

    # map ilpy relations to gurobipy relations
    _op_map = {
        ilpy.Relation.GreaterEqual: operator.ge,
        ilpy.Relation.LessEqual: operator.le,
        ilpy.Relation.Equal: operator.eq,
        ">=": operator.ge,
        "<=": operator.le,
        "=": operator.eq,
    }

    # add constraints to the model
    qcoefs: dict[tuple[int, int], float]
    for c in constraints:
        if isinstance(c, Expression):
            # convert ilpy expressions to gurobipy constraints
            _c = c.as_constraint()
            coefs, qcoefs, relation, val = (
                _c.get_coefficients(),
                _c.get_quadratic_coefficients(),
                _c.get_relation(),
                _c.get_value(),
            )
        else:
            _coefs, relation, val = c
            coefs = dict(enumerate(_coefs))
            qcoefs = {}
        left = sum(lcoef * x[idx] for idx, lcoef in coefs.items())
        for (i, j), qcoef in qcoefs.items():
            left += qcoef * x[i] * x[j]
        model.addConstr(_op_map[relation](left, val))

    model.optimize()
    return [getattr(x[i], "x", 0) for i in range(n_vars)]


@pytest.mark.skipif(os.name == "nt", reason="very slow on windows CI for some reason.")
@pytest.mark.parametrize("preference", PREFS)
def test_non_convex_quadratic(preference: ilpy.Preference) -> None:
    # currently, just a smoke test to make sure we don't crash on solve.
    obj = ilpy.Objective()
    obj.set_quadratic_coefficient(0, 0, -1)  # quadratic term (-x^2)

    solver = ilpy.Solver(1, ilpy.VariableType.Continuous, preference=preference)
    if preference == ilpy.Preference.CuOpt:
        # CuOpt is a linear MIP solver; QP/MIQP is documented as
        # NotImplementedError on this backend.
        with pytest.raises(NotImplementedError):
            solver.set_objective(obj)
        return
    solver.set_objective(obj)

    constraint = ilpy.Constraint()
    constraint.set_coefficient(0, 1)
    constraint.set_value(1)
    solver.add_constraint(constraint)

    # Gurobi will give zeros and SCIP will give something like -9999999987
    assert solver.solve() is not None


def test_solution_indexing() -> None:
    """Test that we can use a Variable instance to index into a solution."""
    solver = ilpy.Solver(5, ilpy.VariableType.Continuous)
    solution = solver.solve()
    x = ilpy.Variable("x", index=0)
    _ = solution[x]  # smoke test
    solution[x] = 2  # can be used to set too
    assert solution[x] == 2


@pytest.mark.parametrize("preference", PREFS)
def test_solve_twice(preference: ilpy.Preference) -> None:
    solver = ilpy.Solver(2, ilpy.VariableType.Integer, preference=preference)
    x1 = ilpy.Variable("x1", index=0)
    x2 = ilpy.Variable("x2", index=1)

    solver.set_objective((x1 + x2).as_objective(ilpy.Maximize))

    c0 = ilpy.Constraints()
    c0.add(x1 + x2 <= 10)
    c0.add(2 * x1 + 3 * x2 >= 12)
    c0.add(x1 - x2 <= 5)

    c1 = ilpy.Constraints()
    c1.add(x1 + x2 <= 10)
    c1.add(2 * x1 + 3 * x2 >= 12)
    c1.add(x1 - x2 >= 5)

    # initial solve
    solver.set_constraints(c0)
    solution = solver.solve()
    assert list(solution) == [7, 3]
    assert solution.get_value() == 10

    # add a constraint and check that the solution has changed
    solver.set_constraints(c1)
    solution = solver.solve()
    assert list(solution) != [7, 3]


@pytest.mark.parametrize("preference", PREFS)
def test_timeout_without_solution(preference: ilpy.Preference) -> None:
    x = ilpy.Variable("x", index=0)
    y = ilpy.Variable("y", index=1)
    solver = ilpy.Solver(2, ilpy.Integer, preference=preference)
    solver.set_objective((x + y).as_objective())
    solver.add_constraint(2 * x + 2 * y == 1)  # no integer solution
    solver.set_timeout(0)
    solution = solver.solve()
    assert solution.status == ilpy.SolverStatus.TIMELIMIT
    assert list(solution) == [0, 0]


@pytest.mark.skipif(bool(cuopt_marks), reason="cuOpt unavailable")
def test_cuopt_status_map() -> None:
    from cuopt.linear_programming.solver.solver_wrapper import (
        LPTerminationStatus,
        MILPTerminationStatus,
    )

    from ilpy.solver_backends._cuopt import STATUS_MAP

    S = ilpy.SolverStatus
    assert STATUS_MAP[MILPTerminationStatus.TimeLimit] == S.TIMELIMIT
    assert STATUS_MAP[MILPTerminationStatus.FeasibleFound] == S.SUBOPTIMAL
    assert STATUS_MAP[LPTerminationStatus.IterationLimit] == S.NODELIMIT


@pytest.mark.parametrize("preference", PREFS)
def test_variable_types(preference: ilpy.Preference) -> None:
    x = ilpy.Variable("x", index=0)
    y = ilpy.Variable("y", index=1)
    solver = ilpy.Solver(2, ilpy.Continuous, {0: ilpy.Binary}, preference=preference)
    solver.set_objective((x + y).as_objective(ilpy.Maximize))
    solver.add_constraint(x <= 5.5)
    solver.add_constraint(y <= 5.5)
    npt.assert_allclose(list(solver.solve()), [1, 5.5])


@pytest.mark.parametrize("preference", PREFS)
def test_set_constraints_replaces(preference: ilpy.Preference) -> None:
    x = ilpy.Variable("x", index=0)
    solver = ilpy.Solver(1, ilpy.Continuous, preference=preference)
    solver.set_objective(x.as_objective(ilpy.Maximize))
    solver.add_constraint(x <= 1)
    if preference != ilpy.Preference.CuOpt:  # cuOpt doesn't support quadratics
        solver.add_constraint(x * x <= 4)

    new = ilpy.Constraints()
    new.add(x <= 10)
    solver.set_constraints(new)
    npt.assert_allclose(list(solver.solve()), [10])


@pytest.mark.parametrize("name", ["scip", "Gurobi", "gurobirestricted", "cuopt"])
def test_preference_from_string(name: str) -> None:
    try:
        create_solver_backend(name)
    except RuntimeError:
        pass  # backend unavailable here, but the name itself was recognized


def test_unknown_preference_string() -> None:
    with pytest.raises(ValueError, match="Unknown preference 'cplex'"):
        create_solver_backend("cplex")


@pytest.mark.parametrize("preference", PREFS)
def test_replace_quadratic_objective(preference: ilpy.Preference) -> None:
    if preference == ilpy.Preference.CuOpt:
        pytest.skip("cuOpt doesn't support quadratic objectives")
    x = ilpy.Variable("x", index=0)
    y = ilpy.Variable("y", index=1)
    solver = ilpy.Solver(2, ilpy.Continuous, preference=preference)
    for constraint in (x >= -10, x <= 10, y >= -10, y <= 10):
        solver.add_constraint(constraint)

    # each objective should fully replace the previous one
    solver.set_objective((100 * y).as_objective())
    solver.set_objective((x * x - 2 * x).as_objective())
    solver.set_objective((x * x + 2 * x).as_objective())  # min at x=-1
    solution = solver.solve()
    assert solution[0] == pytest.approx(-1, abs=1e-6)
    assert solution.get_value() == pytest.approx(-1, abs=1e-6)


def test_scip_solution_time() -> None:
    # solving time only grows, so the final time can't be less than any time
    # reported during the solve (makes no assumption about how long it takes)
    times: list[float] = []
    x = ilpy.Variable("x", index=0)
    solution = ilpy.solve(
        x,
        [x >= 1],
        preference=ilpy.Preference.Scip,
        on_event=lambda e: times.append(e["deterministic_time"]),
    )
    assert times
    assert solution.time >= max(times)


@pytest.mark.parametrize("preference", PREFS)
def test_solve_constraint_var_not_in_objective(preference: ilpy.Preference) -> None:
    x = ilpy.Variable("x", index=0)
    y = ilpy.Variable("y", index=1)  # only appears in constraints
    solution = ilpy.solve(x, [x + y >= 1, y <= 0.25], preference=preference)
    npt.assert_allclose(list(solution), [0.75, 0.25])


@pytest.mark.skipif(not HAVE_GUROBI, reason="Gurobi unavailable")
def test_gurobi_solution_limit() -> None:
    solver = ilpy.Solver(5, ilpy.Binary, preference=ilpy.Preference.Gurobi)
    solver.set_objective(
        ilpy.Objective.from_coefficients([1, 8, 4, 11, 7], sense=ilpy.Maximize)
    )
    solver.add_constraint(ilpy.Constraint.from_coefficients([1, 6, 11, 3, 8], value=15))
    model = solver.native_model()
    model.Params.SolutionLimit = 1
    solution = solver.solve()
    assert solution.status == ilpy.SolverStatus.SOLUTIONLIMIT
    assert solution.objective_value == model.ObjVal > 0


@pytest.mark.parametrize("preference", PREFS)
def test_solve_objective_with_sense(preference: ilpy.Preference) -> None:
    x = ilpy.Variable("x", index=0)
    obj = ilpy.Objective.from_coefficients([1])
    solution = ilpy.solve(obj, [x <= 3, x >= -3], "maximize", preference=preference)
    assert list(solution) == [3]
    assert obj.get_sense() == ilpy.Minimize  # caller's objective is untouched

    # without `sense`, the objective's own sense is used
    obj = ilpy.Objective.from_coefficients([1], sense=ilpy.Maximize)
    solution = ilpy.solve(obj, [x <= 3, x >= -3], preference=preference)
    assert list(solution) == [3]


@pytest.mark.parametrize("preference", PREFS)
def test_event_data_has_no_placeholders(preference: ilpy.Preference) -> None:
    x = ilpy.Variable("x", index=0)
    events: list[ilpy.EventData] = []
    ilpy.solve(x, [x >= 1], preference=preference, on_event=events.append)
    for event in events:
        assert ... not in event.values()


@pytest.mark.parametrize("preference", PREFS)
def test_objective_beyond_num_variables(preference: ilpy.Preference) -> None:
    x = [ilpy.Variable(f"x{i}", index=i) for i in range(3)]
    solver = ilpy.Solver(2, ilpy.Continuous, preference=preference)
    with pytest.raises(ValueError, match="num_variables"):
        solver.set_objective(x[0] + x[1] - 100 * x[2])
    # trailing zeros are fine
    solver.set_objective(ilpy.Objective.from_coefficients([1, 1, 0]))


@pytest.mark.parametrize("preference", PREFS)
def test_variable_types_keyed_by_variable(preference: ilpy.Preference) -> None:
    x = ilpy.Variable("x", index=0)
    solver = ilpy.Solver(1, ilpy.Continuous, {x: ilpy.Integer}, preference=preference)
    solver.set_objective(-x)
    solver.add_constraint(x <= 2.5)
    assert list(solver.solve()) == [2]


@pytest.mark.parametrize("preference", PREFS)
def test_solver_is_freed(preference: ilpy.Preference) -> None:
    x = ilpy.Variable("x", index=0)
    solver = ilpy.Solver(1, ilpy.Binary, preference=preference)
    solver.set_objective(x)
    solver.solve()
    ref = weakref.ref(solver._backend)
    del solver
    gc.collect()
    assert ref() is None


def test_license_problem_drops_traceback(monkeypatch: pytest.MonkeyPatch) -> None:
    gp = pytest.importorskip("gurobipy")
    try:
        for error in (gp.GurobiError(10009, "License expired"), OSError("boom")):
            monkeypatch.setattr(gp, "Env", Mock(side_effect=error))
            _gurobi_license_problem.cache_clear()
            problem = _gurobi_license_problem()
            assert problem is error
            assert problem.__traceback__ is None
    finally:
        _gurobi_license_problem.cache_clear()
