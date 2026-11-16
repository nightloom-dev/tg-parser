"""The dependency rule: core imports no platform SDK and no adapter.

Run through test_pipeline.py at the repo root.
"""

import pathlib
import re


def test_core_never_imports_a_platform():
    """The boundary, checked rather than trusted. registry.py resolves adapters
    by name at runtime, which is exactly why no import here names one."""
    core = pathlib.Path(__file__).parent.parent / "src" / "tgparser" / "core"
    platform = re.compile(r"^\s*(?:from|import)\s+(telethon|aiogram|aiohttp|openai\.)", re.M)
    upward = re.compile(r"^\s*from\s+\.\.(sources|delivery)", re.M)
    for module in sorted(core.glob("*.py")):
        text = module.read_text()
        assert not platform.search(text), f"a platform SDK leaked into core/{module.name}"
        assert not upward.search(text), f"core/{module.name} imports downwards into an adapter"
