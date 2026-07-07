"""iron_mind_tg_format — the SINGLE source of Telegram message aesthetics for every agent message.

Alex 2026-07-04: "I need my agents to be sending me telegram messages that [are] aesthetically
beautiful." The Telegram `send()` is PLAIN TEXT (no parse_mode), so beauty comes from emoji +
unicode bars/rules + aligned columns — NOT markdown (a literal `*bold*` shows the asterisks).

Every CODE-built message (briefs, digests, alerts, notifications) should render through these
helpers so the look is consistent and nothing can drift back into a raw-JSON dump. Pure, dependency-
free functions — safe to import anywhere. LLM/brain-generated prose doesn't need these; this is for
the deterministic messages code assembles itself.
"""
from __future__ import annotations

RULE_CH = "━"
BAR_FULL, BAR_EMPTY = "▓", "░"

# Status icons — one vocabulary so ✅/⚠️/🚨 mean the same thing in every message.
OK, WARN, ALERT = "✅", "⚠️", "🚨"
UP, DOWN, FLAT = "📈", "📉", "➖"
MONEY, CLOCK, DRAFT, SENT, PIN = "💰", "🕒", "📄", "📤", "📌"
IDEA, ROCKET, CHECK, DOT = "💡", "🚀", "✔️", "•"

_BRAND = {"vector": "🔵  VECTOR", "bmg": "🟢  BMG", "stucco": "🟤  STUCCO"}


def rule(width: int = 24) -> str:
    """A horizontal divider."""
    return RULE_CH * max(1, int(width))


def money(v, dash: str = "—") -> str:
    """$4,450 — whole dollars, comma-grouped. Non-numeric -> an em dash, never a crash/None."""
    try:
        return f"${float(v):,.0f}"
    except (TypeError, ValueError):
        return dash


def pct(v, dash: str = "—") -> str:
    """11.7% — trims trailing zeros (11.0 -> '11%'). Non-numeric -> dash."""
    try:
        return f"{float(v):g}%"
    except (TypeError, ValueError):
        return dash


def num(v, dash: str = "—") -> str:
    """Comma-grouped integer-ish number. Non-numeric -> dash."""
    try:
        f = float(v)
        return f"{int(f):,}" if f == int(f) else f"{f:,g}"
    except (TypeError, ValueError):
        return dash


def bar(n, mx, width: int = 10) -> str:
    """A proportional unicode bar (▓ fill on ░ track), scaled n/mx to `width` cells."""
    try:
        n, mx = float(n), float(mx)
    except (TypeError, ValueError):
        return BAR_EMPTY * width
    if mx <= 0:
        return BAR_EMPTY * width
    fill = max(0, min(width, round(width * n / mx)))
    return BAR_FULL * fill + BAR_EMPTY * (width - fill)


def kv(label: str, value, pad: int = 14, indent: int = 3) -> str:
    """An aligned key/value row: `   Label          value`. `pad` aligns the values into a column."""
    return f"{' ' * indent}{str(label):<{pad}} {value}"


def brand_head(b: str) -> str:
    """🔵 VECTOR / 🟢 BMG header for a per-brand section."""
    return _BRAND.get(str(b or "").lower(), str(b or "").upper())


def header(title: str, subtitle: str | None = None, icon: str = "📊", width: int = 24) -> list[str]:
    """Card header: `📊  TITLE` + optional subtitle + a rule. Returns lines."""
    lines = [f"{icon}  {str(title).upper()}"]
    if subtitle:
        lines.append(f"     {subtitle}")
    lines.append(rule(width))
    return lines


def section(title: str, icon: str = "") -> list[str]:
    """A blank spacer + a section heading. Returns lines."""
    head = f"{icon}  {title}".strip() if icon else str(title)
    return ["", head]


def bullets(items, icon: str = DOT, indent: int = 3) -> list[str]:
    """`   • item` lines; skips blanks."""
    return [f"{' ' * indent}{icon} {str(i).strip()}" for i in (items or []) if str(i).strip()]


def footer(text, icon: str = IDEA, width: int = 24) -> list[str]:
    """A rule + `💡  text` closing note. Empty text -> nothing."""
    t = str(text or "").strip()
    return ["", rule(width), f"{icon}  {t}"] if t else []


def card(*, icon: str, title: str, subtitle: str | None = None, body_lines,
         footer_text: str | None = None, footer_icon: str = IDEA, width: int = 24) -> str:
    """Assemble a full message: header + body + optional footer. The one call most messages use."""
    out = header(title, subtitle, icon, width)
    out += list(body_lines or [])
    out += footer(footer_text, footer_icon, width)
    return "\n".join(out)


def trend(delta) -> str:
    """📈 / 📉 / ➖ for a signed delta."""
    try:
        d = float(delta)
    except (TypeError, ValueError):
        return FLAT
    return UP if d > 0 else (DOWN if d < 0 else FLAT)
