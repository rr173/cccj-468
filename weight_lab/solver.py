"""Exact linear programming helpers for interval measurement evidence.

The evidence constraints are small linear inequalities over non-negative mass
variables.  The solver uses Fraction and a two-phase simplex implementation so
that decimal bounds are checked exactly rather than with floating point.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Iterable, Mapping, Sequence


def as_fraction(value: object) -> Fraction:
    """Convert decimal strings/numbers to an exact Fraction."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        # JSON numbers are commonly decoded to float; use their shortest
        # decimal lexical form so e.g. 0.1 remains the intended bound.
        return Fraction(str(value))
    text = str(value).strip()
    if not text:
        raise ValueError("empty numeric bound")
    return Fraction(text)


def decimal_text(value: Fraction, digits: int = 12) -> str:
    """Render a Fraction as a compact decimal string when practical."""
    if value.denominator == 1:
        return str(value.numerator)
    # Exact terminating decimal.
    denominator = value.denominator
    factors = {2: 0, 5: 0}
    remaining = denominator
    for prime in (2, 5):
        while remaining % prime == 0:
            factors[prime] += 1
            remaining //= prime
    if remaining == 1:
        scale = max(factors[2], factors[5])
        scaled = value * (10 ** scale)
        whole = scaled.numerator // scaled.denominator
        sign = "-" if whole < 0 else ""
        whole = abs(whole)
        text = str(whole).rjust(scale + 1, "0")
        if scale == 0:
            return f"{sign}{text}"
        return f"{sign}{text[:-scale]}.{text[-scale:]}"

    rounded = round(float(value), digits)
    return f"{rounded:.{digits}f}".rstrip("0").rstrip(".")


@dataclass(frozen=True)
class Inequality:
    """A single linear inequality ``sum(coeff[j] * x[j]) <= rhs``."""

    coefficients: Mapping[int, Fraction]
    rhs: Fraction
    source_id: str = ""
    kind: str = "bound"
    label: str = ""

    @classmethod
    def create(
        cls,
        coefficients: Mapping[int, object],
        rhs: object,
        source_id: str = "",
        kind: str = "bound",
        label: str = "",
    ) -> "Inequality":
        return cls(
            coefficients={int(k): as_fraction(v) for k, v in coefficients.items()},
            rhs=as_fraction(rhs),
            source_id=str(source_id),
            kind=kind,
            label=label,
        )


@dataclass
class LPResult:
    status: str  # optimal | infeasible | unbounded
    objective: Fraction | None = None
    values: list[Fraction] = field(default_factory=list)
    message: str = ""


def _pivot(table: list[list[Fraction]], basis: list[int], enter: int, pivot_row: int) -> None:
    pivot_value = table[pivot_row][enter]
    if pivot_value == 0:
        raise ValueError("cannot pivot on zero")
    table[pivot_row] = [value / pivot_value for value in table[pivot_row]]
    for row_index, row in enumerate(table):
        if row_index == pivot_row:
            continue
        factor = row[enter]
        if factor != 0:
            table[row_index] = [
                current - factor * pivot_value_cell
                for current, pivot_value_cell in zip(row, table[pivot_row])
            ]
    basis[pivot_row] = enter


def _simplex(table: list[list[Fraction]], basis: list[int], constraint_count: int, variable_count: int) -> None:
    """Run Bland-rule simplex; the objective row is the last table row."""
    rhs_column = variable_count
    objective_row = constraint_count

    while True:
        enter = -1
        # Bland's entering rule: lowest-index negative reduced cost.
        for column in range(variable_count):
            if table[objective_row][column] < 0:
                enter = column
                break
        if enter == -1:
            return

        leaving = -1
        best_ratio: Fraction | None = None
        best_basis_index: int | None = None
        for row_index in range(constraint_count):
            coefficient = table[row_index][enter]
            if coefficient <= 0:
                continue
            ratio = table[row_index][rhs_column] / coefficient
            basic_column = basis[row_index]
            if (
                best_ratio is None
                or ratio < best_ratio
                or (ratio == best_ratio and basic_column < (best_basis_index or 10**18))
            ):
                best_ratio = ratio
                leaving = row_index
                best_basis_index = basic_column

        if leaving == -1:
            raise LpUnbounded("linear program is unbounded")
        _pivot(table, basis, enter, leaving)


class LpUnbounded(Exception):
    pass


