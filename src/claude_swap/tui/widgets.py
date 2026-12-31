"""Shared render widgets: usage bar rows, account cards, and the accounts panel.

The bar glyphs themselves come from ``claude_swap.usage_bars``, which the
plain CLI draws its bars with too.
"""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable

from rich.cells import cell_len
from rich.text import Text
from textual.widgets import ListItem, Static

from claude_swap import oauth, pace, subscription
from claude_swap.json_output import USAGE_API_KEY, USAGE_RELOGIN_REQUIRED
from claude_swap.models import AccountSnapshot
from claude_swap.oauth import FIVE_HOUR_LABEL
from claude_swap.printer import format_age
from claude_swap.providers.common import KST, format_used_pct, reset_clock, timestamp
from claude_swap.switcher import ERROR_NOTES
from claude_swap.usage_store import STALE_OK_S
from claude_swap.tui import data
from claude_swap.usage_bars import BAR_MAX, BAR_MIN, Palette, bar_cells, switch_line

if TYPE_CHECKING:
    from claude_swap.external import ExternalAccount, ExternalWindow
    from claude_swap.tui.app import CswapApp

def usage_bar(
    label: str,
    pct: float | None,
    suffix: str | None,
    width: int,
    *,
    stale: bool = False,
    threshold: float | None = None,
    palette: Palette = Palette.DARK,
) -> Text:
    """One full bar line: ``5h ━━━━╸────┃──  47%  resets 2h 13m · 20:39``."""
    text = Text()
    text.append(f"{label} ", style=palette.muted)
    text.append(bar_cells(pct, width, stale=stale, threshold=threshold, palette=palette))
    if pct is None:
        text.append("  usage unknown", style=palette.muted)
    else:
        color = palette.severity(pct)
        text.append(f" {format_used_pct(pct):>4}", style=f"{color} dim" if stale else color)
    if suffix:
        text.append(f"  {suffix}", style=palette.muted)
    return text


def _reset_parts(window: dict, now: float) -> tuple[str | None, str | None]:
    """Countdown suffix and its clock-extended variant for one window.

    ``("resets 2h 13m", "resets 2h 13m · 20:39")`` — the second form is what
    a row shows when it has the width for it. Equal when no clock is known.
    """
    reset = data.reset_text(window, now)
    if not reset:
        return None, None
    clock = data.reset_clock(window, now)
    return reset, f"{reset} · {clock}" if clock else reset


def _passed_reset_parts(window: dict, now: float) -> tuple[str, str]:
    """``_reset_parts`` for a window whose reset has passed
    (``oauth.window_reset_passed``): how long ago, then when.

    ``("reset 3h 5m ago", "reset 3h 5m ago · Nov 26 03:42")``.
    """
    reset_utc = datetime.fromisoformat(window["resets_at"])
    ago = f"reset {data.format_duration(now - reset_utc.timestamp())} ago"
    clock = oauth.reset_clock_string(
        reset_utc, datetime.fromtimestamp(now, tz=timezone.utc)
    )
    return ago, f"{ago} · {clock}"


def _pace_suffix(window: dict, fetched_at: float | None) -> str:
    """"(ahead of pace)" when a weekly window is meaningfully ahead, else ""."""
    result = pace.compute_pace(window, fetched_at=fetched_at)
    return "(ahead of pace)" if result and result.ahead else ""


