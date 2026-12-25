"""Task DAG utilities: cycle detection, topological batch creation, readiness, and summary."""

from __future__ import annotations

from collections import deque
from typing import Any

from fom import state
from fom.runtime import db

_KNOWN_STATUSES = (
    "pending",
    "claimed",
    "submitted",
    "verified",
    "needs_revision",
    "paused",
    "cancelled",
)


def detect_cycle(edges: dict[str, list[str]]) -> list[str] | None:
    """Detect a directed cycle using three-color DFS.

    Returns the cycle path ``[start, ..., start]`` if a cycle exists, else ``None``.
    """
    # Collect all nodes in deterministic insertion order.
    nodes: list[str] = []
    seen_nodes: set[str] = set()
    for src, dsts in edges.items():
        if src not in seen_nodes:
            seen_nodes.add(src)
            nodes.append(src)
        for dst in dsts:
            if dst not in seen_nodes:
                seen_nodes.add(dst)
                nodes.append(dst)

    # 0 = unvisited (white), 1 = visiting (gray), 2 = done (black)
    color: dict[str, int] = {n: 0 for n in nodes}
    stack: list[str] = []
    stack_pos: dict[str, int] = {}

    def dfs(u: str) -> list[str] | None:
        color[u] = 1
        stack_pos[u] = len(stack)
        stack.append(u)
        for v in edges.get(u, ()):
            st = color.get(v, 0)
            if st == 1:
                idx = stack_pos[v]
                return stack[idx:] + [v]
            if st == 0:
                found = dfs(v)
                if found is not None:
                    return found
        stack.pop()
        del stack_pos[u]
        color[u] = 2
        return None

    for node in nodes:
        if color[node] == 0:
            cycle = dfs(node)
            if cycle is not None:
                return cycle
    return None


