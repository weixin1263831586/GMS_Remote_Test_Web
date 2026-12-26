"""Shared retrieval, local semantic index and evidence budget.

Domain providers own access checks, source revisions and document content.
"""

from __future__ import annotations

from .evidence import evidence_followup_required, evidence_plan_context, summarize_evidence
from .grounded_answer import (
    AnswerEvidence,
    collect_answer_evidence,
    is_sts_command_lookup,
    parse_grounded_answer,
    sts_plan_commands,
    validate_grounded_answer,
)
from .intelligence import IntelligentRAG, IntelligentSource, understand_passages
from .passages import PASSAGE_LAYOUT, PASSAGE_SIZE, passage_match, split_document
from .semantic import (
    LocalEmbedding,
    VectorIndex,
    embedding_configuration_issue,
    local_embedding,
    local_reranker,
    owner_index_job,
    run_scheduled_index_batches,
    semantic_coverage,
)
from .service import (
    RankedBatch,
    RankingEvaluationCase,
    RetrievalHit,
    RetrievalResult,
    collect_ranked_sources,
    compact_observation,
    evaluate_ranking,
    evaluate_ranking_comparison,
    evaluate_root_cause_comparison,
    fuse_rankings,
)
from .structure import STRUCTURE_LAYOUT, StructuralSpan, document_structure, labelled_command_spans
from .understanding import PassageInsightIndex, passage_token


__all__ = [
    "PASSAGE_LAYOUT",
    "PASSAGE_SIZE",
    "STRUCTURE_LAYOUT",
    "AnswerEvidence",
    "IntelligentRAG",
    "IntelligentSource",
    "LocalEmbedding",
    "PassageInsightIndex",
    "RankedBatch",
    "RankingEvaluationCase",
    "RetrievalHit",
    "RetrievalResult",
    "StructuralSpan",
    "VectorIndex",
    "collect_answer_evidence",
    "collect_ranked_sources",
    "compact_observation",
    "document_structure",
    "embedding_configuration_issue",
    "evaluate_ranking",
    "evaluate_ranking_comparison",
    "evaluate_root_cause_comparison",
    "evidence_followup_required",
    "evidence_plan_context",
    "fuse_rankings",
    "is_sts_command_lookup",
    "labelled_command_spans",
    "local_embedding",
    "local_reranker",
    "owner_index_job",
    "parse_grounded_answer",
    "passage_match",
    "passage_token",
    "run_scheduled_index_batches",
    "semantic_coverage",
    "split_document",
    "sts_plan_commands",
    "summarize_evidence",
    "understand_passages",
    "validate_grounded_answer",
]
