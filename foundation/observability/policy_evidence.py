"""Common provenance contract for retained policy evidence, independent of access."""
from dataclasses import dataclass


@dataclass(frozen=True)
class PolicyEvidence:
    source: str
    reference: str
    revision: str
    section: str
    requirement_id: str
    url: str
    access: str

    def __post_init__(self):
        if not self.source or not self.reference or not self.revision:
            raise ValueError("Policy evidence requires source, reference and revision")
        if self.access not in {"public", "approved_document", "human_only"}:
            raise ValueError("Unknown policy access boundary")

    def coordinates(self, start, end, original):
        if not 0 <= start < end <= len(original):
            raise ValueError("Invalid retained policy coordinates")
        return {"policy_source": self.source, "reference": self.reference,
                "source_revision": self.revision, "section_path": self.section,
                "requirement_id": self.requirement_id, "source_url": self.url,
                "access_scope": self.access, "start_char": start, "end_char": end,
                "offset_basis": "retained_clause"}
