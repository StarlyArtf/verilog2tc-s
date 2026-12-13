import unittest

from verilog2tc.tc_layout_config import PhaseTimeBudgets
from verilog2tc.tc_search_budget import PhaseTimeout, SearchBudget, failure_kind


class SearchBudgetTests(unittest.TestCase):
    def test_budget_exhaustion_has_distinct_failure_kind(self):
        budget = SearchBudget(PhaseTimeBudgets(placement=0.000001))
        budget.switch("placement")
        with self.assertRaises(PhaseTimeout):
            while True:
                budget.check()
        self.assertEqual(budget.failure_kind(), "budget_exhausted")

    def test_quality_rejection_is_distinct_from_budget_exhaustion(self):
        budget = SearchBudget(PhaseTimeBudgets())
        self.assertEqual(
            failure_kind(budget, [{"error": "mandatory structure invariant"}]),
            "quality_protected",
        )

    def test_general_search_failure_is_not_reported_as_budget(self):
        budget = SearchBudget(PhaseTimeBudgets())
        self.assertEqual(
            failure_kind(budget, [{"error": "unresolved net"}]),
            "no_legal_candidate",
        )


if __name__ == "__main__":
    unittest.main()