def maximize(
    objective: Sequence[object],
    inequalities: Sequence[Inequality | Mapping[int, object] | tuple[Mapping[int, object], object]],
    variable_count: int | None = None,
) -> LPResult:
    """Maximize ``objective · x`` subject to Ax <= b and x >= 0."""
    c = [as_fraction(value) for value in objective]
    if variable_count is None:
        variable_count = len(c)
    n = variable_count
    if len(c) != n:
        raise ValueError("objective length does not match variable_count")

    rows: list[Inequality] = []
    for item in inequalities:
        if isinstance(item, Inequality):
            rows.append(item)
        elif isinstance(item, Mapping):
            raise TypeError("raw inequality must be a (coefficients, rhs) tuple")
        else:
            coeff, rhs = item
            rows.append(Inequality.create(coeff, rhs))

    m = len(rows)
    if m == 0:
        if any(value > 0 for value in c):
            return LPResult("unbounded", message="no constraints and positive objective")
        return LPResult("optimal", Fraction(0), [Fraction(0) for _ in range(n)])

    negative_rhs = [row.rhs < 0 for row in rows]
    artificial_count = sum(negative_rhs)
    slack_count = m
    total_columns = n + slack_count + artificial_count
    rhs_col = total_columns

    table: list[list[Fraction]] = []
    basis: list[int] = []
    artificial_number = 0

    for i, inequality in enumerate(rows):
        row = [Fraction(0) for _ in range(total_columns + 1)]
        for column, coefficient in inequality.coefficients.items():
            if column < 0 or column >= n:
                raise ValueError(f"coefficient column {column} outside variables")
            row[column] = coefficient
        row[n + i] = Fraction(1)  # slack
        row[rhs_col] = inequality.rhs

        if inequality.rhs < 0:
            row = [-value for value in row]
            artificial_column = n + slack_count + artificial_number
            row[artificial_column] = Fraction(1)
            basis.append(artificial_column)
            artificial_number += 1
        else:
            basis.append(n + i)
        table.append(row)

    # Phase I objective: maximize -sum(artificial variables).  In the
    # z - c^T x tableau convention its initial row has +1 in artificial cols.
    phase_one_objective = [Fraction(0) for _ in range(total_columns + 1)]
    for artificial_index in range(artificial_count):
        phase_one_objective[n + slack_count + artificial_index] = Fraction(1)
    table.append(phase_one_objective)

    # Canonicalize the phase-I objective against its artificial basics.
    for row_index, basic_column in enumerate(basis):
        if basic_column >= n + slack_count:
            factor = table[-1][basic_column]
            if factor != 0:
                table[-1] = [
                    value - factor * pivot_value
                    for value, pivot_value in zip(table[-1], table[row_index])
                ]

    try:
        _simplex(table, basis, m, total_columns)
    except LpUnbounded:
        return LPResult("unbounded", message="phase I unexpectedly unbounded")

    phase_one_value = table[-1][rhs_col]
    if phase_one_value < 0:
        return LPResult("infeasible", message="phase I found no feasible point")

    # Drive any zero-valued artificial basic variables out of the basis.
    redundant_rows: set[int] = set()
    for row_index in range(m):
        basic_column = basis[row_index]
        if basic_column < n + slack_count:
            continue
        # A feasible phase-I optimum forces this artificial value to zero.
        candidate = next(
            (
                column
                for column in range(n + slack_count)
                if table[row_index][column] != 0
            ),
            -1,
        )
        if candidate >= 0:
            _pivot(table, basis, candidate, row_index)
        else:
            redundant_rows.add(row_index)

    kept_rows = [i for i in range(m) if i not in redundant_rows]
    kept_columns = list(range(n + slack_count))
    phase_two_columns = n + slack_count

    phase_two_table: list[list[Fraction]] = []
    phase_two_basis: list[int] = []
    for row_index in kept_rows:
        phase_two_table.append(
            [table[row_index][column] for column in kept_columns]
            + [table[row_index][rhs_col]]
        )
        phase_two_basis.append(basis[row_index])

    objective_row = [Fraction(0) for _ in range(phase_two_columns + 1)]
    for j in range(n):
        objective_row[j] = -c[j]
    phase_two_table.append(objective_row)

    # Canonicalize phase-II objective against the current feasible basis.
    for row_index, basic_column in enumerate(phase_two_basis):
        factor = phase_two_table[-1][basic_column]
        if factor != 0:
            phase_two_table[-1] = [
                value - factor * pivot_value
                for value, pivot_value in zip(
                    phase_two_table[-1], phase_two_table[row_index]
                )
            ]

    try:
        _simplex(
            phase_two_table,
            phase_two_basis,
            len(kept_rows),
            phase_two_columns,
        )
    except LpUnbounded:
        return LPResult("unbounded", message="objective is unbounded")

    values = [Fraction(0) for _ in range(n)]
    for row_index, basic_column in enumerate(phase_two_basis):
        if basic_column < n:
            values[basic_column] = phase_two_table[row_index][
                phase_two_columns
            ]
    objective_value = phase_two_table[-1][phase_two_columns]
    return LPResult("optimal", objective_value, values)


def feasible(inequalities: Sequence[Inequality], variable_count: int) -> bool:
    result = maximize([Fraction(0)] * variable_count, inequalities, variable_count)
    return result.status == "optimal"
