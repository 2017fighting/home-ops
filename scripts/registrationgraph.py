"""The Registration Graph: a deps graph that must be a DAG, and findings that name the loop.

PURE INPUTS IN, DIAGNOSTICS OUT — `diagnose(edges)` takes the graph as data (each row name
mapped to the dep names it declares) and returns one formatted sentence per cyclic strongly
connected component. It opens no files, holds no `Snapshot` or `Finding`, and imports nothing
beyond the standard library.

WHY THE GRAPH IS CHECKED AT ALL (#332). A row's `deps` is the ONLY thing that orders a deploy:
the App Registry's `app` step and the infra pivot's `resources` both render it into the
Kustomization's `spec.dependsOn`, so Flux applies the graph in that order and health-checks
between steps. Every edge can RESOLVE — which is all the registration check asserts — and a
cycle still resolves perfectly: probed on this tree, `moviepilot` added to `jellyfin`'s deps
left the gate green, and in-cluster two Kustomizations waited for each other to become Ready,
forever, while `flux get kustomizations` showed two rows that looked merely slow.

THE GRAPH IS THE MERGE, and the caller decides that: an infra-pivot row may depend on another
infra row and a registry row on either, so a loop can run app → infra → app while neither
ResourceSet is cyclic on its own — the shape hardest to see by reading either file. Walking
each list separately would report nothing on exactly the case this exists for, so the merge is
the caller's `edges` and this module never learns which file a row came from.

WHY THE PATH. "Cycle in the registration graph" over 53 rows sends a reader hunting through
both files; the finding names the loop instead (`a → b → a`), and the message leads with it so
a failing report is scannable. ONE finding per strongly connected component rather than per
simple cycle: a component can hold a combinatorial number of the latter and every one of them
is the same repair. The component's alphabetically first row starts the path, so the same loop
prints the same line no matter which row the depth-first walk happened to reach first.
"""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping


def diagnose(edges: Mapping[str, Iterable[str]]) -> tuple[str, ...]:
    """One finding per cyclic component, naming the shortest loop through its first row."""
    out: list[str] = []
    for component in strongly_connected(edges):
        start = min(component)
        # A one-row component is a loop only when it depends on itself.
        if len(component) == 1 and start not in edges.get(start, ()):
            continue
        out.append(
            f"cycle: {' → '.join(shortest_loop(edges, component, start))} — each row on "
            f"the path renders its deps into spec.dependsOn, so every Kustomization on "
            f"it waits for the next to become Ready and none of them ever applies (#332)"
        )
    return tuple(out)


def strongly_connected(edges: Mapping[str, Iterable[str]]) -> list[list[str]]:
    """Tarjan's components, each a sorted list, components in a stable order.

    Components are the unit the finding reports: every row in one is on a loop with every
    other, so it is one repair, and the alternative (enumerate the simple cycles) grows
    combinatorially with the size of the component.
    """
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    found: list[list[str]] = []
    counter = 0

    def visit(node: str) -> None:
        nonlocal counter
        index[node] = low[node] = counter
        counter += 1
        stack.append(node)
        on_stack.add(node)
        for nxt in sorted(edges.get(node, ())):
            if nxt not in index:
                visit(nxt)
                low[node] = min(low[node], low[nxt])
            elif nxt in on_stack:
                low[node] = min(low[node], index[nxt])
        if low[node] == index[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == node:
                    break
            found.append(sorted(component))

    for node in sorted(edges):
        if node not in index:
            visit(node)
    return sorted(found)


def shortest_loop(
    edges: Mapping[str, Iterable[str]],
    component: list[str],
    start: str,
) -> list[str]:
    """The shortest `start → … → start` path staying inside one component.

    Breadth-first, so the path a reader is shown is the shortest statement of the loop rather
    than a detour the depth-first walk happened to take.
    """
    members = set(component)
    queue: list[list[str]] = [[start]]
    seen = {start}
    while queue:
        path = queue.pop(0)
        for nxt in sorted(edges.get(path[-1], ())):
            if nxt == start:
                return path + [start]
            if nxt in members and nxt not in seen:
                seen.add(nxt)
                queue.append(path + [nxt])
    return [start, start]
