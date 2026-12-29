"""Research shortlist based on the S&P 500 and the shared market library."""

from __future__ import annotations

from datetime import timedelta

import pandas as pd
import streamlit as st

from db.connection import use_cloud_sql
from db.postgres_market_history_store import PostgresMarketHistoryStore
from services.background_jobs import BackgroundJob, list_jobs
from services.research_screen import GrowthScreenSnapshotStore, resolve_llm_target, screen_prompt
from ui.session_keys import RESEARCH_SCREEN_RESULT_KEY, SP500_HISTORY_JOB_KEY


def render_research_screen() -> None:
    """Pre-screen the index and review eligible dividend growers in the background."""
    from services.deferred_startup import (
        JOB_RESEARCH_SCREEN,
        _job_running,
        apply_background_results,
        schedule_research_screen,
    )

    apply_background_results()
    st.markdown("##### S&P 500 dividend growth screen")
    from services.portfolio_session import is_demo_session

    notice = st.session_state.pop("growth_snapshot_save_notice", None)
    if notice:
        st.success(notice)
    snapshot_store = None
    if is_demo_session():
        st.caption("Saved lists are unavailable in the shared demo workspace.")
    else:
        try:
            snapshot_store = GrowthScreenSnapshotStore()
            _render_saved_growth_lists(snapshot_store)
        except Exception as exc:  # noqa: BLE001
            st.warning(
                "Saved Growth lists are unavailable. Check the database and pending migrations."
            )
            from utils.logging_config import get_logger

            get_logger("dividendscope.growth").warning(
                "Saved lists unavailable: %s", type(exc).__name__
            )
            snapshot_store = None
    st.caption(
        "Research shortlist, not a buy recommendation. Each run refreshes the S&P 500 "
        "constituent list and pre-screens every constituent with available library data."
    )
    _render_sp500_constituent_history()
    target = resolve_llm_target()
    if target is None:
        st.info(
            "No language model is configured. You can still run the library pre-screen. Set "
            "DIVIDENDSCOPE_LOCAL_LLM_URL for a local server, or set DIVIDENDSCOPE_LLM_API_URL and "
            "its matching DIVIDENDSCOPE_LLM_API_KEY. For Hugging Face, set HF_TOKEN "
            "and leave the cloud URL unset."
        )
        review_limit, shortlist_size = 0, 10
    else:
        st.caption(f"Model: {target.kind} · {target.model or 'default'}.")
        with st.expander("Research prompt"):
            st.code(screen_prompt(), language="text")
        review_limit = int(
            st.number_input(
                "Maximum model reviews",
                min_value=1,
                max_value=600,
                value=600,
                step=1,
                key="research_screen_limit",
                help="One request per eligible stock. Lower the limit to reduce time and provider usage.",
            )
        )
        shortlist_size = int(
            st.number_input(
                "Maximum stocks in the shortlist",
                min_value=1,
                max_value=600,
                value=10,
                step=1,
                key="research_screen_shortlist_size",
                help="Keep up to this many highest-scoring completed reviews in the shortlist.",
            )
        )
    st.caption(
        "Eligible stocks require a recent library snapshot, a positive dividend, a price "
        "above zero and a market cap above $2B. Missing and excluded names are "
        "reported."
    )
    st.caption(
        "The pre-screen uses dividend growth, payout coverage, recent business growth, "
        "financial strength and total return where available; missing factors add no points. "
        "Pre-screen points are not a valuation or recommendation."
    )
    if target is not None:
        st.info(
            "The library does not supply a verified fair-value range, comparable history or "
            "forward catalysts. Valuation, forward growth and near-term upside remain unscored; "
            "results are a watchlist for further research. The model score is capped at 45/100 "
            "while those categories and portfolio diversification are unscored. Snapshot dates "
            "are not verified quote dates. Dividend growth estimates may include special "
            "payments or split effects."
        )
    busy = _job_running(JOB_RESEARCH_SCREEN)
    if busy:
        st.info("Screening in the background. See Background tasks for progress.")
    label = "Run screen" if target is not None else "Run pre-screen"
    if st.button(label, type="primary", key="research_screen_run", disabled=busy):
        if schedule_research_screen(
            target=target, review_limit=review_limit, shortlist_size=shortlist_size
        ):
            st.toast("S&P 500 screening started in Background tasks.")
            st.rerun()
        else:
            st.warning("A screen is already running.")

    report = st.session_state.get("research_screen_report")
    if report:
        st.markdown("#### Run coverage")
        st.caption(
            f"{report['constituent_source']} · list timestamp {report['snapshot_at']} · "
            f"run {report.get('run_at', report['snapshot_at'])} · "
            f"{report['universe_count']} constituents · {report['library_count']} with "
            f"library data · {report['eligible_count']} eligible."
        )
        if not report["constituents_live"]:
            st.warning(
                "The live constituent refresh failed. This run used a cached or bundled list "
                "that may not match the index at the time of the run."
            )
        excluded_counts = report.get("excluded_counts") or {}
        if excluded_counts:
            with st.expander("Missing and excluded constituents"):
                for reason, count in sorted(excluded_counts.items()):
                    st.write(f"{reason}: {count}")
                st.dataframe(
                    pd.DataFrame(
                        [
                            {"ticker": symbol, "reason": reason}
                            for symbol, reason in report["exclusions"].items()
                        ]
                    ),
                    use_container_width=True,
                    hide_index=True,
                )
        missing_count = int(excluded_counts.get("No market document", 0))
        if missing_count:
            from auth.user_context import is_app_admin
            from services.deferred_startup import JOB_ENSURE_SP500, schedule_ensure_sp500

            st.caption(
                f"{missing_count} index tickers have no market document. An administrator can "
                "load missing documents in the background, then run the screen again. "
                "A loaded document can still lack the financial data needed for eligibility."
            )
            if st.button(
                "Load missing S&P data",
                disabled=not is_app_admin() or _job_running(JOB_ENSURE_SP500),
                key="research_screen_load_missing",
            ):
                if schedule_ensure_sp500(symbols=report["symbols"]):
                    st.toast("Loading missing S&P data in Background tasks.")
                    st.rerun()
                else:
                    st.warning(
                        "An S&P data load is already running or admin access is unavailable."
                    )
        st.download_button(
            "Download constituent snapshot",
            pd.DataFrame({"ticker": report["symbols"]}).to_csv(index=False),
            "sp500_constituent_snapshot.csv",
            "text/csv",
            key="research_screen_universe_csv",
        )
        with st.expander("Full eligible pre-screen"):
            st.caption(
                "Pre-screen points: 5-year dividend growth ≥8% (20); 10+ years of increases "
                "(10); earnings payout below 50% (10); FCF payout below 60% (10); positive "
                "revenue, EPS or FCF growth, positive ROE, debt/EBITDA ≤3, and positive "
                "5-year total return (5 each). Missing or inapplicable factors add no points. "
                "These are screening signals, not a fair-value estimate."
            )
            st.dataframe(
                pd.DataFrame(report["prescreen"]), use_container_width=True, hide_index=True
            )
        if report.get("model_review_enabled", True):
            st.caption(
                f"Selected {report['selected_count']} of {report['eligible_count']} eligible stocks; "
                f"attempted {report['attempted_count']}; "
                f"completed {report['successful_count']} model reviews."
            )
            if report["selected_count"] < report["eligible_count"]:
                st.warning(
                    "Only the highest-ranked pre-screen candidates were selected for model review."
                )
            failures = report.get("failures") or {}
            if failures:
                with st.expander("Failed or not reviewed"):
                    for symbol, reason in failures.items():
                        st.write(f"{symbol}: {reason}")
                st.warning(
                    "The model review is incomplete; the shortlist covers only successful reviews."
                )
            if report["eligible_count"] and not report["successful_count"]:
                st.error("No reviews completed. Any previous result is retained.")
            elif report["successful_count"] and not report.get("rows"):
                st.info(
                    "No reviews met the model's evidence requirements. No recommendation was forced."
                )
        if not report["eligible_count"]:
            st.warning("No index constituents met the data and dividend eligibility checks.")

    rows = st.session_state.get(RESEARCH_SCREEN_RESULT_KEY)
    result_report = st.session_state.get("research_screen_result_report")
    if result_report and snapshot_store is not None:
        name = st.text_input("List name (optional)", key="growth_snapshot_name", max_chars=120)
        if st.button("Save Growth list", key="growth_snapshot_save"):
            import uuid

            if not result_report.get("run_id"):
                result_report["run_id"] = uuid.uuid4().hex
            try:
                saved = snapshot_store.save(result_report, name=name)
                st.session_state["growth_snapshot_save_notice"] = (
                    f"Saved {saved.name}. Open Saved Growth lists to compare it later."
                )
                st.session_state["growth_snapshot_select_after_save"] = saved.run_id
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                st.error("Could not save this list. Check the database and try again.")
                from utils.logging_config import get_logger

                get_logger("dividendscope.growth").warning(
                    "List save failed: %s", type(exc).__name__
                )
    if not rows:
        return
    if not result_report:
        st.warning(
            "Earlier results do not include the current S&P coverage or evidence guards. Run the screen again."
        )
        return
    if busy or (report and not report.get("successful_count")):
        st.caption(
            f"Showing results from the previous successful run ({result_report['snapshot_at']})."
        )
    frame = pd.DataFrame(rows)
    show = [
        "rank",
        "ticker",
        "company_name",
        "sector",
        "dividend_yield_pct",
        "dividend_cagr_5y_pct",
        "valuation_view",
        "total_score",
        "decision_label",
        "portfolio_phase",
        "source_confidence",
    ]
    st.dataframe(frame[show], use_container_width=True, hide_index=True)
    st.download_button(
        "Download CSV",
        frame.to_csv(index=False),
        "dividend_growth_screen.csv",
        "text/csv",
        key="research_screen_csv",
    )
    with st.expander("Reasons and risks"):
        for row in rows:
            st.markdown(
                f"**{row['rank']}. {row['ticker']}** — {row['decision_label']}. {row['decision_reason']}"
            )
            if row["key_risks"]:
                st.caption(row["key_risks"])


