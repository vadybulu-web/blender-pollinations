"""Загрузка config/render_profiles.yaml и config/product_config.yaml.

Работает ВНУТРИ Blender, где нет PyYAML: если `import yaml` не удался, используется
маленький встроенный парсер подмножества YAML (вложенные словари, скаляры, комментарии) —
его хватает для наших конфигов. Только stdlib.
"""

from __future__ import annotations

import ast
import os
from typing import Any, Dict


def _scalar(text: str) -> Any:
    text = text.strip()
    if text == "":
        return None
    if text[0] in "\"'":
        try:
            return ast.literal_eval(text)
        except (ValueError, SyntaxError):
            return text.strip("\"'")
    low = text.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "~"):
        return None
    for conv in (int, float):
        try:
            return conv(text)
        except ValueError:
            pass
    return text


def _strip_comment(line: str) -> str:
    out, quote = [], ""
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            break
        out.append(ch)
    return "".join(out).rstrip()


def mini_yaml(text: str) -> Dict[str, Any]:
    root: Dict[str, Any] = {}
    stack = [(-1, root)]
    for raw in text.splitlines():
        line = _strip_comment(raw)
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        key, sep, value = line.strip().partition(":")
        if not sep:
            raise ValueError(f"unsupported YAML line: {raw!r}")
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        key = key.strip().strip("\"'")
        if value.strip() == "":
            child: Dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _scalar(value)
    return root


def load_yaml(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        text = fh.read()
    try:
        import yaml  # type: ignore

        return yaml.safe_load(text) or {}
    except ImportError:
        return mini_yaml(text)


BUILTIN_PROFILES = {
    "quality": {"width": 1024, "height": 1024, "engine": "CYCLES", "samples": 64,
                "model": "black-forest-labs/flux.1-kontext-pro", "fps": 24},
}


def default_config_dir() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config")


def load_profile(name: str, config_dir: str = "") -> Dict[str, Any]:
    path = os.path.join(config_dir or default_config_dir(), "render_profiles.yaml")
    profiles = dict(BUILTIN_PROFILES)
    if os.path.exists(path):
        profiles.update(load_yaml(path).get("profiles", {}) or {})
    if name not in profiles:
        raise KeyError(f"unknown render profile {name!r}; available: {', '.join(sorted(profiles))}")
    return dict(profiles[name])


def load_product(name: str, config_dir: str = "") -> Dict[str, Any]:
    path = os.path.join(config_dir or default_config_dir(), "product_config.yaml")
    base = {"prompt_prefix": "", "prompt_suffix": "", "negative_prompt": ""}
    if not os.path.exists(path):
        if name:
            raise KeyError(f"product_config.yaml not found, cannot use product {name!r}")
        return base
    data = load_yaml(path)
    base.update(data.get("default", {}) or {})
    if name:
        products = data.get("products", {}) or {}
        if name not in products:
            raise KeyError(f"unknown product {name!r}; available: {', '.join(sorted(products))}")
        base.update(products[name])
    return base
