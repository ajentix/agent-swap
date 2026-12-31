"""Dashboard: static account overview on top, a nested action menu below.

The accounts panel is the monitor (active account full-size, others as
one-line minis); the arrow keys drive the *menu*, not the accounts. Anything
account-targeted opens a context of its own:

- ``s`` / menu "Switch account" → :class:`SwitchScreen` — every account
  full-size, Enter switches, pops back.
- ``w`` / menu "Watch accounts" / ``cswap watch`` → :class:`WatchScreen` —
  the same full cards but read-only: a live monitor. ``s`` arms selection
  (cursor appears on the active account), Enter switches and *stays
  watching*, Esc disarms.
- "Remove account" nests into a submenu listing the accounts.

No global command palette: actions live where their context is.
"""

from __future__ import annotations

import asyncio
import time
from functools import partial
from typing import TYPE_CHECKING, Callable

from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import Screen
from textual.widgets import Footer, ListView, Static

from claude_swap import external
from claude_swap.exceptions import LockError
from claude_swap.models import AccountSnapshot, AccountsSnapshot
from claude_swap.tui.modals import ChoiceModal, ConfirmModal
from claude_swap.tui.widgets import (
    AccountCard, AccountItem, AccountsPanel, ExternalHeader, ExternalItem, ExternalRow, MenuItem,
    ext_label_width, usage_rows,
)

if TYPE_CHECKING:
    from claude_swap.tui.app import CswapApp

FLASH_S = 1.5  # how long a just-refreshed row stays highlighted

# (label, action_id), plus the account a remove line was drawn from
MenuEntries = list[tuple[str, str] | tuple[str, str, AccountSnapshot]]

_BACK = ("← back", "back")


