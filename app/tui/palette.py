"""Pi fuzzy.ts adapted to CodeAtlas command pairs; see assets/THIRD_PARTY_NOTICES.txt."""
import re


def filter_skills(entries, query):
    query = query.casefold()
    matches = []
    for entry in sorted(entries, key=lambda entry: (entry["name"].split(":", 1)[1], not entry["name"].startswith("project:"))):
        key = entry["name"]
        scope, name = key.split(":", 1)
        if not (key if ":" in query else name).casefold().startswith(query):
            continue
        description = " ".join(entry["description"].split())
        flags = "[Project]" if scope == "project" else "[Global]"
        if entry["manual_only"]:
            flags += " [Manual only]"
        matches.append((f"/skill {key}", f"{flags} {description}"))
    return matches


def _score_positions(text, positions):
    score, previous, consecutive = 0.0, -1, 0
    for index in positions:
        if previous == index - 1:
            consecutive += 1
            score -= consecutive * 5
        else:
            consecutive = 0
            if previous >= 0:
                score += (index - previous - 1) * 2
        if index == 0 or text[index - 1].isspace() or text[index - 1] in "-_./:":
            score -= 10
        score += index * .1
        previous = index
    return score


def _match_score(query, text):
    if not query:
        return 0.0
    text = text.lower()
    positions, previous = [], -1
    for char in query:
        index = text.find(char, previous + 1)
        if index < 0:
            return None
        positions.append(index)
        previous = index
    score = _score_positions(text, positions)
    start = text.find(query)
    while start >= 0:
        score = min(score, _score_positions(text, range(start, start + len(query))))
        start = text.find(query, start + 1)
    return score - 100 if query == text else score


def filter_commands(items, query):
    """Rank command names first, with descriptions as a Chinese search fallback."""
    tokens = re.findall(r"[^\s/]+", query.lower())
    if not tokens:
        return list(items)
    ranked = []
    for item in items:
        for priority, text in enumerate((item[0].lstrip("/"), " ".join(item))):
            scores = [_match_score(token, text) for token in tokens]
            if all(score is not None for score in scores):
                ranked.append((priority, sum(score for score in scores if score is not None), item))
                break
    ranked.sort(key=lambda result: result[:2])
    return [item for _, _, item in ranked]
