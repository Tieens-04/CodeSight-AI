"""Hardened PyYAML SafeLoader disabling anchors and aliases against Billion Laughs DoS."""

from __future__ import annotations

from typing import Any, Final

import yaml

MAX_YAML_DEPTH: Final[int] = 32


class NoAliasSafeLoader(yaml.SafeLoader):
    """YAML SafeLoader rejecting aliases and excessive nesting depth against DoS."""

    _node_depth: int = 0

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._node_depth = 0

    def compose_node(self, parent: yaml.Node | None, index: Any) -> yaml.Node | None:
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("YAML aliases are disabled for security.")
        self._node_depth += 1
        try:
            if self._node_depth > MAX_YAML_DEPTH:
                raise yaml.YAMLError(
                    f"YAML nesting depth exceeds maximum allowed depth ({MAX_YAML_DEPTH})."
                )
            return super().compose_node(parent, index)
        finally:
            self._node_depth -= 1


__all__ = ["MAX_YAML_DEPTH", "NoAliasSafeLoader"]
