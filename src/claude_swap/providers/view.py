from __future__ import annotations

import json
import shutil
import time
from datetime import datetime, timezone

from rich.text import Text

from claude_swap import list_view, pace, printer
from claude_swap.usage_bars import BAR_MAX, BAR_MIN, Palette, bar_cells

from .accounts import Account
from .codex_auto import earliest_reset, left
from .codex_policy import NAMES, Policy
from .common import (
    KST,
    ProviderAccountQuota,
    QuotaWindow,
    ResetCredits,
    format_used_pct,
    quota_cells,
    quota_status,
    reset_clock,
    reset_credit_cells,
    timestamp,
    used_percent,
)
from .quota import quota_payload


def _palette() -> Palette:
    if list_view._get_console().color_system == "standard":
        return Palette.BASIC
    return Palette.LIGHT if printer.current_theme() == "light" else Palette.DARK


def _window_sort_key(provider: str, item: QuotaWindow) -> tuple:
    name = item.name.replace("Claude and GPT", "Claude")
    family, _, period = name.rpartition(" ")
    unit = {"m": 60, "h": 3600, "d": 86400}.get(period[-1:], 0)
    try:
        seconds = float(period[:-1]) * unit if unit else float("inf")
    except ValueError:
        seconds = float("inf")
    if provider == "agy":
        return (family != "Claude", family, seconds, item.name)
    return (family != "", family, seconds, item.name)


def _display_window_name(provider: str, item: QuotaWindow) -> str:
    if provider == "agy":
        return item.name.replace("Claude and GPT", "Claude")
    return item.name


def _format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{max(1, minutes)}m"


def _window_reset_suffix(item: QuotaWindow, used_pct: float | None, now: float, fetched_at: float | None) -> tuple[str, bool]:
    if item.disabled:
        return (f"blocked ({item.note})", False) if item.note else ("blocked", False)
    if used_pct is None:
        return "unavailable", False
    if item.resets_at:
        try:
            moment = datetime.fromisoformat(item.resets_at)
        except ValueError:
            moment = None
        if moment is not None:
            delta = moment.timestamp() - now
            clock = reset_clock(item.resets_at, datetime.fromtimestamp(now, KST))
            if delta <= 0:
                return f"reset {_format_duration(-delta)} ago · {clock}", True
            suffix = f"resets {clock}  in {_format_duration(delta)}"
            if used_pct >= 100:
                suffix += "  (!)"
            elif item.name.endswith("7d"):
                result = pace.compute_pace({"pct": used_pct, "resets_at": item.resets_at}, fetched_at=fetched_at)
                if result and result.ahead:
                    suffix += "  (ahead of pace)"
            return suffix, False
    if used_pct == 0:
        return "not started", False
    return "", False


def _header_text(
    account: Account,
    policy: Policy,
    plan: str | None,
    palette: Palette,
) -> Text:
    text = Text()
    text.append(f"{account.number:>3}  ", style="dim")
    if account.alias:
        text.append(account.alias, style=f"bold {palette.accent}")
        text.append(f"  {account.label}", style=palette.muted)
    else:
        text.append(account.label, style="bold")
    if account.active:
        text.append("  ")
        if printer.colors_enabled():
            text.append(" ACTIVE ", style=f"bold {palette.background} on {palette.accent}")
        else:
            text.append("[ACTIVE]")
    if account.path is None:
        text.append("  (unsaved)", style=palette.sev_warn)
    if policy.held:
        text.append("  (held)", style=palette.muted)
    if policy.priority:
        text.append(f"  p:{policy.priority}", style=palette.muted)
    if policy.threshold is not None:
        text.append(f"  th {policy.threshold:g}%", style=palette.muted)
    if plan:
        text.append("  · ", style=palette.muted)
        text.append(plan, style=palette.accent)
    return text


def _credit_line(label_width: int, credits: ResetCredits, now_dt: datetime, palette: Palette) -> Text:
    remaining, expiry, note = reset_credit_cells(credits, now_dt)
    text = Text()
    text.append(f"{'resets:':<{label_width + 1}} ", style=palette.muted)
    parts = [remaining]
    if expiry != "-":
        parts.append(f"until {expiry} KST")
    if note:
        parts.append(note)
    text.append("  ·  ".join(parts), style=palette.muted)
    return text


