"""compose_surface names the declared sources whose stored value is empty, for any shape of data. No Postgres."""

import json
from types import SimpleNamespace

from nous.a2ui.tools import register_a2ui_tools
from nous.api.tools import ToolDispatcher


class Service:
    async def push_built(self, built, **kwargs):
        return "s1"


class Composer:
    def __init__(self, data_model):
        self.data_model = data_model

    async def compose(self, intent, **kwargs):
        built = SimpleNamespace(data_model=self.data_model)
        return SimpleNamespace(built=built, app_spec={}, fallback=False, repairs=0)


async def test_empty_sources_lists_the_declared_keys_that_are_empty() -> None:
    data = {
        "full": [{"a": 1}],
        "none": [],
        "series": {"kind": "series", "points": []},
        "one": {"name": "x", "points": 42},  # an object with an integer `points`: no crash
        "count": 0,
        "undeclared": [],
    }
    dispatcher = ToolDispatcher()
    register_a2ui_tools(dispatcher, Service(), composer=Composer(data))
    declared = [{"source": "s", "key": key} for key in ("full", "none", "series", "one", "count", "absent")]
    text, is_error = await dispatcher.dispatch("compose_surface", {"intent": "x", "data_sources": declared})
    assert not is_error, text
    assert json.loads(text)["empty_sources"] == ["none", "series", "absent"]
