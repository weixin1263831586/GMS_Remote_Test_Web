"""Issue reference retrieval and evidence-based similarity ranking."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from features.redmine.client import RedmineClient
from features.redmine.utils import similarity_level


if TYPE_CHECKING:
    from features.redmine.repository import RedmineAgentDB


logger = logging.getLogger(__name__)

MAX_REFERENCES = 5


class IssueSimilarity:
    def __init__(self, db: RedmineAgentDB):
        self.db = db

    async def find_similar_references(
        self, client: RedmineClient, issue_payload: dict[str, Any], failures: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        terms = self._similar_terms(issue_payload, failures)
        candidates: dict[int, dict[str, Any]] = {}

        for term in terms[:8]:
            for row in self.db.search_similar(term, int(issue_payload['issue_id']), limit=8):
                ref_id = int(row['issue_id'])
                score, reason, details = self._score_reference(issue_payload, failures, row)
                if score <= 0:
                    continue
                current = candidates.get(ref_id)
                if not current or score > current['score']:
                    candidates[ref_id] = {
                        'issue_id': ref_id,
                        'subject': row.get('subject') or '',
                        'score': round(score, 2),
                        'reason': reason,
                        'match_details': details,
                        'source': 'local_db',
                    }

        for term in self._redmine_search_terms(issue_payload, failures):
            try:
                rows = await client.search_issues_by_subject(term, limit=10, status_id='*')
            except Exception as exc:
                logger.warning('[RedmineAgent] Redmine subject search failed for %s: %s', term, exc)
                continue
            for row in rows:
                ref_id = int(row.get('issue_id') or 0)
                if not ref_id or ref_id == int(issue_payload['issue_id']):
                    continue
                search_row = {**row, 'source': 'redmine_subject', 'matched_term': term}
                score, reason, details = self._score_reference(issue_payload, failures, search_row)
                # Subject search only establishes a candidate, not a shared
                # failure identity. Previously every Redmine hit received +25,
                # allowing same-SoC/module but different test failures to be
                # promoted to high similarity without assertion evidence.
                # Award a limited bonus only for concrete test/error overlap.
                bonus = 20 if details.get('same_test_case') else 10 if details.get('keyword_overlap', 0) >= 0.4 else 0
                score += bonus
                details['redmine_direct_match_bonus'] = bonus
                reason = '；'.join(dict.fromkeys([reason, f'Redmine主题搜索命中 {term}']))[:500]
                current = candidates.get(ref_id)
                if not current or score > current['score']:
                    candidates[ref_id] = {
                        'issue_id': ref_id,
                        'subject': row.get('subject') or '',
                        'score': round(score, 2),
                        'reason': reason,
                        'match_details': details,
                        'source': 'redmine_subject',
                        'updated_on': row.get('updated_on') or '',
                    }

        # Ranking is deterministic: order and similarity level come only from
        # the observed test/error overlap, never from a model score.
        for ref in candidates.values():
            ref['similarity_level'] = similarity_level(ref['score'])
        return sorted(
            [ref for ref in candidates.values() if ref['similarity_level'] != 'low'],
            key=lambda item: item['score'],
            reverse=True,
        )[:MAX_REFERENCES]

    def _similar_terms(self, issue_payload: dict[str, Any], failures: list[dict[str, Any]]) -> list[str]:
        terms = [issue_payload.get('subject', '')]
        for failure in failures[:5]:
            for key in ('module', 'name'):
                if failure.get(key):
                    terms.append(str(failure[key]))
            reason = str(failure.get('reason') or '')
            tokens = re.findall(r'[A-Za-z0-9_.#$-]{8,}', reason)
            if tokens:
                terms.append(' '.join(tokens[:5]))
        desc_tokens = re.findall(r'[A-Za-z0-9_.#$-]{8,}', issue_payload.get('description') or '')
        if desc_tokens:
            terms.append(' '.join(desc_tokens[:8]))
        return [term for term in terms if term.strip()]

    def _redmine_search_terms(self, issue_payload: dict[str, Any], failures: list[dict[str, Any]]) -> list[str]:
        terms: list[str] = []
        source_text = ' '.join(
            [
                issue_payload.get('subject') or '',
                issue_payload.get('description') or '',
                ' '.join(
                    str(failure.get(key) or '') for failure in failures[:5] for key in ('module', 'name', 'reason')
                ),
            ]
        )
        patterns = [
            r'\bCts[A-Za-z0-9_]+TestCases\b',
            r'\b[A-Za-z0-9_]*HostTest\b',
            r'\b[A-Za-z0-9_]*Test\b',
            r'\b[A-Za-z0-9_]*ManagedProfile[A-Za-z0-9_]*\b',
            r'\bconfig_[A-Za-z0-9_]+\b',
        ]
        for pattern in patterns:
            for match in re.findall(pattern, source_text):
                if len(match) >= 8:
                    terms.append(match)
        for failure in failures[:5]:
            name = str(failure.get('name') or '')
            if '.' in name:
                parts = [part for part in re.split(r'[.#]', name) if len(part) >= 8]
                terms.extend(parts[-3:])
            module = str(failure.get('module') or '')
            if module:
                terms.append(module)
        deduped = []
        seen = set()
        for term in terms:
            term = term.strip('._- ')
            if not term or term.lower() in seen:
                continue
            if term.islower() and '_' not in term:
                continue
            seen.add(term.lower())
            deduped.append(term)
        return deduped[:10]

    def _score_reference(
        self, issue_payload: dict[str, Any], failures: list[dict[str, Any]], row: dict[str, Any]
    ) -> tuple:
        """Multi-dimension similarity scoring (total 100).

        Returns (score, reason, match_details).
        """
        score = 0.0
        reasons = []
        details: dict[str, Any] = {}
        row_text = ' '.join(str(row.get(key) or '') for key in ('subject', 'description', 'summary', 'doc_content'))

        def _first_match_score(key: str, max_score: float, label: str) -> float:
            """Find first failure field `key` that appears in row_text."""
            for failure in failures[:5]:
                value = failure.get(key) or ''
                if value and value in row_text:
                    reasons.append(f'{label} {value[:60]}')
                    return max_score
            return 0.0

        # Dimension 1: Same test case name (0-30)
        test_case_score = _first_match_score('name', 30, '同失败用例')
        score += test_case_score
        details['same_test_case'] = test_case_score > 0

        # Dimension 2: Same module (0-20)
        module_score = _first_match_score('module', 20, '同模块')
        score += module_score
        details['same_module'] = module_score > 0

        # Dimension 3: Error keyword overlap (0-15)
        keyword_score = 0.0
        matched_keywords = []
        for failure in failures[:5]:
            for token in re.findall(r'[A-Za-z0-9_.#$-]{12,}', failure.get('reason') or '')[:5]:
                if token in row_text:
                    keyword_score += 3
                    matched_keywords.append(token[:40])
        keyword_score = min(keyword_score, 15)
        score += keyword_score
        details['keyword_overlap'] = round(keyword_score / 15, 2) if keyword_score > 0 else 0
        if matched_keywords:
            reasons.append(f'错误关键词 {", ".join(matched_keywords[:3])}')

        # Dimension 4: Title keyword Jaccard similarity (0-15)
        subject_words = set(re.findall(r'[A-Za-z0-9_一-鿿]{2,}', issue_payload.get('subject') or ''))
        ref_words = set(re.findall(r'[A-Za-z0-9_一-鿿]{2,}', row.get('subject') or ''))
        if subject_words and ref_words:
            intersection = subject_words & ref_words
            union = subject_words | ref_words
            jaccard = len(intersection) / len(union) if union else 0
            title_score = round(jaccard * 15, 1)
        else:
            title_score = 0
        score += title_score
        details['title_similarity'] = round(title_score / 15, 2) if title_score > 0 else 0
        if title_score > 0:
            reasons.append('标题关键词相似')

        return score, '；'.join(dict.fromkeys(reasons))[:500], details