def _window_line(
    provider: str,
    item: QuotaWindow,
    label_width: int,
    bar_width: int | None,
    threshold: float | None,
    now: float,
    fetched_at: float | None,
    palette: Palette,
) -> Text:
    label = _display_window_name(provider, item)
    used_pct = None if item.disabled or item.remaining_pct is None else used_percent(item.remaining_pct)
    suffix, passed = _window_reset_suffix(item, used_pct, now, fetched_at)
    shown_pct = None if passed else used_pct
    text = Text()
    text.append(f"{label + ':':<{label_width + 1}} ", style=palette.muted)
    if bar_width is not None:
        text.append(bar_cells(shown_pct, bar_width, threshold=threshold, palette=palette))
        text.append(" ")
    if shown_pct is None:
        text.append(f"{'?' if passed else '-':>4}", style=palette.muted)
    else:
        text.append(f"{format_used_pct(shown_pct):>4}", style=palette.severity(shown_pct))
    if suffix:
        style = palette.sev_crit if "(!)" in suffix or suffix.startswith("blocked") else palette.muted
        text.append(f"   {suffix}", style=style)
    return text


def _account_lines(
    provider: str,
    row: ProviderAccountQuota | None,
    policy: Policy,
    *,
    label_width: int,
    bar_width: int | None,
    now: float,
    palette: Palette,
) -> list[Text]:
    now_dt = datetime.fromtimestamp(now, KST)
    lines: list[Text] = []
    if row is None:
        return lines
    for item in sorted(row.windows, key=lambda w: _window_sort_key(provider, w)):
        lines.append(
            _window_line(
                provider,
                item,
                label_width,
                bar_width,
                policy.threshold,
                now,
                row.fetched_at,
                palette,
            )
        )
    if row.reset_credits is not None:
        lines.append(_credit_line(label_width, row.reset_credits, now_dt, palette))
    status_parts = []
    if row.error:
        status_parts.append(f"{row.status}: {row.error}")
    elif row.status != "ok":
        status_parts.append(row.status)
    if row.fetched_at is not None:
        status_parts.append(f"read {reset_clock(timestamp(row.fetched_at), now_dt)} KST")
    if row.retry_at is not None and row.retry_at > now:
        status_parts.append(f"retry {reset_clock(timestamp(row.retry_at), now_dt)} KST")
    if status_parts and (row.error or row.status != "ok" or not lines):
        style = palette.sev_warn if row.error or row.status in ("error", "backoff", "stale") else palette.muted
        lines.append(Text(" · ".join(status_parts), style=style))
    elif row.fetched_at is not None and lines:
        lines.append(Text(f"read {reset_clock(timestamp(row.fetched_at), now_dt)} KST", style=palette.muted))
    return lines


def _usable_sort_key(
    account: Account,
    row: ProviderAccountQuota | None,
    policy: Policy,
    families: tuple[str, ...] | None,
) -> tuple:
    if policy.held:
        return (3, 0.0, int(account.number))
    if row is None or row.status != "ok":
        return (2, 0.0, int(account.number))
    rem = left(row, families)
    if rem is None:
        return (2, 0.0, int(account.number))
    if rem > 0:
        return (0, -policy.priority, -rem, int(account.number))
    return (1, earliest_reset(row, families), int(account.number))


def _bar_width_for(label_width: int) -> int | None:
    if not printer.stdout_is_terminal():
        return None
    columns = shutil.get_terminal_size((100, 24)).columns
    room = columns - 5 - 2 - (label_width + 1) - 1 - 1 - 44
    if room < BAR_MIN:
        return None
    return min(BAR_MAX, room)