def usage_rows(
    last_good: dict | None, now: float, fetched_at: float | None = None
) -> list[tuple[str, float | None, str, str]]:
    """(label, pct, suffix, suffix_full) rows mirroring the CLI's
    ``_format_usage_lines``. ``pct`` is None for a 5h/7d window reported
    without a figure and for a 5h, 7d or per-model window whose reset has
    passed (``oauth.window_reset_passed``), which then carries no marker and
    says when it ended instead; ``usage_bar`` draws that row as ``usage
    unknown``.

    ``suffix_full`` extends the reset countdown with the absolute clock time
    (``resets 2h 13m · 20:39``) for rows that have room; otherwise it equals
    ``suffix``. Only windows the account actually has produce a row — an
    annual plan without a 7-day window simply has no 7d line. Order matches
    the CLI: spend, 5h, 7d, then per-model scoped windows (e.g. "Fable"),
    the latter marked ``(!)`` at/over their limit. The weekly (7d) and scoped
    rows also carry a "(ahead of pace)" marker when meaningfully ahead of the
    week's expected usage (issue #125) — never the 5h row.
    """
    if not isinstance(last_good, dict):
        return []
    rows: list[tuple[str, float | None, str, str]] = []
    spend = last_good.get("spend")
    if spend:
        amounts = f"${spend['used']:,.2f} / ${spend['limit']:,.2f}"
        reset, reset_full = _reset_parts(spend, now)
        suffix = f"{reset}  {amounts}" if reset else amounts
        suffix_full = f"{reset_full}  {amounts}" if reset_full else amounts
        rows.append(("$$", float(spend["pct"]), suffix, suffix_full))
    for key, label in (("five_hour", FIVE_HOUR_LABEL), ("seven_day", "7d")):
        window = last_good.get(key)
        if window:
            if oauth.window_reset_passed(window, now):
                rows.append((label, None, *_passed_reset_parts(window, now)))
                continue
            reset, reset_full = _reset_parts(window, now)
            suffix, suffix_full = reset or "", reset_full or ""
            if not suffix and window.get("pct") == 0:
                suffix = suffix_full = NOT_STARTED
            if key == "seven_day":
                marker = _pace_suffix(window, fetched_at)
                if marker:
                    suffix = f"{suffix}  {marker}" if suffix else marker
                    suffix_full = f"{suffix_full}  {marker}" if suffix_full else marker
            pct = window.get("pct")
            rows.append((
                label,
                float(pct) if isinstance(pct, (int, float)) else None,
                suffix,
                suffix_full,
            ))
    for window in last_good.get("scoped") or []:
        if oauth.window_reset_passed(window, now):
            rows.append((window["name"], None, *_passed_reset_parts(window, now)))
            continue
        pct = float(window["pct"])
        suffix, suffix_full = _reset_parts(window, now)
        suffix, suffix_full = suffix or "", suffix_full or ""
        if pct >= 100:
            suffix = f"{suffix}  (!)" if suffix else "(!)"
            suffix_full = f"{suffix_full}  (!)" if suffix_full else "(!)"
        else:
            marker = _pace_suffix(window, fetched_at)
            if marker:
                suffix = f"{suffix}  {marker}" if suffix else marker
                suffix_full = f"{suffix_full}  {marker}" if suffix_full else marker
        rows.append((window["name"], pct, suffix, suffix_full))
    rejected = last_good.get("rejected")
    if isinstance(rejected, dict):
        # A refused setup-token probe: at its limit until the refusal ends,
        # whatever the windows above say (auto-switching excludes it).
        reset, reset_full = _reset_parts(rejected, now)
        suffix = f"rejected (!)  {reset}" if reset else "rejected (!)"
        suffix_full = f"rejected (!)  {reset_full}" if reset_full else "rejected (!)"
        rows.append(("probe", 100.0, suffix, suffix_full))
    return rows


# Login-note forms, fullest first: "re-login in 5d 12h", "re-login in 5d",
# nothing. A row carries one only while its login is due
# (``oauth.login_time_left``), so most rows read as if there were no note.
LOGIN_FORMS = ("full", "short", None)


def login_segment(
    acc: AccountSnapshot, form: str | None, now: float | None = None, gap: str = "  "
) -> str:
    """The row's ``re-login in …`` note led by ``gap``, or ``""`` when
    ``form`` is None or the slot's login is not due."""
    if form is None:
        return ""
    quarantined = acc.usage.sentinel == USAGE_RELOGIN_REQUIRED
    note = oauth.format_login_expiry(
        acc.login_expires_at, quarantined, now, short=form == "short"
    )
    return f"{gap}{note}" if note else ""


def fit_login(build: Callable[[str | None], list[Text]], budget: int) -> list[Text]:
    """``build(form)`` for the fullest login form in which every row's first
    line fits ``budget`` columns; usage figures are never cut, so with no
    fitting form the login goes."""
    for form in LOGIN_FORMS:
        rows = build(form)
        if all(cell_len(row.plain.strip("\n").partition("\n")[0]) <= budget for row in rows):
            break
    return rows


def _append_plan(text: Text, acc: AccountSnapshot, gap: str, palette, product: str = "") -> None:
    """``· Ultra`` after the header — the same marker ``cswap list`` prints:
    a lapsed subscription is a highlighted ``Free`` rather than an appended
    "expired", and the age follows once the plan has gone two TTLs without
    refreshing."""
    record = acc.subscription_plan
    if not record:
        return
    plan = record["plan"]
    text.append(f"{gap}· {product + ' ' if product else ''}", style=palette.muted)
    text.append(
        subscription.plan_label(plan),
        style=palette.sev_warn if subscription.is_expired(plan) else palette.muted,
    )
    if time.time() - record["fetchedAt"] >= 2 * subscription.PLAN_TTL_S:
        age = format_age(int(record["fetchedAt"] * 1000))
        text.append(f" ({age})", style=palette.muted)


