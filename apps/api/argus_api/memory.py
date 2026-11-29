"""Deterministic lexical retrieval over reviewed failure memories.

Retrieved lessons are guidance for an agent prompt, never executable policy.
"""

import re

from argus_api.models import FailureMemory

STOPWORDS = frozenset(
    [
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "have",
        "has",
        "had",
        "was",
        "were",
        "are",
        "you",
        "your",
        "our",
        "their",
        "them",
        "they",
        "but",
        "not",
        "can",
        "could",
        "would",
        "should",
        "will",
        "just",
        "after",
        "before",
        "then",
        "than",
        "when",
        "what",
        "which",
        "who",
        "please",
        "about",
        "into",
        "onto",
        "over",
        "under",
        "order",
        "customer",
    ]
)
_WORD = re.compile(r"[a-z0-9]+")


def terms(text: str) -> set[str]:
    return {word for word in _WORD.findall(text.lower()) if len(word) >= 3} - STOPWORDS


def _matches(query_term: str, document_terms: set[str]) -> bool:
    # A shared stem of at least five characters ("cancel" / "cancellation") counts.
    return query_term in document_terms or any(
        len(prefix := min(query_term, word, key=len)) >= 5
        and query_term.startswith(prefix)
        and word.startswith(prefix)
        for word in document_terms
    )


def rank_applicable(
    situation: str, memories: list[FailureMemory], limit: int
) -> list[FailureMemory]:
    query = terms(situation)
    scored = []
    for memory in memories:
        document = terms(
            f"{memory.failure_category.replace('_', ' ')} {memory.relevant_situation} "
            f"{memory.root_cause}"
        )
        score = sum(_matches(term, document) for term in query)
        if score:
            scored.append((score, memory.updated_at, memory.id, memory))
    scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return [item[3] for item in scored[:limit]]