def print_provider_list(
    provider: str,
    accounts: list[Account],
    rows: list[ProviderAccountQuota],
    policies: dict[str, Policy],
    plans: dict[str, str],
    *,
    pin_info: dict | None = None,
    sessions: list[dict] | None = None,
    families: tuple[str, ...] | None = None,
    usable_first: bool = False,
    show_quota: bool = True,
) -> None:
    title = NAMES.get(provider, provider)
    if not accounts:
        print(printer.dimmed(f"No {title} accounts configured. Sign in with `{provider}` then run `cswap {provider} add`."))
        return
    by_identity = {row.login_ref: row for row in rows if row.login_ref}
    by_label = {row.account: row for row in rows if row.account != "-"}
    paired = []
    for acc in accounts:
        row = by_identity.get(acc.login.identity) or by_label.get(acc.label) if show_quota else None
        policy = policies.get(acc.login.identity, Policy())
        plan = plans.get(acc.label) or plans.get("*") or (row.plan if row else None)
        paired.append((acc, row, policy, plan))
    if usable_first and show_quota:
        paired.sort(key=lambda item: _usable_sort_key(item[0], item[1], item[2], families))

    palette = _palette()
    labels = [
        _display_window_name(provider, w)
        for _, row, _, _ in paired
        if row is not None
        for w in row.windows
    ]
    if any(row is not None and row.reset_credits is not None for _, row, _, _ in paired):
        labels.append("resets")
    label_width = max((len(name) for name in labels), default=6)
    bar_width = _bar_width_for(label_width) if show_quota else None
    now = time.time()

    print(printer.bolded(f"{title} accounts:"))
    for idx, (acc, row, policy, plan) in enumerate(paired):
        if idx and show_quota:
            print()
        print(list_view.to_ansi(_header_text(acc, policy, plan, palette)))
        if show_quota:
            detail_lines = _account_lines(
                provider,
                row,
                policy,
                label_width=label_width,
                bar_width=bar_width,
                now=now,
                palette=palette,
            )
            for tree_line in list_view.tree(detail_lines):
                print("     " + list_view.to_ansi(tree_line))

    footer_lines: list[str] = []
    if families is not None:
        footer_lines.append(f"{printer.dimmed('Auto-switch families:')} {', '.join(families)}")
    if pin_info and pin_info.get("pinned"):
        state = "active matches" if pin_info.get("matches") else f"active is {pin_info.get('active') or 'none'}"
        footer_lines.append(f"{printer.dimmed('Pinned login:')} {pin_info.get('account')} ({state})")
    if sessions:
        counts: dict[str | None, int] = {}
        for item in sessions:
            owner = item["account"]
            if owner and item.get("alias"):
                owner = f"{item['alias']} ({owner})"
            counts[owner] = counts.get(owner, 0) + 1
        parts = [f"{n} on {owner}" for owner, n in counts.items() if owner]
        if None in counts:
            parts.append(f"{counts[None]} from before cswap's record")
        footer_lines.append(f"{printer.dimmed(f'Running {provider} sessions ({len(sessions)}):')} {', '.join(parts)}")
    if footer_lines:
        print()
        for line in footer_lines:
            print(line)


