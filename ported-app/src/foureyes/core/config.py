"""Configuration loading and component selection (design doc 3.4, 3.6 item 11)."""
from __future__ import annotations

import importlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SRC_DIR = Path(__file__).resolve().parents[2]
CONFIG_DIR = SRC_DIR / "config"
PROMPTS_DIR = SRC_DIR / "prompts"


def default_data_dir() -> Path:
    return Path(os.environ.get("FOUREYES_DATA_DIR", SRC_DIR / "data")).resolve()


@dataclass
class Config:
    phase: int
    components: dict[str, str]
    flags: dict[str, bool]
    limits: dict[str, Any]
    data_dir: Path = field(default_factory=default_data_dir)

    def flag(self, name: str) -> bool:
        return bool(self.flags.get(name, False))

    def component(self, name: str) -> Any:
        return load_component(self.components[name])


def load_component(path: str) -> Any:
    module, _, attr = path.partition(":")
    return getattr(importlib.import_module(module), attr)


def load_limits(config_dir: Path = CONFIG_DIR) -> dict[str, Any]:
    return yaml.safe_load((config_dir / "limits.yaml").read_text())


def load_config(phase: int | str | None = None, config_dir: Path = CONFIG_DIR,
                data_dir: Path | None = None) -> Config:
    phase = int(phase or os.environ.get("FOUREYES_PHASE", 1))
    raw = yaml.safe_load((config_dir / f"phase{phase}.yaml").read_text())
    return Config(phase=raw["phase"], components=raw["components"], flags=raw.get("flags", {}),
                  limits=load_limits(config_dir), data_dir=Path(data_dir) if data_dir else default_data_dir())
