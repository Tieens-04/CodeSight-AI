"""Hardened PyYAML SafeLoader disabling anchors and aliases against Billion Laughs DoS."""

from __future__ import annotations

from typing import Any

import yaml


class NoAliasSafeLoader(yaml.SafeLoader):
    """YAML SafeLoader rejecting anchors/aliases to prevent Billion Laughs expansion DoS."""

    def compose_node(self, parent: yaml.Node | None, index: Any) -> yaml.Node | None:
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("YAML aliases are disabled for security.")
        return super().compose_node(parent, index)


__all__ = ["NoAliasSafeLoader"]