def _policy_badges(acc: AccountSnapshot, gap: str) -> list[str]:
    """Badge strings for the account's per-account policy, in display order.

    Returns an empty list for an account carrying no policy, which is every
    account in a store that has never used the feature — that is what keeps
    those rows byte-identical to their pre-policy render.

    ``gap`` is the leading separator each render path already uses for its own
    badges (three spaces on the card, two on the minimized row).
    """
    badges: list[str] = []
    if acc.policy.threshold is not None:
        # ``:g`` so 75.0 reads as "75%" and 82.5 keeps its fraction — the store
        # accepts one decimal place and the row shows back exactly what was set.
        badges.append(f"{gap}th {acc.policy.threshold:g}%")
    return badges


def account_card_text(
    acc: AccountSnapshot,
    width: int,
    *,
    threshold: float | None = None,
    weekly_threshold: float | None = None,
    now: float | None = None,
    palette: Palette = Palette.DARK,
    show_tag: bool = True,
    login: str | None = "full",
    label_prefix: str = "",
    fixed_label_width: int | None = None,
    reset_credits: dict | None = None,
    show_usage_status: bool = False,
) -> Text:
    """The full account card: header line + per-window bar rows. Each row's
    tick is the switch line that row is judged against: ``threshold`` on the
    5h (and spend) rows, ``weekly_threshold`` — when set — on the 7d and
    per-model rows, which reset weekly. ``login`` is the form of the re-login
    note that ends the header while the login is due (see ``LOGIN_FORMS``)."""
    now = now if now is not None else time.time()

    text = Text()
    text.append(f"{acc.number:>2}  ", style=f"bold {palette.foreground}")
    if acc.alias:
        text.append(acc.alias, style=f"bold {palette.accent}")
        text.append(f" ({acc.email})", style=palette.foreground)
    else:
        text.append(acc.email, style=palette.foreground)
    if show_tag:
        text.append(f"  [{acc.display_tag}]", style=palette.muted)
    if acc.is_active:
        product = label_prefix.strip()
        text.append(f"   ● {product + ' ' if product else ''}active", style=f"bold {palette.accent}")
    if acc.cloud_pinned:
        text.append("   ○ cloud", style=palette.muted)
    if acc.disabled:
        text.append("   (disabled)", style=palette.muted)
    for badge in _policy_badges(acc, "   "):
        text.append(badge, style=palette.muted)
    _append_plan(text, acc, "   ", palette, label_prefix.strip())
    credits = reset_credits or (acc.usage.last_good.get("reset_credits") if isinstance(acc.usage.last_good, dict) else None)
    age = data.format_age(acc.usage.age_s)
    if age and not show_usage_status:
        text.append(f"   {age}", style=palette.muted)
    text.append(login_segment(acc, login, now, "   "), style=palette.muted)

    sentinel = acc.usage.sentinel
    if show_usage_status and sentinel != USAGE_API_KEY:
        error = acc.usage.last_error
        text.append_text(reading_status(
            acc.usage.fetched_at, ERROR_NOTES.get(error, error) if error else "",
            palette=palette,
        ))
    if sentinel is not None:
        text.append("\n    ")
        style = palette.muted if sentinel == USAGE_API_KEY else palette.sev_warn
        marker = "·" if sentinel == USAGE_API_KEY else "⚠"
        text.append(
            f"{marker} {data.sentinel_label(sentinel, acc.number)}", style=style
        )
        # Same supplementary line `cswap list` prints: the last good
        # measurement behind the sentinel (API-key accounts have no quota to
        # have "seen").
        if sentinel != USAGE_API_KEY:
            last_seen = data.last_seen_note(acc.usage)
            if last_seen is not None:
                text.append("\n    ")
                text.append(f"└ {last_seen}", style=palette.muted)
        return text

    rows = usage_rows(acc.usage.last_good, now, acc.usage.fetched_at)
    if not rows:
        text.append("\n    ")
        text.append("usage unavailable", style=palette.muted)
        if acc.usage.last_error and not show_usage_status:
            # Same wording as the CLI detail line: error KINDS with a
            # friendly note render it, so both surfaces describe the state
            # identically.
            note = ERROR_NOTES.get(acc.usage.last_error, acc.usage.last_error)
            text.append(f" · {note}", style=palette.muted)
        return text

    stale = acc.usage.age_s is not None and acc.usage.age_s > STALE_OK_S
    label_width = fixed_label_width or max(len(label_prefix + label) for label, _pct, _suffix, _full in rows)
    bar_width = max(BAR_MIN, min(BAR_MAX, width - 42 - label_width))
    for label, pct, suffix, suffix_full in rows:
        # everything on a row except the suffix: indent, label, bar, " NNN%"
        # (or "  usage unknown" on a row without a figure), gap
        row_overhead = 4 + label_width + 1 + bar_width + (15 if pct is None else 5) + 2
        # per-row: show the absolute clock only where it fits, so a long
        # spend row degrading doesn't cost the 5h/7d rows their clocks
        if suffix_full != suffix and row_overhead + len(suffix_full) <= width:
            suffix = suffix_full
        row_line = switch_line(label, threshold, weekly_threshold)
        text.append("\n    ")
        text.append(
            usage_bar(
                f"{label_prefix + label:<{label_width}}",
                pct,
                suffix or None,
                bar_width,
                stale=stale,
                threshold=row_line,
                palette=palette,
            )
        )
    if isinstance(credits, dict):
        text.append(reset_row(label_prefix.strip() or "Claude", credits, max(label_width, len("Claude resets")),
                              palette=palette))
    return text