def print_provider_status(
    provider: str,
    accounts: list[Account],
    row: ProviderAccountQuota | None,
    policies: dict[str, Policy],
    plans: dict[str, str],
    *,
    pin_info: dict | None = None,
    sessions: list[dict] | None = None,
    families: tuple[str, ...] | None = None,
) -> None:
    title = NAMES.get(provider, provider)
    active = next((acc for acc in accounts if acc.active), None)
    if active is None:
        print(f"{printer.bolded('Status:')} {printer.dimmed(f'No active {title} login')}")
        return
    palette = _palette()
    policy = policies.get(active.login.identity, Policy())
    plan = plans.get(active.label) or plans.get("*") or (row.plan if row else None)
    saved_count = sum(1 for acc in accounts if acc.path is not None)
    held_count = sum(1 for acc in accounts if policies.get(acc.login.identity, Policy()).held)
    name = f"{active.alias} ({active.label})" if active.alias else active.label
    header = Text()
    header.append("Status: ", style="bold")
    header.append(f"{title} #{active.number}", style=f"bold {palette.accent}")
    header.append(f" ({name})")
    if active.path is None:
        header.append("  (unsaved)", style=palette.sev_warn)
    if policy.held:
        header.append("  (held)", style=palette.muted)
    if plan:
        header.append("  · ", style=palette.muted)
        header.append(plan, style=palette.accent)
    print(list_view.to_ansi(header))
    summary = f"Total saved accounts: {saved_count}" + (f" ({held_count} held)" if held_count else "")
    print(f"  {printer.dimmed(summary)}")
    if row is not None:
        labels = [_display_window_name(provider, w) for w in row.windows]
        if row.reset_credits is not None:
            labels.append("resets")
        label_width = max((len(item) for item in labels), default=6)
        bar_width = _bar_width_for(label_width)
        for tree_line in list_view.tree(
            _account_lines(
                provider,
                row,
                policy,
                label_width=label_width,
                bar_width=bar_width,
                now=time.time(),
                palette=palette,
            )
        ):
            print("  " + list_view.to_ansi(tree_line))
    if families is not None:
        print(f"  {printer.dimmed('Auto-switch families:')} {', '.join(families)}")
    if pin_info and pin_info.get("pinned"):
        state = "active matches" if pin_info.get("matches") else f"active is {pin_info.get('active') or 'none'}"
        print(f"  {printer.dimmed('Pinned login:')} {pin_info.get('account')} ({state})")
    if sessions:
        print(f"  {printer.dimmed(f'Running {provider} sessions:')} {len(sessions)}")


_PROVIDER_POOL_HINTS = {
    "agy": "Antigravity 5h/7d weekly pool",
    "google-ai-ultra": "OMP 3rd-party monthly pool · separate from agy 5h/7d",
}


def print_quota_rows(
    rows: list[ProviderAccountQuota],
    json_output: bool,
    *,
    metadata: dict[str, tuple[dict[str, str], dict[str, Policy]]] | None = None,
) -> None:
    if json_output:
        print(json.dumps(quota_payload(rows), ensure_ascii=True))
        return
    if not rows:
        print("No provider accounts configured.")
        return
    metadata = metadata or {}
    now = datetime.now(KST)
    palette = _palette()
    last_provider = None
    for row in rows:
        if row.provider != last_provider:
            if last_provider is not None:
                print()
            heading = Text(row.provider, style="bold")
            if hint := _PROVIDER_POOL_HINTS.get(row.provider):
                heading.append(f"  ({hint})", style=palette.muted)
            print(list_view.to_ansi(heading))
            last_provider = row.provider
        aliases, policies = metadata.get(row.provider, ({}, {}))
        alias = aliases.get(row.login_ref or "", "")
        policy = policies.get(row.login_ref or "", Policy())
        head = Text("  ")
        if row.active:
            head.append("* ", style=f"bold {palette.accent}")
        else:
            head.append("  ")
        if row.number:
            head.append(f"{row.number}  ", style="dim")
        if alias:
            head.append(alias, style=f"bold {palette.accent}")
            head.append(f" ({row.account})", style=palette.muted)
        else:
            head.append(row.account, style="bold" if row.active else "")
        if policy.held:
            head.append("  (held)", style=palette.muted)
        if policy.priority:
            head.append(f"  p:{policy.priority}", style=palette.muted)
        if row.plan:
            head.append(f"  · {row.plan}", style=palette.accent)
        status = quota_status(row, now)
        head.append(f"   [{status}]", style=palette.sev_warn if row.error else palette.muted)
        print(list_view.to_ansi(head))
        window_names = [w.name for w in row.windows]
        if row.reset_credits is not None:
            window_names.append("Reset credits")
        win_w = max((len(n) for n in window_names), default=12)
        for item in row.windows:
            remaining, reset = quota_cells(item, now)
            reset_part = f"   resets {reset} KST" if reset != "-" else ""
            print(f"      {item.name:<{win_w}}  {remaining:<18}{reset_part}")
        if row.reset_credits is not None:
            remaining, expiry, note = reset_credit_cells(row.reset_credits, now)
            parts = [remaining]
            if expiry != "-":
                parts.append(f"until {expiry} KST")
            if note:
                parts.append(note)
            print(f"      {'Reset credits':<{win_w}}  " + "  ·  ".join(parts))
