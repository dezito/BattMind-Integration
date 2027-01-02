"""Derived values of a what-if result for the dashboard.

The what-if view is made of standard cards (markdown and charts), which only format values. Everything that is
calculated from a simulation lives here, so it is tested in Python: the interval rates of a capacity range, the best
month, the payback of a battery or module and the plain-language summary of the module comparison.

Nothing is invented: a value that cannot be calculated from the result stays ``None`` and the sentence or row that
needs it is left out (never filled with 0).
"""
from .series import duration_text, module_count_label, plural_category, spread
from .modules import _expected_gain, payback_series
from .view import build_view

__all__ = [
    "_expected_gain", "build_view", "duration_text", "module_count_label", "payback_series", "plural_category", "spread",
]