def fitted_card_text(acc: AccountSnapshot, width: int, budget: int, **kwargs) -> Text:
    """``account_card_text`` with the login-note form its header has room for in ``budget`` columns."""
    (card,) = fit_login(
        lambda login: [account_card_text(acc, width, login=login, **kwargs)], budget
    )
    return card


def _end_mini(text: Text, acc: AccountSnapshot, form: str | None, now: float, palette: Palette) -> Text:
    """Close a mini row with its ``re-login in …`` note, while the login is due."""
    note = login_segment(acc, form, now, gap="")
    if note:
        text.append(" · ", style=palette.track)
        text.append(note, style=palette.muted)
    return text


def spend_mini(acc: AccountSnapshot, palette: Palette) -> Text | None:
    """The mini ``$$ 95%`` of an account's spend, or None when it reports none."""
    last_good = acc.usage.last_good
    spend = last_good.get("spend") if isinstance(last_good, dict) else None
    if not spend:
        return None
    pct = float(spend["pct"])
    color = palette.severity(pct)
    stale = acc.usage.age_s is not None and acc.usage.age_s > STALE_OK_S
    return Text.assemble(
        ("$$ ", palette.muted), (f"{pct:.0f}%", f"{color} dim" if stale else color)
    )


def mini_account_text(
    acc: AccountSnapshot,
    now: float,
    *,
    palette: Palette = Palette.DARK,
    login: str | None = "full",
    show_tag: bool = True,
) -> Text:
    """One minimized line for an inactive account.

    ``2  work@acme.dev [personal]   5h 92% · 7d 63%`` — pcts only, severity
    colored; a window at/over 100% brings its reset countdown along, a
    maxed per-model window shows as ``Fable (!)``, and spend ends the usage
    as its percentage alone (``$$ 95%``). Sentinel states show
    their label instead. ``login`` is the form of the ``· re-login in …``
    note that ends the row while the login is due (see ``LOGIN_FORMS``).
    """
    text = Text(no_wrap=True, overflow="ellipsis")
    text.append(f"{acc.number:>2}  ", style=f"bold {palette.muted}")
    if acc.alias:
        text.append(acc.alias, style=f"bold {palette.accent}")
        text.append(f" ({acc.email})", style=palette.foreground)
    else:
        text.append(acc.email, style=palette.foreground)
    if show_tag:
        text.append(f"  [{acc.display_tag}]", style=palette.muted)
    if acc.cloud_pinned:
        text.append("  ○ cloud", style=palette.muted)
    if acc.disabled:
        text.append("  (disabled)", style=palette.muted)
    for badge in _policy_badges(acc, "  "):
        text.append(badge, style=palette.muted)
    _append_plan(text, acc, "  ", palette)
    text.append("   ")

    sentinel = acc.usage.sentinel
    if sentinel is not None:
        style = palette.muted if sentinel == USAGE_API_KEY else palette.sev_warn
        text.append(data.sentinel_label(sentinel, acc.number), style=style)
        return _end_mini(text, acc, login, now, palette)

    last_good = acc.usage.last_good
    fetched_at = acc.usage.fetched_at
    stale = acc.usage.age_s is not None and acc.usage.age_s > STALE_OK_S
    parts = 0
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        window = last_good.get(key) if isinstance(last_good, dict) else None
        if not window:
            continue
        if parts:
            text.append(" · ", style=palette.track)
        if not isinstance(
            window.get("pct"), (int, float)
        ) or oauth.window_reset_passed(window, now):
            # No figure, or one for a window that has ended: unknown, not 0%.
            text.append(f"{label} ", style=palette.muted)
            text.append("?", style=palette.muted)
            parts += 1
            continue
        pct = float(window["pct"])
        color = palette.severity(pct)
        text.append(f"{label} ", style=palette.muted)
        text.append(format_used_pct(pct), style=f"{color} dim" if stale else color)
        if pct >= 100:
            reset = data.reset_text(window, now)
            if reset:
                text.append(f" ({reset})", style=palette.muted)
        elif key == "seven_day":
            result = pace.compute_pace(window, fetched_at=fetched_at)
            if result and result.ahead:
                text.append(" (ahead)", style=palette.sev_warn)
        parts += 1
    maxed = [
        w["name"]
        for w in (last_good.get("scoped") or [] if isinstance(last_good, dict) else [])
        if float(w["pct"]) >= 100 and not oauth.window_reset_passed(w, now)
    ]
    if isinstance(last_good, dict) and isinstance(last_good.get("rejected"), dict):
        maxed.append("rejected")  # a refused setup-token probe
    for name in maxed:
        if parts:
            text.append(" · ", style=palette.track)
        text.append(f"{name} (!)", style=palette.sev_crit)
        parts += 1
    spend = spend_mini(acc, palette)
    if spend:
        if parts:
            text.append(" · ", style=palette.track)
        text.append_text(spend)
        parts += 1
    if not parts:
        text.append("usage unknown", style=palette.muted)
    return _end_mini(text, acc, login, now, palette)


