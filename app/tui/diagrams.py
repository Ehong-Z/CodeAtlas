"""Small mermaid-ascii sequence renderer port; see assets/THIRD_PARTY_NOTICES.txt."""
from app.tui.text import cell_width, fit, safe_text, wrap


def node(label, width):
    width = max(1, width)
    if width < 5:
        return wrap(label, width).splitlines()
    lines = wrap(label, width - 4).splitlines() or [""]
    inner = max(map(cell_width, lines)) + 2
    return ["┌" + "─" * inner + "┐", *["│ " + fit(line, inner - 2) + " │" for line in lines], "└" + "─" * inner + "┘"]


def flow_diagram(edges, width):
    groups: dict[str, list[str]] = {}
    for source, target in edges:
        groups.setdefault(source, []).append(target)
    rows = []
    for source, targets in groups.items():
        rows.extend(node(source, width))
        for index, target in enumerate(dict.fromkeys(targets)):
            rows.append(("└" if index == len(set(targets)) - 1 else "├") + "─→")
            rows.extend("   " + line for line in node(target, max(1, width - 3)))
        rows.append("")
    return "\n".join(rows)


def sequence_diagram(messages, width):
    # Port calculateLayout/buildLine/buildLifeline/renderMessage, without a parser.
    participants = list(dict.fromkeys(actor for source, target, _ in messages for actor in (source, target)))
    if not participants:
        return "No recorded calls"
    sizes = [max(3, cell_width(actor) + 2) for actor in participants]
    total = sum(size + 2 for size in sizes) + (len(sizes) - 1) * 3
    if total > width:
        return "\n".join(wrap(f"{index + 1:02} {source} → {target}\n   {label}", width)
                         for index, (source, target, label) in enumerate(messages))
    centers, offset = {}, 0
    panels = []
    for actor, size in zip(participants, sizes):
        centers[actor] = offset + (size + 2) // 2
        panels.append(["┌" + "─" * size + "┐", "│" + fit(actor, size) + "│",
                       "└" + "─" * (size // 2) + "┬" + "─" * (size - size // 2 - 1) + "┘"])
        offset += size + 5
    rows = ["   ".join(panel[line] for panel in panels) for line in range(3)]

    def lifeline():
        line = [" "] * total
        for center in centers.values():
            line[center] = "│"
        return line

    for index, (source, target, label) in enumerate(messages):
        rows.append("".join(lifeline()).rstrip())
        rows.extend(wrap(f"{index + 1:02} {safe_text(label)}", width).splitlines())
        line = lifeline()
        start, end = centers[source], centers[target]
        if start < end:
            line[start] = "├"
            line[start + 1:end] = "─" * (end - start - 1)
            line[end - 1] = "►"
        else:
            line[start] = "┤"
            line[end + 1:start] = "─" * (start - end - 1)
            line[end + 1] = "◄"
        rows.append("".join(line).rstrip())
    rows.append("".join(lifeline()).rstrip())
    return "\n".join(rows)
