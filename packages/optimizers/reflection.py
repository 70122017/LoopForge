"""Match within one scored parent batch, without fetching or re-answering examples."""

import json
import re
import unicodedata

PAIRING_PROTOCOL = "same_batch_jaccard_v1"


def _features(question: str) -> set[str]:
    """Compare the question, never matching on answers or shared report boilerplate."""
    if question.lstrip().startswith("{"):
        try:
            obj = json.loads(question)
            if isinstance(obj, dict) and isinstance(obj.get("question"), str):
                question = obj["question"]
        except (ValueError, RecursionError):
            pass
    text = unicodedata.normalize("NFKC", question).casefold()
    # Ignore numeric values. Use overlapping bigrams for unsegmented Chinese.
    features = set()
    for token in re.findall(r"[a-z]+|[\u3400-\u9fff]+", text):
        if token.isascii():
            if len(token) > 1 and token not in {"a", "and", "is", "in", "of", "the", "to", "what"}:
                features.add(token)
        else:
            features.update(token[i : i + 2] for i in range(len(token) - 1))
    return features


def _similarity(left: set[str], right: set[str]) -> float:
    common = len(left & right)
    if common < 2:
        return 0.0
    score = common / len(left | right)
    return score if score >= 1 / 3 else 0.0


def potential_matches(questions: dict[int, str]) -> set[int]:
    """Upper bound on matchable cases, ignoring scores and batch membership."""
    features = {i: _features(text) for i, text in questions.items()}
    return {
        i
        for i, left in features.items()
        if any(i != j and _similarity(left, right) for j, right in features.items())
    }


def add_contrasts(rows: list[dict], ids: list[int]) -> list[dict]:
    """Annotate only matched misses. GEPA renders the unchanged rows as Example 1, 2, …"""
    features = [_features(row["Inputs"]) for row in rows]
    matches = []
    for i, row in enumerate(rows):
        if row["Feedback"]["score"] != 0:
            continue
        best, best_score = None, 0.0
        for j, other in enumerate(rows):
            if ids[i] == ids[j] or other["Feedback"]["score"] != 1:
                continue
            score = _similarity(features[i], features[j])
            if score > best_score:
                best, best_score = j, score  # stable tie break by original batch order
        if best is not None:
            row["Feedback"]["Contrast"] = (
                f"Compare with correct Example {best + 1}. Identify the behavior to preserve, "
                "then make the smallest general fix that preserves it."
            )
        matches.append(
            {
                "failure_id": ids[i],
                "success_id": ids[best] if best is not None else None,
                "similarity": round(best_score, 4) if best is not None else None,
            }
        )
    return matches