class AccountsPanel(Static):
    """Static account overview: the active account full-size, others as
    one-line minis (in slot order, expanded in place). The dashboard's — and
    with ``show_minis=False`` the auto screen's — always-visible monitor."""

    def __init__(self, *, show_minis: bool = True, id: str | None = None) -> None:
        super().__init__(id=id)
        self._show_minis = show_minis

    def on_mount(self) -> None:
        self.watch(self.app, "snapshot", lambda _snap: self.refresh(layout=True))
        self.watch(self.app, "theme", lambda _t: self.refresh(layout=True))

    def render(self) -> Text:
        app: "CswapApp" = self.app  # type: ignore[assignment]
        palette = Palette.from_theme(app.current_theme)
        snap = app.snapshot
        if snap is None:
            return Text("loading…", style=palette.muted)
        if not snap.accounts:
            return Text(
                "No managed accounts yet.\n"
                "Use the menu below: Add account — sign in to one, save your "
                "current Claude Code login, or use a setup-token / API key.",
                style=palette.muted,
            )
        now = time.time()
        panel_width = self.size.width or 80
        width = panel_width - 2
        # One login-note form for all the minis, so the rows that carry one
        # read alike; the card's header also carries the plan and age, so it
        # fits its own.
        inactive = [acc for acc in snap.accounts if not acc.is_active and self._show_minis]
        minis = iter(
            fit_login(
                lambda login: [
                    mini_account_text(
                        acc, now, palette=palette, login=login,
                        show_tag=app.tag_shown(acc),
                    )
                    for acc in inactive
                ],
                panel_width,
            )
        )
        blocks: list[Text] = []
        for acc in snap.accounts:
            if acc.is_active:
                blocks.append(
                    fitted_card_text(
                        acc, width, panel_width,
                        threshold=(
                            app.threshold_pct
                            if acc.policy.threshold is None
                            else acc.policy.threshold
                        ),
                        weekly_threshold=app.weekly_threshold_pct, now=now,
                        palette=palette, show_tag=app.tag_shown(acc),
                    )
                )
            elif self._show_minis:
                blocks.append(next(minis))
        if not blocks:
            return Text("no active managed login", style=palette.muted)
        text = Text()
        previous_multiline = False
        for i, block in enumerate(blocks):
            multiline = "\n" in block.plain
            if i:
                # breathe around the expanded active card
                text.append("\n\n" if (multiline or previous_multiline) else "\n")
            text.append(block)
            previous_multiline = multiline
        return text


class AccountCard(Static):
    """One account rendered full-size (used by the switch screen's list)."""

    def __init__(self, acc: AccountSnapshot, *, threshold: float | None = None,
                 show_usage_status: bool = False) -> None:
        super().__init__()
        self._acc = acc
        self._threshold = threshold
        self._show_usage_status = show_usage_status
        self._extras: list = []  # (prefix, ExternalAccount) with this card's email
        self._prefix = ""  # product name before each Claude row ("Claude 7d") once a screen mixes products
        self._reset_credits: dict | None = None  # from claude_resets, over the usage reading's own
        self._label_w: int | None = None  # label column shared by every card on the screen

    def set_account(self, acc: AccountSnapshot) -> None:
        self._acc = acc
        self.refresh(layout=True)

    def set_extras(self, extras: list) -> None:
        if extras != self._extras:
            self._extras = list(extras)
            self.refresh(layout=True)

    def set_grid(self, prefix: str, label_w: int | None) -> None:
        if (prefix, label_w) != (self._prefix, self._label_w):
            self._prefix, self._label_w = prefix, label_w
            self.refresh(layout=True)

    def set_reset_credits(self, credits: dict | None) -> None:
        if credits != self._reset_credits:
            self._reset_credits = credits
            self.refresh(layout=True)

    def render(self) -> Text:
        width = self.size.width or 80
        palette = Palette.from_theme(self.app.current_theme)
        card = fitted_card_text(
            self._acc, width, width, threshold=self._threshold, palette=palette,
            label_prefix=self._prefix, fixed_label_width=self._label_w, reset_credits=self._reset_credits,
            show_tag=self.app.tag_shown(self._acc),
            show_usage_status=self._show_usage_status,
        )
        if self._extras:
            # Each merged product adds its header segments to the first line and
            # its rows below the Claude rows.
            cut = card.plain.find("\n")
            cut = len(card.plain) if cut < 0 else cut
            head, rows = card[:cut], card[cut:]
            # Notes (reset credits) only while the header still fits one line.
            for with_notes in (True, False):
                line = head.copy()
                for prefix, ext in self._extras:
                    line.append_text(ext_header_bits(ext if with_notes else replace(ext, note=""), prefix,
                                                     palette=palette))
                if cell_len(line.plain) <= width:
                    break
            head = line
            label_w = self._label_w or max(ext_label_width(ext, p) for p, ext in self._extras)
            for prefix, ext in self._extras:
                rows.append_text(ext_rows(ext, prefix, width, label_w, palette=palette))
            card = head
            card.append_text(rows)
        return card


