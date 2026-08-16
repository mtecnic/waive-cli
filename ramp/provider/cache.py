"""TTL disk cache for endpoint discovery results.

Discovery is a few HTTP round-trips per endpoint. Caching keeps startup fast when
several endpoints are configured, and keeps a known-good model list available when an
endpoint is briefly unreachable.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ramp.provider.endpoint import ModelInfo
from ramp.util.log import get_logger

log = get_logger(__name__)

CACHE_VERSION = 1


@dataclass(slots=True)
class DiscoveryResult:
    """What probing one address found."""

    address: str
    healthy: bool
    models: list[ModelInfo] = field(default_factory=list)
    server: str | None = None
    discovered_at: float = 0.0
    latency_ms: float | None = None
    error: str | None = None

    def age_seconds(self, now: float | None = None) -> float:
        return (now if now is not None else time.time()) - self.discovered_at

    def is_fresh(self, ttl: float, now: float | None = None) -> bool:
        return self.age_seconds(now) < ttl

    def model_ids(self) -> list[str]:
        return [m.id for m in self.models]

    def find_model(self, name: str) -> ModelInfo | None:
        """Match by exact id, then by trailing path segment, then case-insensitively.

        vLLM reports ids like ``/app/models/unsloth--Qwen3.8-27B-NVFP4``; nobody wants
        to type that, so the short name has to resolve too.
        """
        for model in self.models:
            if model.id == name:
                return model
        for model in self.models:
            if model.short_name == name:
                return model
        lowered = name.lower()
        for model in self.models:
            if model.id.lower() == lowered or model.short_name.lower() == lowered:
                return model
        return None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["version"] = CACHE_VERSION
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> DiscoveryResult | None:
        if payload.get("version") != CACHE_VERSION:
            return None
        try:
            models = [ModelInfo(**m) for m in payload.get("models", [])]
            return cls(
                address=payload["address"],
                healthy=bool(payload.get("healthy")),
                models=models,
                server=payload.get("server"),
                discovered_at=float(payload.get("discovered_at") or 0.0),
                latency_ms=payload.get("latency_ms"),
                error=payload.get("error"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            log.warning("discarding malformed discovery cache entry: %s", exc)
            return None


class DiscoveryCache:
    """One JSON file per endpoint, under ``<root>/discovery/``."""

    def __init__(self, root: Path) -> None:
        self.root = root / "discovery"

    def path_for(self, address: str) -> Path:
        return self.root / f"{_slugify(address)}.json"

    def load(self, address: str) -> DiscoveryResult | None:
        path = self.path_for(address)
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("unreadable discovery cache %s: %s", path, exc)
            path.unlink(missing_ok=True)
            return None
        if not isinstance(payload, dict):
            path.unlink(missing_ok=True)
            return None
        return DiscoveryResult.from_dict(payload)

    def store(self, result: DiscoveryResult) -> None:
        path = self.path_for(result.address)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
        except OSError as exc:
            # A cache write failure must never break discovery itself.
            log.warning("could not write discovery cache %s: %s", path, exc)

    def invalidate(self, address: str) -> None:
        self.path_for(address).unlink(missing_ok=True)

    def clear(self) -> None:
        if not self.root.is_dir():
            return
        for path in self.root.glob("*.json"):
            path.unlink(missing_ok=True)

    def all(self) -> list[DiscoveryResult]:
        if not self.root.is_dir():
            return []
        results = []
        for path in sorted(self.root.glob("*.json")):
            result = self.load_path(path)
            if result is not None:
                results.append(result)
        return results

    def load_path(self, path: Path) -> DiscoveryResult | None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return DiscoveryResult.from_dict(payload) if isinstance(payload, dict) else None


_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _slugify(address: str) -> str:
    """Make a filesystem-safe key from a URL, keeping it recognisable."""
    trimmed = address.replace("http://", "").replace("https://", "").strip("/")
    return _UNSAFE.sub("_", trimmed) or "endpoint"
