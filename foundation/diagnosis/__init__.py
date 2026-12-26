"""Canonical diagnosis domain package (evidence, gate, read model, version, repository, service)."""

from __future__ import annotations

from . import evidence, gate, read_model, repository, service, version
from .repository import (
    DiagnosisRepository,
    bind_diagnosis_repository,
    bound_diagnosis_repository,
    record_diagnosis_observation,
)
from .service import (
    EvidenceBatch,
    RequiredEvidenceUnavailableError,
    run_diagnosis,
)


__all__ = [
    "DiagnosisRepository",
    "EvidenceBatch",
    "RequiredEvidenceUnavailableError",
    "bind_diagnosis_repository",
    "bound_diagnosis_repository",
    "evidence",
    "gate",
    "read_model",
    "record_diagnosis_observation",
    "repository",
    "run_diagnosis",
    "service",
    "version",
]