class AccountItem(ListItem):
    """ListView row wrapping an :class:`AccountCard`; remembers its slot."""

    def __init__(self, acc: AccountSnapshot, *, show_usage_status: bool = False) -> None:
        super().__init__(AccountCard(acc, show_usage_status=show_usage_status))
        self.number = acc.number
        self.email = acc.email
        self.org_uuid = acc.org_uuid
        self.extras: list = []

    def set_account(self, acc: AccountSnapshot) -> None:
        self.number = acc.number
        self.email = acc.email
        self.org_uuid = acc.org_uuid
        self.query_one(AccountCard).set_account(acc)

    def set_extras(self, extras: list) -> None:
        """External accounts with this email, drawn under the Claude rows."""
        self.extras = list(extras)
        self.query_one(AccountCard).set_extras(extras)

    def set_grid(self, prefix: str, label_w: int | None) -> None:
        self.query_one(AccountCard).set_grid(prefix, label_w)

    def set_reset_credits(self, credits: dict | None) -> None:
        self.query_one(AccountCard).set_reset_credits(credits)

    def row_labels(self) -> list[str]:
        card = self.query_one(AccountCard)
        labels = [label for label, *_ in usage_rows(card._acc.usage.last_good, time.time(), card._acc.usage.fetched_at)]
        if card._reset_credits or (isinstance(card._acc.usage.last_good, dict)
                                   and isinstance(card._acc.usage.last_good.get("reset_credits"), dict)):
            labels.append("resets")
        return labels


class MenuItem(ListItem):
    """One menu row: a label plus an action id the screen dispatches on.

    ``account`` is the account a line was drawn from, where it names one.
    """

    def __init__(
        self,
        label: str,
        action_id: str,
        account: AccountSnapshot | None = None,
        *,
        muted: bool = False,
    ) -> None:
        item = Static(label, markup=False)
        if muted:
            item.add_class("menu-item-muted")
        super().__init__(item)
        self.action_id = action_id
        self.account = account


# -- external sources (external.py) ------------------------------------------------
# Drawn like a Claude card: the account at column 4, then one bar row per window,
# labelled "<source label> <window>" ("agy Claude 5h", "Kimi 7d") on the label
# column the screen shares, so every bar, % and reset lines up.


def _bar_width(width: int, label_w: int) -> int:
    return max(BAR_MIN, min(BAR_MAX, width - 42 - label_w))  # a Claude card's formula


def _ext_suffix(acc: "ExternalAccount", w: "ExternalWindow", width: int, label_w: int, bar_w: int) -> str:
    """The same suffix a Claude row gets: live countdown and clock where it fits,
    "(!)" at the limit, "(ahead of pace)" on a weekly window."""
    raw = {"pct": w.used_pct, "resets_at": w.resets_at}
    now = time.time()
    reset, reset_full = _reset_parts(raw, now) if w.resets_at else (None, None)
    if reset is None and w.resets:
        reset = reset_full = f"resets {w.resets}"
    if reset is None and w.used_pct == 0:
        reset = reset_full = NOT_STARTED
    suffix = reset or ""
    if reset_full and 4 + label_w + 1 + bar_w + 5 + 2 + len(reset_full) <= width:
        suffix = reset_full
    if w.used_pct >= 100:
        suffix = f"{suffix}  (!)" if suffix else "(!)"
    elif w.name.endswith("7d") and w.resets_at:
        marker = _pace_suffix(raw, acc.fetched_at or now)
        if marker:
            suffix = f"{suffix}  {marker}" if suffix else marker
    if w.note:
        suffix = f"{suffix}  {w.note}" if suffix else w.note
    return suffix