def create_task_graph(root: Any, nodes: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate dependencies/acyclicity and create tasks in topological order.

    Each node dict supports:
      - ``key`` (optional temporary key; defaults to ``__node_<i>``)
      - ``title`` (required)
      - ``description``, ``source_refs``, ``input_version``
      - ``parent_id`` (optional temp key or existing task id)
      - ``depends_on`` (list of temp keys or existing task ids)
      - ``verifier_spec``, ``budget_usd``

    Returns ``{"created": {key: task_dict, ...}, "order": [task_id, ...], "id_map": {key: task_id}}``.
    """
    if not isinstance(nodes, list):
        raise ValueError("nodes must be a list of dicts")
    if not nodes:
        return {"created": {}, "order": [], "id_map": {}}

    with db.pooled(state._control_path(root)), state._control_tx(root) as conn:
        existing_ids = {r[0] for r in conn.execute("SELECT id FROM tasks").fetchall()}
        by_key: dict[str, dict[str, Any]] = {}
        key_list: list[str] = []

        for idx, node in enumerate(nodes):
            if not isinstance(node, dict):
                raise ValueError(f"node at index {idx} must be a dict")
            raw_key = node.get("key")
            if raw_key is None or str(raw_key).strip() == "":
                key = f"__node_{idx}"
            else:
                key = str(raw_key).strip()
            if key in by_key:
                raise ValueError(f"duplicate node key: {key!r}")
            by_key[key] = node
            key_list.append(key)

        # Validate internal and external references and build internal dependency edges.
        dep_edges: dict[str, list[str]] = {k: [] for k in key_list}
        for key in key_list:
            node = by_key[key]
            raw_deps = node.get("depends_on") or []
            if not isinstance(raw_deps, list):
                raise ValueError(f"node {key!r}: depends_on must be a list")
            for dep in raw_deps:
                dep_str = str(dep).strip()
                if not dep_str:
                    raise ValueError(f"node {key!r}: empty dependency reference")
                if dep_str in by_key:
                    if dep_str not in dep_edges[key]:
                        dep_edges[key].append(dep_str)
                elif dep_str in existing_ids:
                    continue
                else:
                    raise ValueError(f"node {key!r}: unknown dependency {dep_str!r}")

            raw_parent = node.get("parent_id")
            if raw_parent is not None and str(raw_parent).strip():
                parent_str = str(raw_parent).strip()
                if parent_str == key:
                    raise ValueError(f"node {key!r}: cannot be its own parent")

        cycle = detect_cycle(dep_edges)
        if cycle is not None:
            raise ValueError(f"dependency cycle detected: {' -> '.join(cycle)}")

        # Topological sort using Kahn's algorithm (dependencies first).
        # For parent_id references to other nodes in the same batch, ensure parent precedes child.
        dependents: dict[str, list[str]] = {k: [] for k in key_list}
        in_degree: dict[str, int] = {k: 0 for k in key_list}
        added_edges: set[tuple[str, str]] = set()

        def add_precedence(before: str, after: str) -> None:
            if (before, after) not in added_edges:
                added_edges.add((before, after))
                dependents[before].append(after)
                in_degree[after] += 1

        for key in key_list:
            for dep in dep_edges[key]:
                add_precedence(dep, key)
            raw_parent = by_key[key].get("parent_id")
            if raw_parent is not None:
                p_str = str(raw_parent).strip()
                if p_str in by_key:
                    add_precedence(p_str, key)

        queue: deque[str] = deque(k for k in key_list if in_degree[k] == 0)
        topo_keys: list[str] = []
        while queue:
            cur = queue.popleft()
            topo_keys.append(cur)
            for nxt in dependents[cur]:
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    queue.append(nxt)

        if len(topo_keys) != len(key_list):
            # Fallback guard if parent_id introduced a cycle with depends_on.
            raise ValueError("dependency/parent cycle detected in task graph")

        created: dict[str, dict[str, Any]] = {}
        id_map: dict[str, str] = {}
        order: list[str] = []

        actor = state._default_actor()
        for key in topo_keys:
            node = by_key[key]
            resolved_deps: list[str] = []
            for dep in node.get("depends_on") or []:
                dep_str = str(dep).strip()
                target_id = id_map.get(dep_str, dep_str)
                if target_id not in resolved_deps:
                    resolved_deps.append(target_id)
            raw_parent = node.get("parent_id")
            resolved_parent: str | None = None
            if raw_parent is not None and str(raw_parent).strip():
                p_str = str(raw_parent).strip()
                resolved_parent = id_map.get(p_str, p_str)

            task = state._insert_task(
                conn,
                title=node["title"],
                description=node.get("description", ""),
                source_refs=node.get("source_refs"),
                input_version=node.get("input_version", "1"),
                parent_id=resolved_parent,
                depends_on=resolved_deps,
                verifier_spec=node.get("verifier_spec"),
                budget_usd=node.get("budget_usd"),
                validate_deps=False,
                actor=actor,
            )
            created[key] = task
            id_map[key] = task["id"]
            order.append(task["id"])

    return {"created": created, "order": order, "id_map": id_map}


def ready_tasks(root: Any) -> list[dict[str, Any]]:
    """Return tasks in ``pending``/``needs_revision`` whose dependencies are all ``verified``."""
    tasks = state.task_list(root)
    status_by_id = {t["id"]: t["status"] for t in tasks}
    ready: list[dict[str, Any]] = []
    for task in tasks:
        if task["status"] not in ("pending", "needs_revision"):
            continue
        deps = task.get("depends_on") or []
        if all(status_by_id.get(dep) == "verified" for dep in deps):
            ready.append(task)
    return ready


def graph_summary(root: Any, parent_id: str | None = None) -> dict[str, Any]:
    """Summarize task counts by status, blocked dependency edges, and total budget."""
    all_tasks = state.task_list(root)
    status_by_id = {t["id"]: t["status"] for t in all_tasks}
    if parent_id is not None:
        selected = [t for t in all_tasks if t.get("parent_id") == parent_id]
    else:
        selected = all_tasks

    counts: dict[str, int] = {s: 0 for s in _KNOWN_STATUSES}
    blocked_edges: list[dict[str, Any]] = []
    total_budget = 0.0
    ready_count = 0

    for task in selected:
        st = task["status"]
        counts[st] = counts.get(st, 0) + 1
        budget = task.get("budget_usd")
        if budget is not None:
            total_budget += float(budget)
        deps = task.get("depends_on") or []
        if st in ("pending", "needs_revision"):
            unmet = [d for d in deps if status_by_id.get(d) != "verified"]
            if unmet:
                for dep in unmet:
                    blocked_edges.append(
                        {
                            "task_id": task["id"],
                            "depends_on": dep,
                            "dep_status": status_by_id.get(dep, "missing"),
                        }
                    )
            else:
                ready_count += 1

    return {
        "parent_id": parent_id,
        "total": len(selected),
        "ready_count": ready_count,
        "counts": counts,
        "blocked_edges": blocked_edges,
        "total_budget_usd": round(total_budget, 6),
    }
