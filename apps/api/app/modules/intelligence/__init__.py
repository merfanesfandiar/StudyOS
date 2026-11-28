"""Phase 11 ML intelligence layer.

The package is intentionally split so each concern can be tested alone:

* :mod:`features` — the versioned numeric contract.
* :mod:`artifact` — framework-independent JSON model serving.
* :mod:`baselines` — deterministic estimates and their uncertainty.
* :mod:`registry` — lifecycle and the promotion gate.
* :mod:`datasets` — label derivation and leakage-safe splits.
* :mod:`training` — offline fit and baseline comparison.
* :mod:`orchestrator` — inference, provenance and prediction recording.
* :mod:`routing` — measured model-tier advice.
* :mod:`router` — the read-only API.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from app.core.config import get_settings
from app.modules.intelligence.orchestrator import ArtifactCache, IntelligenceOrchestrator


@lru_cache(maxsize=4)
def _orchestrator_for(root: str) -> IntelligenceOrchestrator:
    return IntelligenceOrchestrator(ArtifactCache(Path(root)))


def default_orchestrator() -> IntelligenceOrchestrator:
    """Process-wide orchestrator for the configured artifact directory."""
    return _orchestrator_for(str(get_settings().ml_artifact_dir))


def reset_orchestrators() -> None:
    """Test hook: forget cached artifact readers after a settings change."""
    _orchestrator_for.cache_clear()


__all__ = [
    "ArtifactCache",
    "IntelligenceOrchestrator",
    "default_orchestrator",
    "reset_orchestrators",
]