def _row_label(prefix: str, window: "ExternalWindow") -> str:
    return f"{prefix} {window.name}".strip()


def ext_label_width(acc: "ExternalAccount", prefix: str) -> int:
    labels = [len(_row_label(prefix, w)) for w in acc.windows]
    if acc.reset_credits is not None:
        labels.append(len(f"{acc.product or prefix or acc.source} resets"))
    return max(labels, default=0)


def ext_rows(acc: "ExternalAccount", prefix: str, width: int, label_w: int, *, palette: Palette = Palette.DARK) -> Text:
    """The source's reading status, usage windows and reset credits."""
    text = reading_status(acc.fetched_at, acc.error, product=acc.product or prefix or acc.source,
                          palette=palette)
    bar_w = _bar_width(width, label_w)
    for w in acc.windows:
        label = f"{_row_label(prefix, w):<{label_w}}"
        text.append("\n    ")
        if w.used_pct is None:
            text.append(f"{label} ", style=palette.muted)
            text.append(bar_cells(None, bar_w, palette=palette))
            note = w.note or "unavailable"
            reset_text = ""
            if w.resets_at:
                raw = {"resets_at": w.resets_at}
                now = time.time()
                if oauth.window_reset_passed(raw, now):
                    ago, ago_full = _passed_reset_parts(raw, now)
                    fits = 4 + label_w + 1 + bar_w + 2 + len(note) + 2 + len(ago_full) <= width
                    reset_text = ago_full if fits else ago
                else:
                    reset, reset_full = _reset_parts(raw, now)
                    if reset:
                        fits = bool(reset_full and 4 + label_w + 1 + bar_w + 2 + len(note) + 2 + len(reset_full) <= width)
                        reset_text = reset_full if fits else reset
            elif w.resets:
                reset_text = f"resets {w.resets}"
            tail = f"{note}  {reset_text}" if reset_text else note
            text.append(f"  {tail}", style=palette.muted)
        elif w.resets_at and oauth.window_reset_passed({"resets_at": w.resets_at}):
            # The reading describes a window that has ended: no figure, when it ended (as Claude rows do).
            ago, ago_full = _passed_reset_parts({"resets_at": w.resets_at}, time.time())
            fits = 4 + label_w + 1 + bar_w + 15 + 2 + len(ago_full) <= width
            text.append(usage_bar(label, None, ago_full if fits else ago, bar_w, palette=palette))
        else:
            text.append(usage_bar(label, w.used_pct, _ext_suffix(acc, w, width, label_w, bar_w) or None,
                                  bar_w, palette=palette))
    if acc.reset_credits is not None:
        text.append(reset_row(acc.product or prefix or acc.source, acc.reset_credits, label_w, palette=palette))
    return text


NOT_STARTED = "not started"


def reset_credit_detail(credits: dict, now: float | None = None) -> str:
    """What a "resets" row says: ``7d 1 until Dec 11 07:00, Fable 3 until Mar 9 16:59``."""
    now = time.time() if now is None else now

    def until(expiry) -> str:
        clock = data.reset_clock({"resets_at": expiry}, now) if isinstance(expiry, str) else None
        return f" until {clock}" if clock else ""

    if credits.get("eligible") is False:
        return "not offered"
    kinds = [k for k in credits.get("kinds") or [] if isinstance(k, dict) and k.get("count")]
    if kinds:
        return ", ".join(f"{k['kind']} {k['count']}{until(k.get('expires'))}" for k in kinds)
    count = credits.get("available", credits.get("available_count"))
    count = count if type(count) is int and count >= 0 else 0
    scopes = {n: c for n, c in (credits.get("by_scope") or {}).items() if type(c) is int and c > 0}
    if scopes:
        return ", ".join(f"{n} {c}" for n, c in scopes.items()) + until(credits.get("next_expiry"))
    return f"{count}" + (until(credits.get("next_expiry")) if count else "")


def reset_row(product: str, credits: dict, label_w: int, *, palette: Palette = Palette.DARK) -> Text:
    """The card's last row, on the shared label column: ``Claude resets  7d 1 until …``."""
    text = Text("\n    ")
    text.append(f"{f'{product} resets':<{label_w}} ", style=palette.muted)
    text.append(reset_credit_detail(credits), style=palette.muted)
    return text


