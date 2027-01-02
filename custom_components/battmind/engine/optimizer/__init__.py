"""Whole horizon optimisation - dynamic programming over the battery level.

Instead of rules run one after another, every hour of the plan (days_to_predict) gets one
of the actions charge_if_needed() can execute, chosen so the total cost of the horizon is
as low as possible. One action per hour means the battery never charges and discharges in
the same hour. It controls the battery (switch optimizer_control) or is shown next to the
rules; the rule based plan is simulated with the same model, so the totals can be compared.
"""
from ...utils.grid_hours import FOR_STORM, FOR_TARGET
from .models import (
    FRACTIONS, GRID_CLOSED, GRID_FORCED, GRID_RELEASED, HOLD, MIN_GRID_CHARGE_KWH, SOLAR_BLOCK_MARGIN, OptimizerConfig,
    OptimizerHour, OptimizerResult, Rerun, Solved, TooMuchWork, _Tables, _TargetTables,
)
from .step import _allowed, _later, standby_curve_share, step_hour, storm_holds
from .level_target import (
    LEVEL_TARGET_MARGIN, LEVEL_TARGET_RULE, _before_target, _step_in_plan, charge_before_target, enforce_level_target,
    level_at_target, set_target_needs, target_levels, target_needs, target_shortfall,
)
from .rules import _unaged_left, discharge_taper_cuts, enforce_max_age, enforce_storm_floor, storm_holds_not_needed, taper_cuts
from .solver import carry_floor, optimize, optimize_chosen, optimize_per_day, optimize_with_rules
from .explain import (
    CHOSEN_HOUR_RULE, FULL_CHARGE_RULE, GRID_CHARGE_SWITCHES, RULE_SWITCHES, breakdown, explain, grid_costs, requirement_cost,
    sale_use_prices, simulate, without_solar_and_battery,
)

__all__ = [
    "CHOSEN_HOUR_RULE", "FOR_STORM", "FOR_TARGET", "FRACTIONS", "FULL_CHARGE_RULE", "GRID_CHARGE_SWITCHES", "GRID_CLOSED",
    "GRID_FORCED", "GRID_RELEASED", "HOLD", "LEVEL_TARGET_MARGIN", "LEVEL_TARGET_RULE", "MIN_GRID_CHARGE_KWH", "RULE_SWITCHES",
    "SOLAR_BLOCK_MARGIN", "OptimizerConfig", "OptimizerHour", "OptimizerResult", "Rerun", "Solved", "TooMuchWork", "_Tables",
    "_TargetTables", "_allowed", "_before_target", "_later", "_step_in_plan", "_unaged_left", "breakdown", "carry_floor",
    "charge_before_target", "discharge_taper_cuts", "enforce_level_target", "enforce_max_age", "enforce_storm_floor", "explain",
    "grid_costs", "level_at_target", "optimize", "optimize_chosen", "optimize_per_day", "optimize_with_rules", "requirement_cost",
    "sale_use_prices", "set_target_needs", "simulate", "standby_curve_share", "step_hour", "storm_holds",
    "storm_holds_not_needed", "taper_cuts", "target_levels", "target_needs", "target_shortfall", "without_solar_and_battery",
]
