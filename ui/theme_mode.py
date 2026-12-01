"""Light / dark appearance for DividendScope."""

from __future__ import annotations

import streamlit as st

THEME_SESSION_KEY = "ds_theme_mode"
THEME_DARK = "dark"
THEME_LIGHT = "light"
THEME_LABELS = ("Dark", "Light")


def normalize_theme(value: str | None) -> str:
    if (value or "").lower() == THEME_LIGHT:
        return THEME_LIGHT
    return THEME_DARK


def init_theme_mode() -> str:
    if THEME_SESSION_KEY not in st.session_state:
        st.session_state[THEME_SESSION_KEY] = THEME_DARK
    return normalize_theme(st.session_state[THEME_SESSION_KEY])


def get_theme_mode() -> str:
    return init_theme_mode()


def set_theme_mode(mode: str) -> None:
    st.session_state[THEME_SESSION_KEY] = normalize_theme(mode)


def theme_label(mode: str | None = None) -> str:
    return "Light" if normalize_theme(mode or get_theme_mode()) == THEME_LIGHT else "Dark"


def _sync_theme_from_control(key: str) -> None:
    choice = st.session_state.get(key)
    if choice:
        set_theme_mode(str(choice).lower())


def theme_tokens(mode: str) -> dict[str, str]:
    """CSS custom property values (suffix after --ds-).

    One source of truth for light/dark. Aliases keep older selectors working.
    """
    shared = {
        # Brand (launch HTML teal family, navy app shell)
        "primary": "#2dd4bf",
        "primary-hover": "#14b8a6",
        "primary-dark": "#14b8a6",
        "primary-light": "#5eead4",
        "accent": "#38bdf8",
        # Radius scale (launch visual system)
        "radius-sm": "10px",
        "radius": "14px",
        "radius-md": "14px",  # alias of radius
        "radius-lg": "18px",
        "radius-pill": "999px",
        # Spacing scale
        "space-1": "4px",
        "space-2": "8px",
        "space-3": "12px",
        "space-4": "16px",
        "space-5": "24px",
        "space-6": "32px",
        "space-7": "48px",
        "space-8": "64px",
        # Layout
        "content-width": "1200px",
        "focus": "0 0 0 3px rgba(45, 212, 191, 0.4)",
        # Semantic status (shared hues; surfaces adapt per theme)
        "healthy": "#34d399",
        "success": "#34d399",  # alias of healthy
        "warning": "#fbbf24",
        "risk": "#f87171",
        "confirmed": "#60a5fa",
        "estimated": "#7db7ff",
    }
    if normalize_theme(mode) == THEME_LIGHT:
        return {
            **shared,
            "bg": "#f1f5f9",
            "bg-elevated": "#ffffff",
            "surface": "#ffffff",
            "surface-elevated": "#f8fafc",
            "surface-high": "#f8fafc",  # alias of surface-elevated
            "surface-highlight": "rgba(45, 212, 191, 0.08)",
            "border": "#cbd5e1",
            "border-subtle": "#e2e8f0",
            "text": "#0f172a",
            "text-muted": "#64748b",  # alias of muted
            "muted": "#64748b",
            "highlight-bg": "rgba(45, 212, 191, 0.08)",
            "highlight-border": "rgba(13, 148, 136, 0.45)",
            "highlight-glow": "0 0 0 1px rgba(13, 148, 136, 0.2), 0 8px 24px rgba(13, 148, 136, 0.1)",
            "shadow": "0 1px 2px rgba(15, 23, 42, 0.06), 0 4px 14px rgba(15, 23, 42, 0.06)",
            "shadow-lg": "0 10px 28px rgba(15, 23, 42, 0.1)",
            "shadow-card": "0 12px 36px rgba(15, 23, 42, 0.10)",
            "app-gradient": (
                "radial-gradient(circle at 8% 0%, rgba(45, 212, 191, 0.10), transparent 28rem), "
                "linear-gradient(180deg, #e2e8f0 0%, var(--ds-bg) 140px, var(--ds-bg) 100%)"
            ),
            "btn-bg": "#ffffff",
            "btn-bg-hover": "#f1f5f9",
            "btn-text": "#0f172a",
            "btn-border": "#94a3b8",
            "btn-border-hover": "#64748b",
            "btn-primary-text": "#042f2e",
            "danger-text": "#b91c1c",
            "btn-shadow": "0 1px 2px rgba(15, 23, 42, 0.08)",
            "chart-paper": "#ffffff",
            "chart-plot": "#f8fafc",
            "chart-grid": "rgba(148, 163, 184, 0.35)",
            "healthy-bg": "rgba(16, 185, 129, 0.10)",
            "warning-bg": "rgba(245, 158, 11, 0.10)",
            "risk-bg": "rgba(239, 68, 68, 0.08)",
            "confirmed-bg": "rgba(59, 130, 246, 0.08)",
            "estimated-bg": "rgba(125, 183, 255, 0.10)",
        }
    return {
        **shared,
        "bg": "#08111f",
        "bg-elevated": "#0d1828",
        "surface": "#111e30",
        "surface-elevated": "#17263a",
        "surface-high": "#17263a",  # alias of surface-elevated
        "surface-highlight": "rgba(45, 212, 191, 0.10)",
        "border": "rgba(148, 163, 184, 0.16)",
        "border-subtle": "rgba(148, 163, 184, 0.10)",
        "text": "#e8eef7",
        "text-muted": "#94a3b8",  # alias of muted
        "muted": "#94a3b8",
        "highlight-bg": "rgba(45, 212, 191, 0.1)",
        "highlight-border": "rgba(45, 212, 191, 0.5)",
        "highlight-glow": "0 0 0 1px rgba(45, 212, 191, 0.25), 0 8px 28px rgba(45, 212, 191, 0.12)",
        "shadow": "0 1px 3px rgba(0, 0, 0, 0.35), 0 4px 18px rgba(0, 0, 0, 0.25)",
        "shadow-lg": "0 10px 36px rgba(0, 0, 0, 0.45)",
        "shadow-card": "0 12px 36px rgba(0, 0, 0, 0.18)",
        "app-gradient": (
            "radial-gradient(circle at 8% 0%, rgba(45, 212, 191, 0.14), transparent 30rem), "
            "radial-gradient(circle at 92% 12%, rgba(96, 229, 167, 0.07), transparent 28rem), "
            "linear-gradient(145deg, #061018 0%, var(--ds-bg) 52%, #050a14 100%)"
        ),
        "btn-bg": "#1a2740",
        "btn-bg-hover": "#243452",
        "btn-text": "#e8eef7",
        "btn-border": "#3d5270",
        "btn-border-hover": "#4a6282",
        "btn-primary-text": "#ecfdf5",
        "danger-text": "#fecaca",
        "btn-shadow": "0 1px 3px rgba(0, 0, 0, 0.35)",
        "chart-paper": "#131c2e",
        "chart-plot": "#0f172a",
        "chart-grid": "rgba(148, 163, 184, 0.14)",
        "healthy-bg": "rgba(16, 185, 129, 0.15)",
        "warning-bg": "rgba(245, 158, 11, 0.12)",
        "risk-bg": "rgba(239, 68, 68, 0.12)",
        "confirmed-bg": "rgba(59, 130, 246, 0.12)",
        "estimated-bg": "rgba(125, 183, 255, 0.10)",
    }


def build_theme_root_css(mode: str) -> str:
    tokens = theme_tokens(mode)
    body = "\n".join(f"  --ds-{key}: {value};" for key, value in tokens.items())
    return f":root {{\n{body}\n}}\n"


def render_theme_toggle(*, sidebar: bool = False) -> None:
    """Segmented control to switch light / dark appearance."""
    current = get_theme_mode()
    control_kwargs = {
        "label": "Theme",
        "options": list(THEME_LABELS),
        "default": theme_label(current),
        "key": f"ds_theme_toggle_{'sidebar' if sidebar else 'main'}",
        "on_change": _sync_theme_from_control,
        "args": (f"ds_theme_toggle_{'sidebar' if sidebar else 'main'}",),
        "label_visibility": "collapsed",
        "help": "Switch between dark and light appearance",
    }
    if sidebar:
        with st.sidebar:
            choice = st.segmented_control(**control_kwargs)
    else:
        choice = st.segmented_control(**control_kwargs)
    selected = normalize_theme(str(choice).lower() if choice else current)
    if selected != current:
        set_theme_mode(selected)