def reset_credit_text(product: str, credits: dict, now: float | None = None) -> str:
    """``Codex 1 reset credit until Dec 13 06:36``: one wording for every product."""
    if credits.get("eligible") is False:
        return f"{product} reset credits not offered"
    count = credits.get("available", credits.get("available_count"))
    count = count if type(count) is int and count >= 0 else 0
    text = f"{product} {count} reset credit{'' if count == 1 else 's'}"
    scopes = credits.get("by_scope")
    if isinstance(scopes, dict) and scopes:
        text += " (" + ", ".join(f"{name} {amount}" for name, amount in scopes.items()) + ")"
    expiry = credits.get("next_expiry")
    if count and isinstance(expiry, str):
        clock = data.reset_clock({"resets_at": expiry}, time.time() if now is None else now)
        if clock:
            text += f" until {clock}"
    return text


def _plan_text(plan: str) -> str:
    return plan[:1].upper() + plan[1:] if plan.islower() else plan


def ext_header_bits(acc: "ExternalAccount", prefix: str, *, palette: Palette = Palette.DARK) -> Text:
    product = acc.product or prefix or acc.source
    text = Text()
    if acc.active:
        text.append(f"   ● {product} active", style=f"bold {palette.accent}")
    if acc.held:
        text.append("   (held)", style=palette.muted)
    if acc.priority:
        text.append(f"   p:{acc.priority}", style=palette.muted)
    if acc.threshold is not None:
        text.append(f"   th {acc.threshold:g}%", style=palette.muted)
    if acc.plan:
        plan = _plan_text(acc.plan)
        named = plan if plan.casefold().startswith(product.casefold()) else f"{product} {plan}"
        text.append(f"   · {named}", style=palette.muted)
    if acc.note:
        noted = (
            acc.note
            if acc.note.casefold().startswith((product.casefold(), "oauth "))
            else f"{product} {acc.note}"
        )
        text.append(f"   · {noted}", style=palette.muted)
    return text


def reading_status(fetched_at: float | None, error: str, *, product: str = "",
                   palette: Palette) -> Text:
    """The displayed measurement's time and the latest lookup failure, if any."""
    stamp = timestamp(fetched_at)
    when = f"Last read {reset_clock(stamp, datetime.now(KST))} KST" if stamp else "No usage reading yet"
    label = f"{product} · " if product else ""
    text = Text(f"\n    {label}{when}", style=palette.muted)
    if error:
        text.append(f" · ⚠ {error}", style=palette.sev_warn)
    return text


def external_card_text(acc: "ExternalAccount", width: int, *, prefix: str = "", label_w: int | None = None,
                       palette: Palette = Palette.DARK) -> Text:
    text = Text()
    if acc.number:
        text.append(f"{acc.number:>2}  ", style=f"bold {palette.foreground}")
    else:
        text.append("    ")
    if acc.alias:
        text.append(acc.alias, style=f"bold {palette.accent}")
        text.append(f" ({acc.account})", style=palette.foreground)
    else:
        text.append(acc.account, style=palette.foreground)
    text.append(ext_header_bits(acc, prefix, palette=palette))
    text.append(ext_rows(acc, prefix, width, label_w or ext_label_width(acc, prefix), palette=palette))
    return text


class ExternalCard(Static):
    def __init__(self, acc: "ExternalAccount", prefix: str = "") -> None:
        super().__init__()
        self._acc = acc
        self._prefix = prefix
        self._label_w: int | None = None

    def set_grid(self, label_w: int | None) -> None:
        if label_w != self._label_w:
            self._label_w = label_w
            self.refresh(layout=True)

    def set_account(self, acc: "ExternalAccount") -> None:
        self._acc = acc
        self.refresh(layout=True)

    def render(self) -> Text:
        return external_card_text(self._acc, self.size.width or 80, prefix=self._prefix, label_w=self._label_w,
                                  palette=Palette.from_theme(self.app.current_theme))


class ExternalRow(ListItem):
    """Base of the rows a WatchScreen adds after the Claude accounts."""

    key: tuple


class ExternalHeader(ExternalRow):
    """A source's section title; disabled, so the cursor steps over it."""

    def __init__(self, name: str, title: str) -> None:
        super().__init__(Static(Text(title, style="bold")), disabled=True, classes="ext-header")
        self.key = ("header", name)
        self.title = title

    def set_note(self, note: str) -> None:
        """Muted text after the title ("Antigravity · 6 agy running ...")."""
        text = Text(self.title, style="bold")
        if note:
            text.append(f" · {note}", style="dim")
        self.query_one(Static).update(text)


class ExternalItem(ExternalRow):
    """One external-source account, drawn like a Claude card."""

    def __init__(self, acc: "ExternalAccount", *, prefix: str = "") -> None:
        super().__init__(ExternalCard(acc, prefix))
        self.acc = acc
        self.key = acc.key

    def set_account(self, acc: "ExternalAccount") -> None:
        self.acc = acc
        self.query_one(ExternalCard).set_account(acc)

    def set_grid(self, label_w: int | None) -> None:
        self.query_one(ExternalCard).set_grid(label_w)
