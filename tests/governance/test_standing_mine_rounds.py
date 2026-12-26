"""The fifth round became permanent by the operator's ruling of 2026-09-25."""

from beidou_governance.policy import STANDING_MINE_ROUNDS, Policy


def test_mine_round_budget_matches_the_standing_limit() -> None:
    assert Policy().max_mine_rounds_per_window == STANDING_MINE_ROUNDS == 5
