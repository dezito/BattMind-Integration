"""Charts with more than one visible y-axis name each axis; charts with one axis stay without a name."""
from __future__ import annotations

import json
import re

import yaml

from custom_components.battmind.management.dashboard_build import TEMPLATE, template_text

TEXTS = TEMPLATE.parent.parent / "texts"
KEYS = ("axis_price", "axis_consumption", "axis_total")


def _nodes(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _nodes(value)
    elif isinstance(node, list):
        for item in node:
            yield from _nodes(item)


def _charts():
    content = yaml.safe_load(template_text())
    return [
        n for n in _nodes(content)
        if n.get("type") == "custom:apexcharts-card" and isinstance(n.get("yaxis"), list) and all(isinstance(a, dict) for a in n["yaxis"])
    ]


def _visible(chart):
    return [axis for axis in chart["yaxis"] if axis.get("show", True) is not False]


def _title(axis):
    return (axis.get("apex_config") or {}).get("title")


def _events(chart):
    apex = chart.get("apex_config") or {}
    if not isinstance(apex, dict):  # a what-if chart takes all of it from a config-template-card variable
        return None
    return (apex.get("chart") or {}).get("events")


def test_every_visible_axis_of_a_chart_with_several_axes_has_a_name() -> None:
    several = [chart for chart in _charts() if len(_visible(chart)) > 1]
    assert len(several) == 2  # the price chart and one more
    for chart in several:
        for axis in _visible(chart):
            title = _title(axis)
            assert title and title["rotate"] == -90 and re.fullmatch(r"@@\w+@@|kWh", title["text"]), axis
        assert all(_title(axis) is None for axis in chart["yaxis"] if axis not in _visible(chart))


def test_charts_with_one_visible_axis_have_no_name() -> None:
    for chart in _charts():
        if len(_visible(chart)) <= 1:
            assert all(_title(axis) is None for axis in chart["yaxis"])
            assert not _events(chart)


def test_the_names_are_placed_by_the_same_code_in_every_chart() -> None:
    """The names are put above the plot after every draw: ApexCharts alone centres them beside the axis."""
    codes = set()
    for chart in _charts():
        if len(_visible(chart)) > 1:
            events = _events(chart)
            assert set(events) == {"mounted", "updated"}
            codes.update(events.values())
    assert len(codes) == 1
    code = codes.pop()
    assert code.startswith("EVAL:function(chart)") and ".apexcharts-yaxis-title-text" in code
    assert "${" not in code and "@@" not in code  # config-template-card and the placeholders leave it alone
    assert "try {" in code and "catch (error)" in code  # a failure here would leave the card without data


def test_the_charts_keep_their_height() -> None:
    heights = [chart["apex_config"]["chart"].get("height") for chart in _charts() if len(_visible(chart)) > 1]
    assert heights.count("300px") == 1  # the price chart


def _series(chart, axis):
    return [series for series in chart["series"] if series.get("yaxis_id") == axis["id"]]


def test_an_axis_named_by_a_unit_shows_the_unit_of_its_series() -> None:
    named = []
    for chart in _charts():
        shared = chart.get("all_series_config", {}).get("unit")
        for axis in chart["yaxis"]:
            title = _title(axis)
            if title and title["text"] == "kWh":
                assert {series.get("unit", shared) for series in _series(chart, axis)} == {title["text"]}, axis
                named.append(axis["id"])
    assert sorted(named) == ["solar"]


def test_every_language_has_short_axis_names() -> None:
    files = sorted(TEXTS.glob("*.json"))
    assert len(files) == 5
    for path in files:
        texts = json.loads(path.read_text(encoding="utf-8"))["dashboard"]
        for key in KEYS:
            value = texts[key]
            assert value and len(value) <= 10 and not set(value) & set("'\""), (path.name, key, value)
