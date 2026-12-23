"""Discover bundled CLI adapters. Import only modules in this package."""

import logging
import re
from importlib import import_module
from pkgutil import iter_modules

from ._base import Adapter, Capabilities, PlainCommand


def valid_id(key):
    return key not in {"you", "start", "agents"} and bool(re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", key))


def load_adapters():
    result = {}
    for module in iter_modules(__path__):
        if module.name.startswith("_"):
            continue
        try:
            adapter = import_module("." + module.name, __name__).adapter
            if not isinstance(adapter, Adapter) or not adapter.name or not adapter.binary:
                raise ValueError("适配器需要提供名称和启动命令")
            if not isinstance(adapter.capabilities, Capabilities):
                raise ValueError("适配器需要使用 Capabilities 声明能力")
            if not valid_id(adapter.id) or adapter.id in result:
                raise ValueError(f"无效或重复的 Agent ID {adapter.id}")
            result[adapter.id] = adapter
        except Exception as exc:
            # Isolate an unavailable plugin from the other providers.
            logging.warning("无法加载适配器 %s: %s", module.name, exc)
    return dict(sorted(result.items(), key=lambda pair: (pair[1].order, pair[0])))


ADAPTERS = load_adapters()
PLAIN = PlainCommand()


def adapter_for(key, command):
    """Bind by executable so an ID can be replaced by an ordinary command."""
    preferred = ADAPTERS.get(key)
    if preferred and preferred.matches(key, command):
        return preferred
    for adapter in ADAPTERS.values():
        if adapter is preferred:
            continue
        try:
            if adapter.matches(key, command):
                return adapter
        except Exception as exc:
            logging.warning("适配器 %s 无法识别命令 (%s)", adapter.id, type(exc).__name__)
    return PLAIN
