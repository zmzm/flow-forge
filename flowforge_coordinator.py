"""Read-only FP-09 preview. Pool readiness never grants dispatch permission."""

from __future__ import annotations

from flowforge_pool import PoolResult, PoolTask


def recommend(pool: PoolResult, projects: tuple[str, ...]) -> tuple[PoolTask | None, str]:
    """Suggest at most one candidate inside the explicit, ordered preview scope."""
    if not projects or len(set(projects)) != len(projects) or not all(projects):
        raise ValueError("Provide unique project names in preview order")
    ranks = {project: order for order, project in enumerate(projects)}
    if any(error.project in ranks for error in pool.project_errors):
        return None, "scope_incomplete"
    visible = [row for row in pool.tasks if row.project in ranks]
    if any(row.state == "running" for row in visible):
        return None, "running_in_scope"
    unique = {row.task for row in visible}
    if len(unique) != len(visible):
        return None, "ambiguous_task_identity"
    eligible = [row for row in visible if row.state == "ready" and not row.reasons]
    if not eligible:
        return None, "no_ready_task"

    def order(row: PoolTask) -> tuple[int, str, str, str, str]:
        ref = row.task
        return (
            ranks[row.project],
            str(ref.project_id),
            str(ref.workspace_id),
            str(ref.queue_id),
            ref.local_id,
        )

    return min(eligible, key=order), "candidate_only"
