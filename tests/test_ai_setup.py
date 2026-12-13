"""docs/ai-setup.md: the prompt users paste into an AI chat names the blueprint's inputs, the blueprints' paths and
files of this repository, so an assistant never works from names that do not exist."""
from __future__ import annotations

import json
import pathlib
import re

from homeassistant.util import yaml as yaml_util

from custom_components.battmind.const import DOMAIN
from custom_components.battmind.management.blueprint_install import SOURCE

ROOT = pathlib.Path(__file__).parents[1]
DOCS = ROOT / "docs"
PAGE = DOCS / "ai-setup.md"
BLUEPRINT = SOURCE / "battery_control.yaml"
RAW = "https://raw.githubusercontent.com/dezito/BattMind-Integration/main/"


def _text() -> str:
    return PAGE.read_text(encoding="utf-8").replace("\r\n", "\n")


def _inputs() -> set[str]:
    """Every input of the blueprint, also the ones inside a section."""
    names: set[str] = set()
    for key, value in yaml_util.parse_yaml(BLUEPRINT.read_text(encoding="utf-8"))["blueprint"]["input"].items():
        if isinstance(value, dict) and "input" in value:
            names.update(value["input"])
        else:
            names.add(key)
    return names


def test_the_fallback_list_has_every_input_of_the_blueprint_and_no_other() -> None:
    """The list is for an assistant that cannot open the blueprint: a missing input is never filled in, and Home
    Assistant silently drops a name that is not an input, so a setting the user believes in would do nothing."""
    listed = re.search(r"these are the names:\n(.*?)\n\s*- ", _text(), re.S)
    assert listed, "the prompt has no list of the blueprint's inputs"
    assert set(re.findall(r"`([a-z0-9_]+)`", listed.group(1))) == _inputs()


def test_the_prompt_names_files_that_exist() -> None:
    text = _text()
    raw = re.findall(re.escape(RAW) + r"(\S+)", text)
    assert raw
    for path in raw:
        assert (ROOT / path).is_file(), path
    for name in set(re.findall(r"\b([a-z0-9-]+\.md)\b", text)):
        assert any(path for path in DOCS.rglob(name) if "development" not in path.parts), name
    paths = re.findall(rf"\b{DOMAIN}/([a-z0-9_]+\.yaml)\b", text)
    assert BLUEPRINT.name in paths
    for name in paths:
        assert (SOURCE / name).is_file(), name


def test_the_prompt_gives_the_home_assistant_version_and_the_blueprint_names_of_the_repository() -> None:
    text = _text()
    minimum = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))["homeassistant"]
    assert re.findall(r"needs (\d{4}\.\d+) or newer", text) == [minimum.removesuffix(".0")]
    flat = re.sub(r"\s+", " ", text)
    for name in re.findall(rf"\b{DOMAIN}/([a-z0-9_]+\.yaml)\b", text):
        title = yaml_util.parse_yaml((SOURCE / name).read_text(encoding="utf-8"))["blueprint"]["name"]
        assert f"**{title}**" in flat, title
