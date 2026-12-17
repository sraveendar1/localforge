"""litellm, loaded the first time it's used.

Importing litellm takes over two seconds, almost all of the backend's start-up, and a session that only
uses local models or a CLI login never needs it. Modules write `from wednesday.lazy_litellm import litellm`
and use it exactly like the module: reading, setting and deleting attributes (tests replace
`litellm.completion`) all go to the real module, imported on first touch.
"""
from __future__ import annotations

import importlib
from typing import Any


class _LazyModule:
    __slots__ = ("_name", "_module")

    def __init__(self, name: str) -> None:
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_module", None)

    def _load(self) -> Any:
        module = object.__getattribute__(self, "_module")
        if module is None:
            module = importlib.import_module(object.__getattribute__(self, "_name"))
            object.__setattr__(self, "_module", module)
        return module

    def __getattr__(self, attr: str) -> Any:
        return getattr(self._load(), attr)

    def __setattr__(self, attr: str, value: Any) -> None:
        setattr(self._load(), attr, value)

    def __delattr__(self, attr: str) -> None:
        delattr(self._load(), attr)

    def __repr__(self) -> str:
        return f"<lazy module {object.__getattribute__(self, '_name')!r}>"


litellm: Any = _LazyModule("litellm")


def completion(*args: Any, **kwargs: Any) -> Any:
    """litellm.completion, looked up at call time (so a replaced litellm.completion is used too)."""
    return litellm.completion(*args, **kwargs)