def _render_saved_growth_lists(store: GrowthScreenSnapshotStore) -> None:
    """Browse saved lists and compare any two runs without requesting new model data."""
    from services.research_screen import compare_growth_screen_rows, growth_comparison_baseline

    snapshots = store.list_snapshots()
    select_after_save = st.session_state.pop("growth_snapshot_select_after_save", None)
    if select_after_save:
        saved = next((item for item in snapshots if item.run_id == select_after_save), None)
        if saved is not None:
            st.session_state["growth_saved_later"] = saved
    with st.expander("Saved Growth lists and comparisons", expanded=False):
        if not snapshots:
            st.caption("Save a completed Growth run to review and compare it later.")
            return
        label = lambda item: f"{item.name} · {item.run_at.strftime('%Y-%m-%d %H:%M')} UTC"  # noqa: E731
        later = st.selectbox(
            "List to inspect", snapshots, format_func=label, key="growth_saved_later"
        )
        current = store.load(later.run_id)
        if current is None:
            st.warning("This saved list is no longer available.")
            return
        selected = int(current.get("selected_count") or 0)
        eligible = int(current.get("eligible_count") or 0)
        completed = int(current.get("successful_count") or 0)
        failures = current.get("failures") or {}
        st.caption(
            f"Run {later.run_at.strftime('%Y-%m-%d %H:%M')} UTC · "
            f"{len(current.get('rows') or [])} listed · {completed}/{selected} reviews completed "
            f"· {eligible} eligible · model {current.get('model_name') or 'unknown'}."
        )
        if (
            not current.get("constituents_live")
            or selected < eligible
            or completed < selected
            or failures
        ):
            st.warning(
                "This saved run used a fallback index list or did not complete all eligible reviews."
            )
        current_rows = current.get("rows") or []
        if current_rows:
            st.dataframe(pd.DataFrame(current_rows), use_container_width=True, hide_index=True)
            st.download_button(
                "Download saved list",
                pd.DataFrame(current_rows).to_csv(index=False),
                "saved_growth_list.csv",
                "text/csv",
                key="growth_saved_csv",
            )
        else:
            st.caption("This completed run returned no qualifying rows.")
        if len(snapshots) < 2:
            st.caption("Save another run to compare changes.")
            return
        interval = st.selectbox(
            "Compare with",
            ["Previous saved run", "Daily", "Weekly", "Monthly", "Choose a saved list"],
            key="growth_comparison_period",
        )
        st.caption(
            "Daily, weekly and monthly use the latest saved run at or before one day, "
            "seven days or one calendar month earlier (UTC)."
        )
        if interval == "Choose a saved list":
            options = [item for item in snapshots if item.run_id != later.run_id]
            earlier = st.selectbox(
                "Earlier list", options, format_func=label, key="growth_saved_earlier"
            )
            if (earlier.run_at, earlier.saved_at, earlier.run_id) >= (
                later.run_at,
                later.saved_at,
                later.run_id,
            ):
                st.warning("Choose an earlier run to compare against this list.")
                return
        else:
            period = {
                "Previous saved run": "previous",
                "Daily": "daily",
                "Weekly": "weekly",
                "Monthly": "monthly",
            }[interval]
            earlier = growth_comparison_baseline(snapshots, later, period)
        if earlier is None:
            st.info("No saved run exists at or before the selected comparison date.")
            return
        previous = store.load(earlier.run_id)
        if previous is None:
            st.warning("The comparison list is no longer available.")
            return
        st.caption(
            f"Comparing {label(earlier)} → {label(later)}. Rank change is positive when a stock moves up."
        )
        if (
            not previous.get("prompt_fingerprint")
            or not current.get("prompt_fingerprint")
            or previous.get("prompt_fingerprint") != current.get("prompt_fingerprint")
            or previous.get("prescreen_version") != current.get("prescreen_version")
            or previous.get("model_name") != current.get("model_name")
        ):
            st.warning(
                "Models or screen versions differ or are unknown; scores and rankings may not be directly comparable."
            )
        if previous.get("shortlist_size") != current.get("shortlist_size"):
            st.warning(
                "These runs used different shortlist sizes; membership changes may reflect the limit."
            )
        prev_selected = int(previous.get("selected_count") or 0)
        prev_eligible = int(previous.get("eligible_count") or 0)
        if (
            not previous.get("constituents_live")
            or prev_selected < prev_eligible
            or int(previous.get("successful_count") or 0) < prev_selected
            or previous.get("failures")
        ):
            st.warning(
                "The earlier run was incomplete or used a fallback index list; membership changes may reflect coverage."
            )
        comparison = compare_growth_screen_rows(previous.get("rows") or [], current_rows)
        if comparison:
            st.dataframe(pd.DataFrame(comparison), use_container_width=True, hide_index=True)
            st.caption(
                "Prices are captured snapshots, not verified live quotes or investment returns."
            )
        else:
            st.caption("Both lists are empty; there are no membership changes to display.")


