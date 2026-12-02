"""Agent engines (README 3.5, 3.7) and the factory that picks one from the config."""

from __future__ import annotations

from prwright.config import Config
from prwright.engines.base import AgentEngine, AgentRequest, AgentResult, AgentStatus
from prwright.engines.opencode_cli import OpenCodeCliEngine, TrustedControls
from prwright.errors import ConfigError

__all__ = [
    "AgentEngine",
    "AgentRequest",
    "AgentResult",
    "AgentStatus",
    "OpenCodeCliEngine",
    "TrustedControls",
    "build_engine",
]


def build_engine(cfg: Config) -> AgentEngine:
    """Build the engine named by `engine.kind`.

    `fake` is rejected here: the `FakeEngine` is scripted by tests and never runs
    from a config file.
    """
    kind = cfg.engine.kind
    if kind == "opencode-cli":
        return OpenCodeCliEngine(cfg.engine, cfg.llm.key_env)
    raise ConfigError(f"engine kind {kind!r} cannot be built from configuration")
