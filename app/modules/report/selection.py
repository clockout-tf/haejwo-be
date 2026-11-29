"""Conservative BM25 baseline. Never trade a unique source fact for brevity."""

import re
from collections import Counter
from math import log


def terms(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


def select_sources(
    sources: list[dict], query: str, *, max_blocks: int = 40
) -> list[dict]:
    if len(sources) <= max_blocks:
        return sources
    tokens = [Counter(terms(row["text"])) for row in sources]
    words = set(terms(query))
    df = Counter(word for doc in tokens for word in words if word in doc)
    avg = max(1, sum(sum(doc.values()) for doc in tokens) / len(tokens))

    def score(doc):
        length = sum(doc.values())
        return sum(
            log(1 + (len(tokens) - df[word] + 0.5) / (df[word] + 0.5))
            * doc[word]
            * 2.2
            / (doc[word] + 1.2 * (0.25 + 0.75 * length / avg))
            for word in words
            if doc[word]
        )

    ranked = sorted(range(len(sources)), key=lambda i: (-score(tokens[i]), i))

    # Only exact repeats within the same source version are interchangeable.
    # If the cap would omit any distinct fact/source, use the complete input;
    # the normal context/cost gate will reject an over-limit full input.
    def key(row):
        return (row["kind"], row["version_id"], row["text"])

    unique = {}
    for index in ranked:
        row = sources[index]
        unique.setdefault(key(row), row)
    if len(unique) > max_blocks:
        return sources
    return list(unique.values())