class DashboardScreen(Screen):
    BINDINGS = [
        Binding("s", "open_switch", "Switch accounts"),
        Binding("w", "app.open_watch", "Watch"),
        Binding("p", "app.open_quota", "Provider quotas"),
        Binding("escape,left", "menu_back", "Back", show=False),
        Binding("q", "app.quit", "Quit"),
        # Power shortcuts; the menu is the discoverable path.
        Binding("g", "app.open_auto", "Auto view", show=False),
        Binding("f", "app.refresh_full", "Refresh usage", show=False),
        Binding("j", "cursor_down", show=False),
        Binding("k", "cursor_up", show=False),
    ]

    app: "CswapApp"

    def __init__(self) -> None:
        super().__init__()
        # Stack of (title, entries); depth 1 = root menu.
        self._menu_stack: list[tuple[str, MenuEntries]] = []

    def compose(self) -> ComposeResult:
        yield AccountsPanel(id="accounts-panel")
        yield Static("", id="menu-title")
        yield ListView(id="menu")
        yield Footer()

    async def on_mount(self) -> None:
        self.query_one("#menu", ListView).focus()
        await self._push_menu("menu", self._root_entries())

    # -- menu plumbing --------------------------------------------------------

    def _root_entries(self) -> MenuEntries:
        # No "Refresh" entry: every view auto-refreshes, so a menu item would
        # wrongly imply the user has to. `f` stays as a hidden escape hatch.
        return [
            ("Switch account…", "switch"),
            ("Watch accounts", "watch"),
            ("Auto-switch view", "auto"),
            ("Add account…", "add-menu"),
            ("Disable / enable account…", "disable-menu"),
            ("Remove account…", "remove-menu"),
            ("Theme…", "theme-menu"),
            ("All Providers Quota", "quota"),
            ("Quit", "quit"),
        ]

    def _add_entries(self) -> MenuEntries:
        from claude_swap.providers.common import home
        from claude_swap.providers.quota import SWITCHERS

        entries: MenuEntries = [
            ("Sign in to another account…", "add-signin"),
            ("From current Claude Code login", "add-login"),
            ("From a setup-token / API key…", "add-token"),
        ]
        root = home()
        for provider, label in (("agy", "Antigravity"), ("codex", "Codex")):
            if provider in SWITCHERS and (root / provider).exists():
                entries.append((f"From current {label} login", f"provider-add:{provider}"))
        entries.append(_BACK)
        return entries

    def _saved_provider_accounts(self) -> list[tuple[str, object, object]]:
        from claude_swap.providers.codex_policy import Policy, load_policies
        from claude_swap.providers.common import ProviderError, home
        from claude_swap.providers.quota import SWITCHERS

        root = home()
        items = []
        for provider, cls in SWITCHERS.items():
            store = cls(root)
            try:
                accounts = store.saved_roster()
            except (ProviderError, OSError, ValueError):
                continue
            try:
                policies = load_policies(root, provider)
            except ProviderError:
                policies = {}
            for acc in accounts:
                items.append((provider, acc, policies.get(acc.login.identity, Policy())))
        return items

    def _remove_entries(self) -> MenuEntries:
        snap = self.app.snapshot
        entries: MenuEntries = [
            (
                f"{acc.number}  {f'{acc.alias} ({acc.email})' if acc.alias else acc.email}"
                + (f"  [{acc.display_tag}]" if self.app.tag_shown(acc) else ""),
                f"remove:{acc.number}",
                acc,
            )
            for acc in (snap.accounts if snap else ())
        ]
        for provider, acc, _ in self._saved_provider_accounts():
            name = f"{acc.alias} ({acc.label})" if acc.alias else acc.label
            entries.append((f"[{provider}] {acc.number}  {name}", f"provider-remove:{provider}:{acc.label}"))
        entries.append(_BACK)
        return entries

    def _disable_entries(self) -> MenuEntries:
        snap = self.app.snapshot
        entries: MenuEntries = []
        for acc in (snap.accounts if snap else ()):
            name = f"{acc.alias} ({acc.email})" if acc.alias else acc.email
            action = "→ enable" if acc.disabled else "→ disable"
            state = "  (disabled)" if acc.disabled else ""
            entries.append(
                (f"{acc.number}  {name}{state}   {action}", f"disable:{acc.number}")
            )
        for provider, acc, policy in self._saved_provider_accounts():
            name = f"{acc.alias} ({acc.label})" if acc.alias else acc.label
            action = "→ release" if policy.held else "→ hold"
            state = "  (held)" if policy.held else ""
            entries.append(
                (f"[{provider}] {acc.number}  {name}{state}   {action}", f"provider-disable:{provider}:{acc.label}")
            )
        entries.append(_BACK)
        return entries

    def _theme_entries(self) -> MenuEntries:
        """dark / light / auto, with the active setting marked."""
        current = self.app._theme_name
        entries: MenuEntries = [
            (f"{'●' if name == current else ' '} {name}", f"theme:{name}")
            for name in ("dark", "light", "auto")
        ]
        entries.append(_BACK)
        return entries

    async def _push_menu(self, title: str, entries: MenuEntries) -> None:
        self._menu_stack.append((title, entries))
        await self._render_menu()

    async def _pop_menu(self) -> None:
        if len(self._menu_stack) > 1:
            self._menu_stack.pop()
            await self._render_menu()

    async def _render_menu(self) -> None:
        title, entries = self._menu_stack[-1]
        crumb = " › ".join(t for t, _ in self._menu_stack)
        self.query_one("#menu-title", Static).update(crumb)
        menu = self.query_one("#menu", ListView)
        await menu.clear()
        await menu.extend(
            MenuItem(label, action_id, *row, muted=(action_id == "back"))
            for label, action_id, *row in entries
        )
        menu.index = 0

    async def on_list_view_selected(self, event: ListView.Selected) -> None:
        item = event.item
        if isinstance(item, MenuItem):
            await self._dispatch(item.action_id, item.account)

    async def _dispatch(
        self, action_id: str, account: AccountSnapshot | None = None
    ) -> None:
        app = self.app
        actions: dict[str, Callable[[], None]] = {
            "switch": self.action_open_switch,
            "watch": app.action_open_watch,
            "auto": app.action_open_auto,
            "quota": app.action_open_quota,
            "add-signin": app.action_add_signin,
            "add-login": app.action_add_current,
            "add-token": app.action_add_token,
            "quit": app.exit,
        }
        if action_id == "back":
            await self._pop_menu()
        elif action_id == "add-menu":
            await self._push_menu("add account", self._add_entries())
        elif action_id == "remove-menu":
            await self._push_menu("remove account", self._remove_entries())
        elif action_id.startswith("remove:"):
            app.confirm_remove(account)
        elif action_id.startswith("provider-add:"):
            provider = action_id.split(":", 1)[1]
            self.run_worker(
                partial(self._add_provider_blocking, provider),
                thread=True,
                group="provider-action",
                exit_on_error=False,
            )
            await self._pop_menu()
        elif action_id.startswith("provider-remove:"):
            _, provider, label = action_id.split(":", 2)
            self._confirm_provider_remove(provider, label)
        elif action_id.startswith("provider-disable:"):
            _, provider, label = action_id.split(":", 2)
            self.run_worker(
                partial(self._toggle_provider_hold_blocking, provider, label),
                thread=True,
                group="provider-action",
                exit_on_error=False,
            )
            await self._pop_menu()
        elif action_id == "theme-menu":
            await self._push_menu("theme", self._theme_entries())
        elif action_id.startswith("theme:"):
            name = action_id.split(":", 1)[1]
            app.apply_theme(name)
            app.notify(f"Theme: {name}")
            await self._pop_menu()
        elif action_id == "disable-menu":
            await self._push_menu("disable / enable", self._disable_entries())
        elif action_id.startswith("disable:"):
            number = action_id.split(":", 1)[1]
            app.do_toggle_disabled(number)
            await self._pop_menu()
        else:
            actions[action_id]()

    # -- actions ----------------------------------------------------------------

    def _confirm_provider_remove(self, provider: str, label: str) -> None:
        self.app.push_screen(
            ConfirmModal(
                f"Remove saved {provider} account ({label})?\n\n"
                "Its stored credentials, alias, and policy are deleted.",
                title=f"Remove {provider} account",
                yes_label="Remove",
            ),
            partial(self._on_provider_remove_confirm, provider, label),
        )

    def _on_provider_remove_confirm(self, provider: str, label: str, confirmed: bool | None) -> None:
        if not confirmed:
            return
        self.run_worker(
            partial(self._remove_provider_blocking, provider, label),
            thread=True,
            group="provider-action",
            exit_on_error=False,
        )

    def _add_provider_blocking(self, provider: str) -> None:
        from claude_swap.providers.common import ProviderError, home
        from claude_swap.providers.quota import SWITCHERS, invalidate_quota

        try:
            root = home()
            result = SWITCHERS[provider](root).add_account()
            invalidate_quota(provider, root)
            verb = "Saved" if result.created else "Updated"
            msg = f"{verb} {provider} account #{result.number} ({result.label})"
            ok = True
        except (ProviderError, LockError, OSError, ValueError) as exc:
            msg = str(exc) if isinstance(exc, ProviderError) else f"Could not save active {provider} login"
            ok = False
        self.app.call_from_thread(self._provider_action_done, msg, ok, False)

    def _remove_provider_blocking(self, provider: str, label: str) -> None:
        from claude_swap.providers.common import ProviderError, home
        from claude_swap.providers.quota import SWITCHERS, invalidate_quota

        try:
            root = home()
            result = SWITCHERS[provider](root).remove(label)
            invalidate_quota(provider, root)
            external.drop_account(provider, result.label)
            msg = f"Removed saved {provider} account {result.label}"
            ok = True
        except (ProviderError, LockError, OSError, ValueError) as exc:
            msg = str(exc) if isinstance(exc, ProviderError) else f"Could not remove {provider} account"
            ok = False
        self.app.call_from_thread(self._provider_action_done, msg, ok, True)

    def _toggle_provider_hold_blocking(self, provider: str, label: str) -> None:
        from claude_swap.providers.codex_policy import Policy, load_policies, set_policy
        from claude_swap.providers.common import ProviderError, home
        from claude_swap.providers.quota import SWITCHERS, invalidate_quota

        try:
            root = home()
            account = SWITCHERS[provider](root).resolve(label)
            current = load_policies(root, provider).get(account.login.identity, Policy())
            updated = set_policy(root, account.login.identity, held=not current.held, provider=provider)
            invalidate_quota(provider, root)
            verb = "Held" if updated.held else "Released"
            msg = f"{verb} {provider} account {account.label}"
            ok = True
        except (ProviderError, LockError, OSError, ValueError) as exc:
            msg = str(exc) if isinstance(exc, ProviderError) else f"Could not update {provider} policy"
            ok = False
        self.app.call_from_thread(self._provider_action_done, msg, ok, False)

    def _provider_action_done(self, message: str, ok: bool, pop_menu: bool) -> None:
        self.app.notify(message, severity="information" if ok else "error")
        if pop_menu and self.is_mounted:
            self.call_later(self._pop_menu)

    def action_open_switch(self) -> None:
        if not isinstance(self.app.screen, SwitchScreen):
            self.app.push_screen(SwitchScreen())

    async def action_menu_back(self) -> None:
        await self._pop_menu()

    def action_cursor_down(self) -> None:
        self.query_one("#menu", ListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one("#menu", ListView).action_cursor_up()


class AccountListScreen(Screen):
    """Shared machinery: a live ListView of full account cards.

    Subclasses decide what the cursor does — :class:`SwitchScreen` is
    selection-first, :class:`WatchScreen` is a monitor that can arm
    selection on demand.
    """

    app: "CswapApp"
    show_usage_status = False

    def __init__(self) -> None:
        super().__init__()
        self._numbers: list[str] = []
        self._stamps: dict[str, float | None] = {}

    def compose(self) -> ComposeResult:
        yield Static("", id="list-title")
        yield ListView(id="accounts")
        yield Footer()

    def on_mount(self) -> None:
        self.watch(self.app, "snapshot", self._on_snapshot)

    async def _on_snapshot(self, snap: AccountsSnapshot | None) -> None:
        if snap is None:
            return
        listview = self.query_one("#accounts", ListView)
        numbers = [acc.number for acc in snap.accounts]
        if numbers != self._numbers:
            first_build = not self._numbers
            previous = listview.index
            await listview.clear()
            await listview.extend(
                AccountItem(acc, show_usage_status=self.show_usage_status) for acc in snap.accounts
            )
            self._numbers = numbers
            listview.index = (
                self._index_after_build(snap, first_build, previous)
                if numbers
                else None
            )
        else:
            for item, acc in zip(listview.query(AccountItem), snap.accounts):
                item.set_account(acc)
        self._flash_updated(snap, listview)

    def _index_after_build(
        self, snap: AccountsSnapshot, first_build: bool, previous: int | None
    ) -> int | None:
        """Where the cursor lands after the list is (re)built."""
        if first_build:
            return self._active_index(snap)
        return min(previous or 0, len(snap.accounts) - 1)

    def _active_index(self, snap: AccountsSnapshot) -> int:
        return next(
            (
                i
                for i, acc in enumerate(snap.accounts)
                if acc.number == snap.active_number
            ),
            0,
        )

    def _flash_updated(self, snap: AccountsSnapshot, listview: ListView) -> None:
        """Briefly highlight rows whose stored measurement just advanced."""
        new_stamps = {acc.number: acc.usage.fetched_at for acc in snap.accounts}
        if self._stamps:
            changed = {
                num
                for num, ts in new_stamps.items()
                if ts is not None and ts != self._stamps.get(num)
            }
            for item in listview.query(AccountItem):
                if item.number in changed and not item.has_class("flash"):
                    item.add_class("flash")
                    self.set_timer(FLASH_S, partial(item.remove_class, "flash"))
        self._stamps = new_stamps

    def action_cursor_down(self) -> None:
        self.query_one("#accounts", ListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one("#accounts", ListView).action_cursor_up()


class SwitchScreen(AccountListScreen):
    """All accounts, full-size and alive: arrows pick, Enter switches."""

    BINDINGS = [
        # priority: outranks the focused ListView's own (hidden) enter binding
        # so "Switch" is visible in the footer; the action delegates right back
        # to the list cursor, so behavior is identical.
        Binding("enter", "select_highlighted", "Switch", priority=True),
        Binding("b", "app.switch_best", "Best pick"),
        Binding("escape,q,s", "back", "Back"),
        Binding("j", "cursor_down", show=False),
        Binding("k", "cursor_up", show=False),
    ]

    def on_mount(self) -> None:
        self.query_one("#list-title", Static).update("switch to which account?")
        self.query_one("#accounts", ListView).focus()
        super().on_mount()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        item = event.item
        if isinstance(item, AccountItem):
            self.app.do_switch(item.number)
            self.app.pop_screen()

    def action_select_highlighted(self) -> None:
        listview = self.query_one("#accounts", ListView)
        if listview.display:
            listview.action_select_cursor()

    def action_back(self) -> None:
        self.app.pop_screen()


CLAUDE_HEADER = ("header", "claude")
# The line `cswap auto` and `cswap agy auto` switch at by default; a window used
# this far is named in the selection title while its account is highlighted.
NEAR_LIMIT_PCT = 90.0


def agy_sessions_note(sessions: list[tuple[str | None, float]]) -> str:
    """'6 agy running: 1 on b@x, 5 from before cswap's record (oldest Nov 28 22:12)'."""
    if not sessions:
        return ""
    counts: dict[str | None, int] = {}
    for label, _started in sessions:
        counts[label] = counts.get(label, 0) + 1
    parts = [f"{n} on {label}" for label, n in counts.items() if label]
    if None in counts:
        oldest = min(started for label, started in sessions if label is None)
        parts.append(f"{counts[None]} from before cswap's record (oldest {time.strftime('%b %d %H:%M', time.localtime(oldest))})")
    return f"{len(sessions)} agy running: " + ", ".join(parts)


def near_limit(windows: list[tuple[str, float | None]]) -> str:
    """'Claude 5h 100%, Gemini 7d 99%' for the windows at or past NEAR_LIMIT_PCT."""
    return ", ".join(f"{name} {pct:.0f}%" for name, pct in windows
                     if pct is not None and pct >= NEAR_LIMIT_PCT)


class WatchScreen(AccountListScreen):
    """Live monitor of every account, full detail, hands-off by default.

    ``s`` arms selection (cursor appears on the active account); Enter then
    switches and stays here — you keep watching on the new account. Tab and
    Shift+Tab move to the next or previous product (Claude Code, Antigravity,
    Codex, ...), and the title names the highlighted account's windows near
    their limit. Esc disarms selection first, then leaves the screen.
    """

    show_usage_status = True
    _WATCH_TITLE = "watching all accounts"
    _SELECT_TITLE = "switch to which account? · enter confirm · esc cancel"
    _SELECT_TITLE_PRODUCTS = "switch to which account? · tab next product · enter confirm · esc cancel"

    BINDINGS = [
        Binding("s", "toggle_select", "Switch"),
        Binding("enter", "select_highlighted", "Confirm", priority=True),
        Binding("d", "toggle_selected_hold", "Hold/Disable"),
        Binding("x", "remove_selected", "Remove"),
        Binding("tab", "next_product", "Next product", show=False, priority=True),
        Binding("shift+tab", "previous_product", "Previous product", show=False, priority=True),
        Binding("f", "refresh_all", "Refresh", show=False),
        Binding("escape,q", "back", "Back"),
        Binding("down,j", "nav_down", show=False),
        Binding("up,k", "nav_up", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._selecting = False
        self._claude_credits: dict[str, dict] = {}  # email -> reset credits (claude_resets)
        # External sources (external.toml): accounts listed after the Claude ones.
        self._sources = {s.name: s for s in external.load_sources()}
        self._external: dict[str, list[external.ExternalAccount]] = {}
        self._fetching: set[str] = set()
        self._list_lock = asyncio.Lock()
        self._agy_note = ""
        self._codex_reading: float | None = None
        self._resets_seen = time.time()  # reset attempts after this are shown once

    def on_mount(self) -> None:
        self.watch(self.app, "refresh_status", self._on_refresh_status)
        self.query_one("#list-title", Static).update(self._title_text())
        super().on_mount()
        self._claude_credits_tick()
        self.set_interval(1800.0, self._claude_credits_tick)
        if self._sources:
            # Paint the stored rows at once; runs happen in the background when due.
            self._external = {name: external.stored(src) for name, src in self._sources.items()}
            self.call_later(self._sync_external)
            self._external_tick()
            self.set_interval(5.0, self._external_tick)
            if "agy" in self._sources:
                self.set_interval(5.0, self._hold_agy_pin)

    # -- Claude reset credits (claude_resets) --------------------------------------

    def _claude_credits_tick(self) -> None:
        self.run_worker(self._claude_credits_blocking, thread=True, group="claude-credits",
                        exclusive=True, exit_on_error=False)

    def _claude_credits_blocking(self) -> None:
        from dataclasses import asdict

        from claude_swap.providers import claude_resets

        try:
            accounts = [(email, creds) for _n, email, _, _, _a, creds, *_ in self.app.switcher._build_accounts_info()]
        except Exception:
            return
        claude_resets.refresh_due(accounts)
        credits = {}
        for email, _creds in accounts:
            cached = claude_resets.cached_raw(email)
            if cached is not None:
                credits[email] = cached
        self.app.call_from_thread(self._claude_credits_loaded, credits)

    def _claude_credits_loaded(self, credits: dict[str, dict]) -> None:
        self._claude_credits = credits
        for item in self.query_one("#accounts", ListView).query(AccountItem):
            item.set_reset_credits(credits.get(item.email))

    # -- external sources --------------------------------------------------------

    def _external_tick(self, force: bool = False) -> None:
        for name, source in self._sources.items():
            if name in self._fetching:
                continue
            self._fetching.add(name)
            self.run_worker(partial(self._fetch_external, source, force), thread=True,
                            group=f"external-{name}", exit_on_error=False)

    def _hold_agy_pin(self) -> None:
        self.run_worker(self._hold_agy_pin_blocking, thread=True, group="agy-pin",
                        exclusive=True, exit_on_error=False)

    def _hold_agy_pin_blocking(self) -> None:
        from claude_swap.providers.agy import AgyAccounts
        from claude_swap.providers.common import home

        store = AgyAccounts(home())
        try:
            message = store.hold_pin()
            note = agy_sessions_note(store.sessions())
        except (OSError, LockError, ValueError):
            return
        if message:
            self.app.call_from_thread(self._agy_pin_restored, message)
        self.app.call_from_thread(self._set_agy_note, note)

    def _set_agy_note(self, note: str) -> None:
        self._agy_note = note
        for header in self.query_one("#accounts", ListView).query(ExternalHeader):
            if header.key == ("header", "agy"):
                header.set_note(note)

    def _agy_pin_restored(self, message: str) -> None:
        self.app.notify(message, title="agy switch kept", severity="warning", timeout=15)
        self._external_tick(force=True)

    def _fetch_external(self, source: external.Source, force: bool) -> None:
        # Serves the shared store while it is fresh (another screen may have just
        # run the command); runs the command only when the entry is due.
        rows = external.fetch(source, force=force)
        self.app.call_from_thread(self._external_loaded, source.name, rows)

    async def _external_loaded(self, name: str, rows: list[external.ExternalAccount]) -> None:
        self._fetching.discard(name)
        self._external[name] = rows
        await self._sync_external()
        reading = max((acc.fetched_at for acc in rows if acc.fetched_at), default=None)
        if name == "codex" and reading and reading != self._codex_reading:
            # A new Codex reading, not the stored one redrawn every few seconds.
            self._codex_reading = reading
            self.run_worker(self._codex_autoreset_blocking, thread=True, group="codex-autoreset",
                            exclusive=True, exit_on_error=False)

    def _codex_autoreset_blocking(self) -> None:
        from claude_swap.providers import codex_autoreset
        from claude_swap.providers.common import ProviderError

        try:
            codex_autoreset.check()
        except (ProviderError, LockError, OSError, ValueError):
            pass
        entries = codex_autoreset.news(self._resets_seen)
        if entries:
            self._resets_seen = max(entry["at"] for entry in entries)
            self.app.call_from_thread(self._codex_resets_shown, entries)

    def _codex_resets_shown(self, entries: list[dict]) -> None:
        from claude_swap.providers import codex_autoreset

        for entry in entries:
            done = entry.get("outcome") == "reset"
            self.app.notify(codex_autoreset.describe(entry), title="Codex reset credit",
                            severity="information" if done else "warning", timeout=30)
        if any(entry.get("outcome") == "reset" for entry in entries):
            self._external_tick(force=True)

    async def _sync_claude_header(self, listview: ListView, shown: bool) -> None:
        """With other products listed, the Claude accounts get a section title too."""
        first = listview.children[0] if listview.children else None
        has = isinstance(first, ExternalHeader) and first.key == CLAUDE_HEADER
        if shown and not has and listview.query(AccountItem):
            index = listview.index
            await listview.insert(0, [ExternalHeader(CLAUDE_HEADER[1], "Claude Code")])
            if index is not None:
                listview.index = index + 1
        elif has and not shown:
            await first.remove()

    def _claude_offset(self) -> int:
        listview = self.query_one("#accounts", ListView)
        first = listview.children[0] if listview.children else None
        return 1 if isinstance(first, ExternalHeader) and first.key == CLAUDE_HEADER else 0

    def _active_index(self, snap: AccountsSnapshot) -> int:
        return super()._active_index(snap) + self._claude_offset()

    def _selection_key(self, listview: ListView) -> tuple | None:
        item = listview.highlighted_child
        if isinstance(item, AccountItem):
            return ("claude", item.number, item.email, item.org_uuid)
        if isinstance(item, ExternalItem):
            return ("external", *item.key)
        return None

    def _restore_selection(self, listview: ListView, selected: tuple | None) -> None:
        if not self._selecting or selected is None:
            return
        for i, item in enumerate(listview.children):
            if isinstance(item, AccountItem):
                key = ("claude", item.number, item.email, item.org_uuid)
            elif isinstance(item, ExternalItem):
                key = ("external", *item.key)
            else:
                continue
            if key == selected:
                listview.index = i
                return
        self._set_selecting(False)

    async def _sync_external(self, selected: tuple | None = None) -> None:
        async with self._list_lock:
            listview = self.query_one("#accounts", ListView)
            selected = selected or self._selection_key(listview)
            # A merge source's account with a Claude account's email goes on that
            # card; the rest get their own section after the Claude accounts.
            emails = {i.email for i in listview.query(AccountItem)}
            merged: dict[str, list] = {}
            wanted: list = []  # ("header", name, title) or an account
            for name, source in self._sources.items():
                rest = []
                for acc in self._external.get(name, []):
                    if source.merge and acc.account in emails:
                        merged.setdefault(acc.account, []).append((source.label, acc))
                    else:
                        rest.append(acc)
                if rest:
                    if not source.merge:  # merged sources' own accounts read as more account cards
                        wanted.append(("header", name, source.title))
                    wanted.extend(rest)
            for item in listview.query(AccountItem):
                item.set_extras(merged.get(item.email, []))
                item.set_reset_credits(self._claude_credits.get(item.email))
            # One label column for the whole screen: Claude rows read "Claude 7d"
            # beside "agy Gemini", and every bar, % and reset lines up.
            prefix = "Claude " if any(self._external.values()) else ""
            labels = [prefix + label for item in listview.query(AccountItem) for label in item.row_labels()]
            for name, source in self._sources.items():
                for acc in self._external.get(name, []):
                    labels.append("x" * ext_label_width(acc, source.label))
            label_w = max(map(len, labels), default=0) or None
            self._grid = (prefix, label_w)
            for item in listview.query(AccountItem):
                item.set_grid(prefix, label_w)
            keys = [w[:2] if isinstance(w, tuple) else w.key for w in wanted]
            items = [i for i in listview.query(ExternalRow) if i.key != CLAUDE_HEADER]
            await self._sync_claude_header(listview, bool(wanted))
            if [i.key for i in items] == keys:
                for item, w in zip(items, wanted):
                    if isinstance(item, ExternalItem):
                        item.set_account(w)
                        item.set_grid(label_w)
                self._restore_selection(listview, selected)
                return
            for item in items:
                await item.remove()
            rows = []
            for w in wanted:
                if isinstance(w, tuple):
                    rows.append(ExternalHeader(w[1], w[2]))
                    continue
                rows.append(ExternalItem(w, prefix=self._sources[w.source].label))
            await listview.extend(rows)
            for row in rows:
                if isinstance(row, ExternalItem):
                    row.set_grid(label_w)
                elif isinstance(row, ExternalHeader) and row.key == ("header", "agy"):
                    row.set_note(self._agy_note)
            self._restore_selection(listview, selected)

    async def _on_snapshot(self, snap: AccountsSnapshot | None) -> None:
        async with self._list_lock:
            selected = self._selection_key(self.query_one("#accounts", ListView))
            await super()._on_snapshot(snap)
        await self._sync_external(selected)

    def _choose_switch(self, number: str, email: str, extras: list) -> None:
        """One email on Claude and another source: ask which to switch."""
        choices = [("claude", "Claude Code")]
        choices += [(f"external-{i}", prefix or acc.source) for i, (prefix, acc) in enumerate(extras)]
        choices.append(("all", "Both" if len(extras) == 1 else "All"))

        def chosen(choice: str | None) -> None:
            if choice in ("claude", "all"):
                self.app.do_switch(number)
            for i, (_prefix, acc) in enumerate(extras):
                if choice in (f"external-{i}", "all"):
                    self._switch_external(acc)

        self.app.push_screen(ChoiceModal(f"Switch {email} on:", choices, title="Switch"), chosen)

    def _switch_external(self, acc: external.ExternalAccount) -> None:
        source = self._sources.get(acc.source)
        if source is None or not acc.switchable:
            self.app.notify(f"{acc.source} is view-only", severity="warning")
            return
        self.app.notify(f"Switching {acc.source} to {acc.account}…", title="Switch")
        self.run_worker(partial(self._switch_external_blocking, source, acc.account),
                        thread=True, group=f"external-switch-{source.name}", exit_on_error=False)

    def _switch_external_blocking(self, source: external.Source, account: str) -> None:
        ok, message = external.switch(source, account)
        if ok:
            try:
                external.mark_active(source, account)
            except (OSError, LockError):
                message += ". Watch cache could not be updated"
        self.app.call_from_thread(self._external_switched, source, ok, message)

    def _external_switched(self, source: external.Source, ok: bool, message: str) -> None:
        self.app.notify(message, title=f"{source.name} switch", severity="information" if ok else "error")
        if ok:
            self._external[source.name] = external.stored(source)
            self.call_later(self._sync_external)

    def action_refresh_all(self) -> None:
        self.app.action_refresh_full()
        self._external_tick(force=True)

    def _title_text(self) -> str:
        if self._selecting:
            return self._select_title()
        status = self.app.refresh_status
        return f"{self._WATCH_TITLE} · {status}" if status else self._WATCH_TITLE

    def _on_refresh_status(self, status: str) -> None:
        if not self._selecting:
            self.query_one("#list-title", Static).update(self._title_text())

    def _select_title(self) -> str:
        listview = self.query_one("#accounts", ListView)
        products = any(isinstance(item, ExternalHeader) for item in listview.children)
        title = self._SELECT_TITLE_PRODUCTS if products else self._SELECT_TITLE
        item = listview.highlighted_child
        if isinstance(item, AccountItem):
            card = item.query_one(AccountCard)
            usage = card._acc.usage
            prefix = "Claude " if products else ""
            note = near_limit([(prefix + label, pct) for label, pct, *_ in
                               usage_rows(usage.last_good, time.time(), usage.fetched_at)])
            name = item.email
        elif isinstance(item, ExternalItem):
            note = near_limit([(w.name, w.used_pct) for w in item.acc.windows])
            name = item.acc.account
        else:
            note = ""
        return f"{title} · {name}: {note}" if note else title

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if self._selecting:
            self.query_one("#list-title", Static).update(self._select_title())

    def _move_to_product(self, step: int) -> None:
        """Highlight the first account of the next (+1) or previous (-1) product."""
        listview = self.query_one("#accounts", ListView)
        children = list(listview.children)
        starts = [i + 1 for i, item in enumerate(children[:-1])  # each product's first account
                  if isinstance(item, ExternalHeader) and isinstance(children[i + 1], (AccountItem, ExternalItem))]
        if not starts:
            return
        current = listview.index or 0
        if step > 0:
            listview.index = next((s for s in starts if s > current), starts[0])
        else:
            listview.index = max((s for s in starts if s < current), default=starts[-1])

    def action_next_product(self) -> None:
        self._move_to_product(1)

    def action_previous_product(self) -> None:
        self._move_to_product(-1)

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action in (
            "select_highlighted",
            "next_product",
            "previous_product",
            "toggle_selected_hold",
            "remove_selected",
        ) and not self._selecting:
            return False
        return True

    def action_toggle_selected_hold(self) -> None:
        if not self._selecting:
            return
        item = self.query_one("#accounts", ListView).highlighted_child
        if isinstance(item, AccountItem):
            self.app.do_toggle_disabled(item.number)
            self._set_selecting(False)
            return
        if isinstance(item, ExternalItem):
            source = self._sources.get(item.acc.source)
            if source is None or not any(p in ("agy", "codex") for p in source.providers):
                self.app.notify(f"{item.acc.source} does not support hold/disable", severity="warning")
                return
            provider = next(p for p in source.providers if p in ("agy", "codex"))
            self.run_worker(
                partial(self._toggle_external_hold_blocking, source, provider, item.acc.account),
                thread=True,
                group=f"external-policy-{provider}",
                exit_on_error=False,
            )
            self._set_selecting(False)

    def _toggle_external_hold_blocking(self, source: external.Source, provider: str, account: str) -> None:
        from claude_swap.providers.codex_policy import Policy, load_policies, set_policy
        from claude_swap.providers.common import ProviderError, home
        from claude_swap.providers.quota import SWITCHERS, invalidate_quota

        try:
            root = home()
            resolved = SWITCHERS[provider](root).resolve(account)
            current = load_policies(root, provider).get(resolved.login.identity, Policy())
            updated = set_policy(root, resolved.login.identity, held=not current.held, provider=provider)
            invalidate_quota(provider, root)
            verb = "Held" if updated.held else "Released"
            ok, msg = True, f"{verb} {provider} account {resolved.label}"
        except (ProviderError, LockError, OSError, ValueError) as exc:
            ok, msg = False, str(exc) if isinstance(exc, ProviderError) else f"Could not update {provider} policy"
        self.app.call_from_thread(self._external_mutated, source, ok, msg, True)

    def action_remove_selected(self) -> None:
        if not self._selecting:
            return
        item = self.query_one("#accounts", ListView).highlighted_child
        if isinstance(item, AccountItem):
            self.app.confirm_remove(item.query_one(AccountCard)._acc)
            self._set_selecting(False)
            return
        if isinstance(item, ExternalItem):
            source = self._sources.get(item.acc.source)
            if source is None or not any(p in ("agy", "codex") for p in source.providers):
                self.app.notify(f"{item.acc.source} does not support removal", severity="warning")
                return
            provider = next(p for p in source.providers if p in ("agy", "codex"))
            self.app.push_screen(
                ConfirmModal(
                    f"Remove saved {provider} account ({item.acc.account})?\n\n"
                    "Its stored credentials, alias, and policy are deleted.",
                    title=f"Remove {provider} account",
                    yes_label="Remove",
                ),
                partial(self._on_external_remove_confirm, source, provider, item.acc.account),
            )
            self._set_selecting(False)

    def _on_external_remove_confirm(
        self, source: external.Source, provider: str, account: str, confirmed: bool | None
    ) -> None:
        if not confirmed:
            return
        self.run_worker(
            partial(self._remove_external_blocking, source, provider, account),
            thread=True,
            group=f"external-remove-{provider}",
            exit_on_error=False,
        )

    def _remove_external_blocking(self, source: external.Source, provider: str, account: str) -> None:
        from claude_swap.providers.common import ProviderError, home
        from claude_swap.providers.quota import SWITCHERS, invalidate_quota

        try:
            root = home()
            result = SWITCHERS[provider](root).remove(account)
            invalidate_quota(provider, root)
            external.drop_account(source.name, result.label)
            ok, msg = True, f"Removed saved {provider} account {result.label}"
        except (ProviderError, LockError, OSError, ValueError) as exc:
            ok, msg = False, str(exc) if isinstance(exc, ProviderError) else f"Could not remove {provider} account"
        self.app.call_from_thread(self._external_mutated, source, ok, msg, False)

    def _external_mutated(self, source: external.Source, ok: bool, message: str, force_fetch: bool) -> None:
        self.app.notify(message, severity="information" if ok else "error")
        if ok:
            self._external[source.name] = external.stored(source)
            self.call_later(self._sync_external)
            if force_fetch:
                self._external_tick(force=True)

    def _index_after_build(
        self, snap: AccountsSnapshot, first_build: bool, previous: int | None
    ) -> int | None:
        if not self._selecting:
            return None  # monitor mode: no cursor at all
        return super()._index_after_build(snap, first_build, previous)

    def _set_selecting(self, on: bool) -> None:
        self._selecting = on
        listview = self.query_one("#accounts", ListView)
        title = self.query_one("#list-title", Static)
        if on:
            snap = self.app.snapshot
            if snap is not None and snap.accounts:
                listview.index = self._active_index(snap)
            listview.focus()
            title.update(self._select_title())
        else:
            listview.index = None
            self.set_focus(None)
            title.update(self._title_text())
        self.refresh_bindings()

    def action_toggle_select(self) -> None:
        self._set_selecting(not self._selecting)

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if not self._selecting:
            return  # e.g. a stray click while just watching
        item = event.item
        if isinstance(item, AccountItem):
            extras = [(p, acc) for p, acc in item.extras if acc.switchable]
            if extras:
                self._choose_switch(item.number, item.email, extras)
            else:
                self.app.do_switch(item.number)
            self._set_selecting(False)  # stay here, keep watching
        elif isinstance(item, ExternalItem):
            self._switch_external(item.acc)
            self._set_selecting(False)

    def action_select_highlighted(self) -> None:
        if self._selecting:
            self.query_one("#accounts", ListView).action_select_cursor()

    def action_back(self) -> None:
        if self._selecting:
            self._set_selecting(False)
        else:
            self.app.pop_screen()

    def action_nav_down(self) -> None:
        listview = self.query_one("#accounts", ListView)
        if self._selecting:
            listview.action_cursor_down()
        else:
            listview.scroll_down(animate=False)

    def action_nav_up(self) -> None:
        listview = self.query_one("#accounts", ListView)
        if self._selecting:
            listview.action_cursor_up()
        else:
            listview.scroll_up(animate=False)