def _render_sp500_constituent_history() -> None:
    snapshots: list[dict] = []
    if use_cloud_sql():
        try:
            snapshots = PostgresMarketHistoryStore().list_sp500_constituent_snapshots(limit=20)
        except Exception:
            st.caption("S&P 500 membership history is temporarily unavailable.")
    current = st.session_state.get("_research_screen_sp500_snapshot")
    if current and all(row.get("snapshot_id") != current.get("snapshot_id") for row in snapshots):
        snapshots.insert(0, current)
    if not snapshots:
        return

    def label(snapshot: dict) -> str:
        captured = snapshot.get("captured_at")
        if hasattr(captured, "strftime"):
            captured = captured.strftime("%Y-%m-%d %H:%M")
        return (
            f"{captured} · {snapshot.get('symbol_count', len(snapshot.get('symbols') or []))} "
            f"tickers · {snapshot.get('history_status', 'pending')}"
        )

    st.markdown("### S&P 500 membership snapshots")
    selected_id = st.selectbox(
        "Snapshot history",
        [row["snapshot_id"] for row in snapshots],
        format_func=lambda snapshot_id: label(
            next(row for row in snapshots if row["snapshot_id"] == snapshot_id)
        ),
        key="research_screen_sp500_snapshot_pick",
    )
    selected = next(row for row in snapshots if row["snapshot_id"] == selected_id)
    symbols = list(selected.get("symbols") or [])
    job = None
    membership_hash, job_id = st.session_state.get(SP500_HISTORY_JOB_KEY, (None, None))
    if (
        job_id
        and membership_hash == selected.get("membership_hash")
        and selected.get("history_status", "pending") in {"pending", "queued", "running"}
    ):
        from services.deferred_startup import SP500_HISTORY_SCOPE

        job = next((job for job in list_jobs(scope=SP500_HISTORY_SCOPE) if job.id == job_id), None)
    if job and job.status in ("queued", "running"):
        _poll_sp500_history_status(selected, job)
    else:
        _render_sp500_history_status(selected, job)

    csv = pd.DataFrame({"ticker": symbols}).to_csv(index=False)
    captured = selected.get("captured_at")
    date_part = captured.strftime("%Y%m%d") if hasattr(captured, "strftime") else "snapshot"
    st.download_button(
        "Download full S&P 500 ticker snapshot",
        csv,
        f"sp500_constituents_{date_part}.csv",
        "text/csv",
        key="research_screen_sp500_snapshot_download",
    )
    with st.expander(f"View all {len(symbols)} constituents", expanded=False):
        st.dataframe(pd.DataFrame({"ticker": symbols}), use_container_width=True, hide_index=True)


@st.fragment(run_every=timedelta(seconds=2))
def _poll_sp500_history_status(snapshot: dict, job: BackgroundJob) -> None:
    if job.status in ("queued", "running"):
        _render_sp500_history_status(snapshot, job)
    else:
        st.rerun()


def _render_sp500_history_status(snapshot: dict, job: BackgroundJob | None) -> None:
    status = snapshot.get("history_status", "pending")
    summary = snapshot.get("history_summary") or {}
    if job:
        job_status = job.status
        if job_status in ("queued", "running"):
            status = job_status
            st.progress(job.progress, text=job.message or "Checking S&P 500 history")
        elif job_status == "done" and isinstance(job.result, dict):
            summary = job.result
            status = "partial" if summary.get("uncovered") else "complete"
        elif job_status == "error":
            status = "failed"
    st.caption(
        f"Status: {status} · Source: {snapshot.get('source', 'unknown')} · "
        f"source date: {snapshot.get('source_updated_at')} · "
        f"price/history-ready: {summary.get('price_history_ready', 'pending')} / "
        f"{summary.get('requested', len(snapshot.get('symbols') or []))}"
    )
