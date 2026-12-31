"""Bounded navigation over the existing Python static-import snapshot."""
from collections import defaultdict
from pathlib import PurePosixPath

from app.tui.panels import timestamp
from app.tui.text import cell_width, fit, safe_text, wrap


class ArchitectureBrowser:
    def __init__(self):
        self.data = None
        self.nodes: dict[str, dict] = {}
        self.groups: dict[str, list[str]] = {}
        self.group_for: dict[str, str] = {}
        self.outgoing: dict[str, list[dict]] = {}
        self.incoming: dict[str, list[dict]] = {}
        self.external: list[dict] = []
        self.path: tuple[tuple[str, str], ...] = ()
        self.selected = 0
        self.history: list[tuple] = []

    def reset(self):
        self.path = ()
        self.selected = 0
        self.history.clear()

    def _external(self, identifier=""):
        return [edge for edge in self.external if not identifier or edge["source"] == identifier]

    def items(self):
        kind, identifier = self.path[-1] if self.path else ("overview", "")
        if kind == "overview":
            items = []
            for group, files in sorted(self.groups.items()):
                dependencies = {self.group_for[edge["target"]] for path in files for edge in self.outgoing.get(path, [])
                    if edge["target"] in self.group_for and self.group_for[edge["target"]] != group}
                items.append(("module", group, group, f"{len(files)} files · {len(dependencies)} dependencies"))
            if self.external:
                items.append(("external", "", "External / unresolved", f"{len({edge['target'] for edge in self.external})} items"))
            for section, label in (("cycles", "File cycles"), ("errors", "Parse limitations")):
                if (self.data or {}).get(section):
                    items.append((section, "", label, f"{len((self.data or {})[section])} groups"))
            return items
        if kind == "module":
            return [("file", path, PurePosixPath(path).name,
                f"{len({edge['target'] for edge in self.outgoing.get(path, []) if edge['target'] in self.nodes})} Internal dependencies")
                for path in self.groups.get(identifier, [])]
        if kind == "file" and self._external(identifier):
            return [("external", identifier, "External / unresolved", f"{len({edge['target'] for edge in self._external(identifier)})} items")]
        return []

    def _select(self, key, fallback=0):
        items = self.items()
        self.selected = next((index for index, item in enumerate(items) if item[:2] == key),
            min(fallback, max(0, len(items) - 1)))

    def update(self, data):
        if data is self.data:
            return None
        items = self.items()
        selected = items[self.selected][:2] if 0 <= self.selected < len(items) else None
        self.data = data
        self.nodes = {node["id"]: node for node in (data or {}).get("nodes", [])} if (data or {}).get("status") == "ok" else {}
        groups = defaultdict(list)
        self.group_for = {}
        for identifier, node in sorted(self.nodes.items()):
            parent = PurePosixPath(node.get("path", identifier)).parts[:-1]
            depth = 3 if node.get("source_root") == "src" else 2
            group = "/".join(parent[:depth]) or "."
            groups[group].append(identifier)
            self.group_for[identifier] = group
        self.groups = dict(groups)
        outgoing, incoming = defaultdict(list), defaultdict(list)
        self.external = []
        for edge in (data or {}).get("edges", []):
            if edge["source"] not in self.nodes:
                continue
            outgoing[edge["source"]].append(edge)
            if edge["target"] in self.nodes:
                incoming[edge["target"]].append(edge)
            elif edge.get("module") != "__future__":
                self.external.append(edge)
        self.outgoing, self.incoming = dict(outgoing), dict(incoming)
        def available(key):
            kind, identifier = key
            return (kind == "module" and identifier in self.groups or kind == "file" and identifier in self.nodes or
                kind == "external" and (not identifier or identifier in self.nodes) and bool(self._external(identifier)) or
                kind in {"cycles", "errors"} and bool((data or {}).get(kind)))
        restored = None
        while self.path and not all(available(key) for key in self.path):
            restored = self.back()
        if restored is None:
            self._select(selected, self.selected)
        return restored

    def move(self, delta):
        self.selected = max(0, min(self.selected + delta, len(self.items()) - 1))

    def enter(self, cursor, scroll):
        items = self.items()
        if not items:
            return False
        key = items[self.selected][:2]
        self.history.append((self.path, key, self.selected, cursor, scroll))
        self.path += (key,)
        self.selected = 0
        return True

    def back(self):
        if not self.history:
            return None
        self.path, key, selected, cursor, scroll = self.history.pop()
        self._select(key, selected)
        return cursor, scroll

    @staticmethod
    def _relations(edges, field):
        relations = defaultdict(set)
        for edge in edges:
            relations[edge[field]].add(edge.get("line", 0))
        return [f"  {safe_text(target)} · Line {', '.join(str(line) for line in sorted(lines))}"
            for target, lines in sorted(relations.items())]

    def render(self, data, width, height):
        self.update(data)
        width = max(1, width)
        rows = ["Architecture · Python static imports"]
        if data is None:
            return "\n".join([*rows, "Scanning; Ctrl+R to retry later while running."])
        rows.append(f"{safe_text(data.get('source', 'Recorded'))} · {timestamp(data.get('observed_at'))}")
        if data.get("status") != "ok":
            error = data.get("error", {})
            return "\n".join([*rows, f"Scan unavailable [{safe_text(error.get('code', data.get('status', 'unknown')))}]",
                safe_text(error.get("message", data.get("reason", "Ctrl+R retry")))])
        kind, identifier = self.path[-1] if self.path else ("overview", "")
        title = {"overview": "Module overview", "module": "Modules", "file": "File dependencies", "external": "External / unresolved",
            "cycles": "Static file cycles", "errors": "Parse limitations"}[kind]
        rows.append(title + (" · " + safe_text(identifier) if identifier else ""))
        if data.get("truncated"):
            rows.append("Truncated · Scanned portion only")
        if data.get("errors"):
            rows.append(f"Found {len(data['errors'])} Parse limitations; unparsed content has no inferred dependencies")
        rows.append("")
        items = self.items()
        if items:
            budget = min(12, max(1, height - 10))
            start = max(0, min(self.selected - budget // 2, len(items) - budget))
            for index in range(start, min(start + budget, len(items))):
                _, _, label, summary = items[index]
                label_width = max(12, width - cell_width(summary) - 4)
                if width < 60:
                    summary = summary.replace(" files", "f").replace(" dependencies", " deps").replace(" modules", "m")
                    label_width = max(1, width - cell_width(summary) - 4)
                rows.append(fit(("› " if index == self.selected else "  ") + fit(label, label_width) + "  " + summary, width, pad=False))
            rows.extend(["", f"{self.selected + 1}/{len(items)} items · ↑↓ select · Enter open"])
        if kind == "overview":
            rows.append(f"Scanned {len(self.nodes)} files · {len(self.groups)} modules")
            if not self.nodes:
                rows.append("No Python files to display")
        elif kind == "module":
            targets = sorted({self.group_for[edge["target"]] for path in self.groups[identifier]
                for edge in self.outgoing.get(path, []) if edge["target"] in self.group_for and self.group_for[edge["target"]] != identifier})
            rows.append("Module dependencies: " + ("、".join(targets) or "No recorded cross-module dependencies"))
        elif kind == "file":
            outgoing = self.outgoing.get(identifier, [])
            local = [edge for edge in outgoing if edge["target"] in self.nodes]
            incoming = self.incoming.get(identifier, [])
            rows.extend(["", "Imports · Source line in current file", *self._relations(local, "target")])
            if not local:
                rows.append("  No recorded internal imports")
            rows.extend(["", "Imported by · Source line in importing file", *self._relations(incoming, "source")])
            if not incoming:
                rows.append("  No recorded importers")
            futures = [edge for edge in outgoing if edge.get("module") == "__future__"]
            if futures:
                rows.extend(["", "Compiler directives", *self._relations(futures, "module")])
        elif kind == "external":
            dependencies = defaultdict(list)
            for edge in self._external(identifier):
                dependencies[edge["target"]].append(edge)
            labels = {"partial": "Partially parsed", "ambiguous": "Ambiguous", "unresolved": "Unresolved"}
            for target, edges in sorted(dependencies.items()):
                name = edges[0].get("module", target)
                resolutions = sorted({labels.get(edge.get("resolution"), "External / unresolved") for edge in edges})
                rows.extend([safe_text(name) + " · " + "、".join(resolutions), *self._relations(edges, "source"), ""])
        elif kind == "cycles":
            for index, component in enumerate(data.get("cycles", []), 1):
                rows.extend([f"Cycle group {index}", *["  " + safe_text(path) for path in component], ""])
        elif kind == "errors":
            rows.extend(f"{safe_text(error.get('path', '.'))} · {safe_text(error.get('code', 'unknown'))}"
                for error in data.get("errors", []))
        rows.extend(["", "Esc parent" if self.path else "Esc back to chat", "Ctrl+R refresh · PgUp/PgDn scroll"])
        return wrap("\n".join(rows), width)
