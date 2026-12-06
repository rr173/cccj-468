import random
import unittest
from fractions import Fraction

from weight_lab.solver import Inequality, maximize


class SolverTests(unittest.TestCase):
    def test_simple_bounds_and_direction(self):
        result = maximize([1], [Inequality.create({0: 1}, 5)], 1)
        self.assertEqual(result.status, "optimal")
        self.assertEqual(result.objective, Fraction(5))
        self.assertEqual(result.values[0], Fraction(5))

        lower = maximize([-1], [Inequality.create({0: -1}, -3)], 1)
        self.assertEqual(lower.status, "optimal")
        self.assertEqual(lower.objective, Fraction(-3))
        self.assertEqual(lower.values[0], Fraction(3))

    def test_difference_and_sum_polytope(self):
        rows = [
            Inequality.create({0: 1}, 10),
            Inequality.create({0: -1}, -2),
            Inequality.create({1: 1}, 8),
            Inequality.create({1: -1}, -1),
            Inequality.create({0: 1, 1: 1}, 9),
            Inequality.create({0: -1, 1: -1}, -4),
            Inequality.create({0: 1, 1: -1}, 3),
            Inequality.create({0: -1, 1: 1}, -1),
        ]
        cases = [
            ([1, 1], Fraction(9)),
            ([-1, -1], Fraction(-4)),
            ([1, -1], Fraction(3)),
            ([-1, 1], Fraction(-1)),
        ]
        for objective, expected in cases:
            with self.subTest(objective=objective):
                result = maximize(objective, rows, 2)
                self.assertEqual(result.status, "optimal", result.message)
                self.assertEqual(result.objective, expected)

    def test_infeasible_and_unbounded(self):
        bad = [
            Inequality.create({0: 1}, 0),
            Inequality.create({0: -1}, -1),
        ]
        result = maximize([1], bad, 1)
        self.assertEqual(result.status, "infeasible")

        result = maximize([1], [], 1)
        self.assertEqual(result.status, "unbounded")

    def test_random_two_dimensional_lps_match_vertex_enumeration(self):
        rng = random.Random(20261206)
        for case_number in range(120):
            rows = [
                Inequality.create({0: 1}, 10),
                Inequality.create({0: -1}, 0),
                Inequality.create({1: 1}, 10),
                Inequality.create({1: -1}, 0),
            ]
            for _ in range(rng.randint(1, 6)):
                a = rng.randint(-2, 2)
                b = rng.randint(-2, 2)
                if a == 0 and b == 0:
                    continue
                rows.append(Inequality.create({0: a, 1: b}, rng.randint(-12, 12)))

            objective = [rng.randint(-3, 3), rng.randint(-3, 3)]
            result = maximize(objective, rows, 2)

            candidates: list[tuple[Fraction, Fraction]] = []
            for i, left in enumerate(rows):
                a1 = left.coefficients.get(0, Fraction(0))
                b1 = left.coefficients.get(1, Fraction(0))
                c1 = left.rhs
                for right in rows[i + 1 :]:
                    a2 = right.coefficients.get(0, Fraction(0))
                    b2 = right.coefficients.get(1, Fraction(0))
                    c2 = right.rhs
                    determinant = a1 * b2 - a2 * b1
                    if determinant == 0:
                        continue
                    x = (c1 * b2 - c2 * b1) / determinant
                    y = (a1 * c2 - a2 * c1) / determinant
                    feasible = all(
                        sum(
                            coefficient * (x if column == 0 else y)
                            for column, coefficient in row.coefficients.items()
                        )
                        <= row.rhs
                        for row in rows
                    )
                    if feasible:
                        candidates.append((x, y))

            if not candidates:
                self.assertEqual(
                    result.status,
                    "infeasible",
                    f"case {case_number}: no feasible vertex but solver={result.status}",
                )
                continue

            expected = max(
                objective[0] * x + objective[1] * y for x, y in candidates
            )
            self.assertEqual(
                result.status,
                "optimal",
                f"case {case_number}: {result.message}",
            )
            self.assertEqual(
                result.objective,
                expected,
                f"case {case_number}: solver={result.objective}, expected={expected}, "
                f"rows={[(r.coefficients, str(r.rhs)) for r in rows]}",
            )
            x, y = result.values
            self.assertTrue(
                all(
                    sum(
                        coefficient * (x if column == 0 else y)
                        for column, coefficient in row.coefficients.items()
                    )
                    <= row.rhs
                    for row in rows
                )
            )


if __name__ == "__main__":
    unittest.main()
