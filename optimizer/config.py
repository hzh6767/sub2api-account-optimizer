from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(ValueError):
    """Describe invalid settings by name without echoing their contents."""


def _bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    text = value.strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    if not text:
        return default
    raise ConfigError(f"{name} must be a boolean")


def _int(name: str, default: int, *, maximum: int = 2_147_483_647) -> int:
    value = os.getenv(name, "").strip()
    if not value:
        return default
    if value.isascii() and value.isdecimal() and len(value) <= 10:
        result = int(value)
        if 1 <= result <= maximum:
            return result
    raise ConfigError(f"{name} must be an integer in [1, {maximum}]")


def _groups() -> tuple[int, ...]:
    groups = []
    for item in os.getenv("OPTIMIZER_GROUP_IDS", "7,59").split(","):
        text = item.strip()
        if (
            not text.isascii()
            or not text.isdecimal()
            or len(text) > 19
            or not 1 <= int(text) < 2**63
        ):
            raise ConfigError("OPTIMIZER_GROUP_IDS requires positive group IDs")
        groups.append(int(text))
    return tuple(dict.fromkeys(groups))


@dataclass(frozen=True)
class Config:
    root: Path
    group_ids: tuple[int, ...]
    database_host: str
    database_port: int
    database_name: str
    database_user: str
    database_password: str = field(repr=False)
    api_base_url: str
    apply_enabled: bool
    active_probes_enabled: bool
    targeted_test_safe: bool
    loop_interval_seconds: int
    round_timeout_seconds: int
    probe_model_preference: tuple[str, ...]
    admin_email: str
    admin_password: str = field(repr=False)
    admin_api_key_file: Path | None
    model_pricing_file: Path | None = None
    probe_input_tokens_estimate: int = 16
    probe_output_tokens_estimate: int = 1

    @classmethod
    def from_env(cls) -> Config:
        root = Path(os.getenv("OPTIMIZER_ROOT", "/app"))
        groups = _groups()
        key_file = os.getenv("SUB2API_ADMIN_API_KEY_FILE", "").strip()
        pricing_file = os.getenv(
            "SUB2API_MODEL_PRICING_FILE", "/app/config/model_pricing.json"
        ).strip()
        return cls(
            root=root,
            group_ids=groups,
            database_host=os.getenv("POSTGRES_HOST", "postgres"),
            database_port=_int("DATABASE_PORT", 5432, maximum=65535),
            database_name=os.getenv("POSTGRES_DB", "sub2api"),
            database_user=os.getenv("POSTGRES_USER", "sub2api"),
            database_password=os.getenv("POSTGRES_PASSWORD", ""),
            api_base_url=os.getenv("SUB2API_ADMIN_BASE_URL", "http://sub2api:8080"),
            apply_enabled=_bool("OPTIMIZER_APPLY_ENABLED", False),
            active_probes_enabled=_bool("OPTIMIZER_ACTIVE_PROBES_ENABLED", False),
            targeted_test_safe=_bool("OPTIMIZER_TARGETED_TEST_SAFE", False),
            loop_interval_seconds=_int("OPTIMIZER_LOOP_INTERVAL_SECONDS", 600),
            round_timeout_seconds=_int("OPTIMIZER_ROUND_TIMEOUT_SECONDS", 480),
            probe_model_preference=tuple(
                value.strip()
                for value in os.getenv(
                    "OPTIMIZER_PROBE_MODEL_PREFERENCE",
                    "gpt-5.6-terra,gpt-5.6-sol,gpt-5.5",
                ).split(",")
                if value.strip()
            ),
            admin_email=os.getenv("ADMIN_EMAIL", ""),
            admin_password=os.getenv("ADMIN_PASSWORD", ""),
            admin_api_key_file=Path(key_file) if key_file else None,
            model_pricing_file=Path(pricing_file) if pricing_file else None,
            probe_input_tokens_estimate=_int(
                "OPTIMIZER_PROBE_INPUT_TOKENS_ESTIMATE", 16
            ),
            probe_output_tokens_estimate=_int(
                "OPTIMIZER_PROBE_OUTPUT_TOKENS_ESTIMATE", 1
            ),
        )
