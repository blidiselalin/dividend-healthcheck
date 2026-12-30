"""
Background job progress for portfolio sidebar tasks.

Progress bars render inside the **Background tasks** expander
(``ui/background_tasks_panel``), not at the top of the sidebar.
"""

from __future__ import annotations

from datetime import timedelta

import streamlit as st

from auth.user_context import is_app_admin
from services.background_jobs import has_active_jobs
from services.deferred_startup import (
    JOB_ENSURE_SP500,
    JOB_FX_HISTORY,
    JOB_IBKR_IMPORT,
    JOB_LIVE_RELOAD,
    JOB_PORTFOLIO_DB_REFRESH,
    JOB_PORTFOLIO_NEWS_ALERTS,
    JOB_RESEARCH_SCREEN,
    JOB_WARM_PORTFOLIO,
    JOB_YIELD_PRELOAD,
    apply_background_results,
    schedule_scheduled_price_ui_sync_if_needed,
    visible_jobs,
)

_RERUN_KINDS = {
    JOB_ENSURE_SP500,
    JOB_FX_HISTORY,
    JOB_RESEARCH_SCREEN,
    JOB_IBKR_IMPORT,
    JOB_YIELD_PRELOAD,
    JOB_WARM_PORTFOLIO,
    JOB_LIVE_RELOAD,
    JOB_PORTFOLIO_DB_REFRESH,
    JOB_PORTFOLIO_NEWS_ALERTS,
}


def _render_job_rows(jobs: list) -> None:
    for job in jobs:
        label = job.label
        if job.message:
            label = f"{job.label} — {job.message}"
        import_failed = False
        if job.kind == JOB_IBKR_IMPORT and job.status == "done" and isinstance(job.result, dict):
            result = job.result.get("result")
            import_failed = bool(job.result.get("error") or result is None or not result.accepted)
        if job.status == "error" or import_failed:
            error = job.error or (job.result.get("error") if import_failed else None) or "failed"
            st.error(f"{job.label}: {error}")
        elif job.status in ("queued", "running"):
            st.progress(job.progress, text=label)
        elif job.status == "done":
            st.success(f"{label} ✓")
        if job.recent_activity:
            st.caption("Recent activity")
            st.text("\n".join(job.recent_activity))


def render_inline_background_progress(*, poll: bool = False) -> bool:
    """
    Render active background jobs in the current container.

    Returns True when any job row was shown.
    """
    applied_kinds = apply_background_results()
    jobs = visible_jobs(admin=is_app_admin())
    if not jobs and not applied_kinds:
        return False

    st.markdown("**Progress**")
    _render_job_rows(jobs)

    if poll and applied_kinds and any(kind in _RERUN_KINDS for kind in applied_kinds):
        st.rerun()

    return True


@st.fragment(run_every=timedelta(seconds=2))
def _background_progress_poll_fragment() -> None:
    applied_kinds = apply_background_results()
    jobs = visible_jobs(admin=is_app_admin())
    if jobs:
        st.markdown("**Progress**")
        _render_job_rows(jobs)

    if (applied_kinds and any(kind in _RERUN_KINDS for kind in applied_kinds)) or (
        not jobs and not has_active_jobs()
    ):
        st.rerun()


@st.fragment(run_every=timedelta(seconds=30))
def _scheduled_price_ui_sync_fragment() -> None:
    """Keep portfolio session in sync with the backend price-refresh schedule."""
    from services.deferred_startup import _job_running

    if not _job_running(JOB_IBKR_IMPORT):
        schedule_scheduled_price_ui_sync_if_needed()
    applied_kinds = apply_background_results()
    if applied_kinds and any(kind in _RERUN_KINDS for kind in applied_kinds):
        st.rerun()


def render_background_tasks_progress() -> None:
    """Poll and show job progress inside the Background tasks expander."""
    jobs = visible_jobs(admin=is_app_admin())
    if jobs or has_active_jobs():
        _background_progress_poll_fragment()
        return

    render_inline_background_progress(poll=False)


def render_sidebar_progress() -> None:
    """Apply completed background jobs on each rerun (no top-of-sidebar UI)."""
    apply_background_results()
    _scheduled_price_ui_sync_fragment()
