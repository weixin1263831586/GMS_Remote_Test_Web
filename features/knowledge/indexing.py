"""Schedule existing owner documents through the personal retrieval adapter."""

from functools import partial

from foundation.retrieval import embedding_configuration_issue, owner_index_job

from .personal_semantic import PersonalSemantic
from .storage import DB_PATH, PUBLIC_KNOWLEDGE_OWNER, KnowledgeStore


def sync_approved_wiki(config):
    if config.get("auto_index_approved_wiki") is not True:
        return []
    from .external.federation import federated_service

    wiki = federated_service().provider("android_internals")
    if wiki is None:
        return []
    state = wiki.status()
    if (not state.approved_revision or state.approved_revision != state.available_revision
            or state.approved_revision == state.source_revision):
        return []
    return [{"source_id": "android_internals", "operation": "lexical_index",
             **wiki.reindex(approved_only=True)}]


class PersonalUnderstandingJob:
    """Reuse the authorized document understanding service in the shared scheduler."""

    def __init__(self, store, owner):
        from .service import KnowledgeService

        self.service = KnowledgeService(store)
        self.owner = owner

    def status(self):
        return self.service.document_understanding(self.owner)

    def sync(self, *, batch_size):
        return self.service.document_understanding(
            self.owner, sync=True, batch_size=min(4, batch_size),
        )


def personal_index_jobs(owners, config):
    scope = "personal_knowledge"
    if (not owners or config.get("auto_index_owner_knowledge", True) is not True
            or not DB_PATH.is_file()):
        return {}
    embedding = embedding_configuration_issue(scope) is None
    understanding = config.get("allow_local_personal_llm_understanding") is True
    if not embedding and not understanding:
        return {}
    store = KnowledgeStore()
    jobs = {}
    for owner in (set(owners) | {PUBLIC_KNOWLEDGE_OWNER}).intersection(store.document_owners()):
        if embedding:
            key, job = owner_index_job(scope, owner, partial(PersonalSemantic, store, owner))
            jobs[key] = job
        if understanding:
            key, job = owner_index_job(
                "personal_understanding", owner, partial(PersonalUnderstandingJob, store, owner),
            )
            jobs[key] = job
    return jobs
