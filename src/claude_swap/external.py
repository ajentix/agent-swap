from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import time
import tomllib
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from claude_swap.exceptions import LockError
from claude_swap.fsutil import atomic_write_text, read_text_with_retry
from claude_swap.locking import FileLock
from claude_swap.paths import get_backup_root

CONFIG_NAME = "external.toml"
STORE_NAME = "external_store.json"
PLANS_NAME = "external_plans.json"
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


@dataclass(frozen=True)
class ExternalWindow:
    name: str
    used_pct: float | None
    resets_at: str | None = None
    note: str = ""
    resets: str | None = None


@dataclass(frozen=True)
class ExternalAccount:
    source: str
    account: str
    active: bool = False
    plan: str | None = None
    note: str = ""
    error: str = ""
    windows: tuple[ExternalWindow, ...] = ()
    switchable: bool = False
    fetched_at: float | None = None
    product: str = ""
    reset_credits: dict | None = None
    number: str = ""
    alias: str = ""
    held: bool = False
    priority: int = 0
    threshold: float | None = None

    @property
    def key(self) -> tuple[str, str]:
        return self.source, self.account


@dataclass(frozen=True)
class Source:
    name: str
    list_cmd: tuple[str, ...] = ()
    title: str = ""
    label: str = ""
    merge: bool = False
    switch_cmd: tuple[str, ...] = ()
    every: float = 120.0
    timeout: float = 120.0
    providers: tuple[str, ...] = ()


BUILTIN = (
    Source("agy", title="Antigravity (5h/7d)", every=300, timeout=240, providers=("agy",)),
    Source(
        "google-ai-ultra",
        title="Google AI Ultra (omp · 3rd-party monthly)",
        label="Ultra",
        every=120,
        providers=("google-ai-ultra",),
    ),
    Source("codex", title="Codex", label="Codex", providers=("codex",)),
    Source("plans", title="Coding plans", providers=("kimi-coding", "zai-glm", "opencode-go")),
)
PRODUCT = {"kimi-coding": "Kimi", "zai-glm": "GLM", "opencode-go": "OpenCode"}


def config_path() -> Path:
    return get_backup_root() / CONFIG_NAME


def load_sources(path: Path | None = None) -> list[Source]:
    try:
        with (path or config_path()).open("rb") as stream:
            raw = tomllib.load(stream)
    except (OSError, ValueError):
        raw = {}
    sources = {s.name: s for s in BUILTIN}
    entries = raw.get("source")
    for entry in entries if isinstance(entries, list) else ():
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            continue
        name = entry["name"]
        if entry.get("enabled") is False:
            sources.pop(name, None)
            continue
        base = sources.get(name) or Source(name)
        cmd, switch = entry.get("list"), entry.get("switch")
        if _is_cmd(cmd):
            base = replace(
                base,
                list_cmd=tuple(cmd),
                providers=(),
                switch_cmd=tuple(switch) if _is_cmd(switch) else (),
            )
        elif not base.providers:
            continue
        sources[name] = replace(
            base,
            title=str(entry.get("title") or base.title or name),
            label=str(entry.get("label", base.label) or ""),
            merge=bool(entry.get("merge", base.merge)),
            every=_positive(entry.get("every"), base.every),
            timeout=_positive(entry.get("timeout"), base.timeout),
        )
    return list(sources.values())


def _is_cmd(value: object) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(x, str) for x in value)


def _run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=timeout,
        creationflags=_NO_WINDOW,
    )


def _positive(value: object, default: float) -> float:
    try:
        if type(value) in (int, float) and math.isfinite(value) and value > 0:
            return float(value)
    except OverflowError:
        pass
    return default


def _percent(value: object) -> float | None:
    try:
        if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 100:
            return float(value)
    except OverflowError:
        pass
    return None


def _parse(source: Source, rows: list, fetched_at: float | None) -> list[ExternalAccount]:
    by_hand = plan_overrides().get(source.name, {})
    accounts = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("account"), str):
            continue
        raw_windows = row.get("windows")
        windows = tuple(
            ExternalWindow(
                name=str(w.get("name", "")),
                used_pct=_percent(w.get("used_pct")),
                resets_at=_iso(w.get("resets_at")),
                note=str(w.get("note") or ""),
                resets=str(w["resets"]) if w.get("resets") else None,
            )
            for w in (raw_windows if isinstance(raw_windows, list) else ())
            if isinstance(w, dict)
        )
        raw_priority = row.get("priority", 0)
        priority = raw_priority if type(raw_priority) is int else 0
        raw_threshold = row.get("threshold")
        threshold = (
            float(raw_threshold)
            if type(raw_threshold) in (int, float) and math.isfinite(raw_threshold)
            else None
        )
        accounts.append(
            ExternalAccount(
                source=source.name,
                account=row["account"],
                active=bool(row.get("active")),
                plan=by_hand.get(row["account"]) or by_hand.get("*") or (str(row["plan"]) if row.get("plan") else None),
                note=str(row.get("note") or ""),
                error=str(row.get("error") or ""),
                windows=windows,
                switchable=(bool(source.switch_cmd) or (bool(source.providers) and row.get("switchable") is True))
                and row["account"] != "-",
                product=str(row.get("product") or ""),
                reset_credits=_credits(row.get("reset_credits")),
                fetched_at=(_positive(row.get("fetched_at"), 0) or None)
                if source.providers or "fetched_at" in row
                else fetched_at,
                number=str(row.get("number") or ""),
                alias=str(row.get("alias") or ""),
                held=bool(row.get("held")),
                priority=priority,
                threshold=threshold,
            )
        )
    return accounts


def store_path() -> Path:
    return get_backup_root() / STORE_NAME


def _read_store() -> dict:
    try:
        data = json.loads(read_text_with_retry(store_path()))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _store_lock() -> FileLock:
    return FileLock(store_path().with_suffix(".lock"))


def _entry(data: dict, name: str) -> dict:
    item = data.get(name)
    return item if isinstance(item, dict) else {}


def _source_entry(data: dict, source: Source) -> dict:
    entry = _entry(data, source.name)
    if source.providers == ("google-ai-ultra",):
        from .providers.google_ultra import CACHE_VERSION

        if entry.get("version") != CACHE_VERSION:
            return {"version": CACHE_VERSION}
    return entry if entry.get("source_key") == _source_key(source) else {}


def _source_key(source: Source) -> str | None:
    if source.providers:
        return None
    return hashlib.sha256(json.dumps((source.list_cmd, source.switch_cmd)).encode()).hexdigest()


def _write_store(data: dict, name: str, entry: dict) -> None:
    data[name] = entry
    atomic_write_text(store_path(), json.dumps(data, ensure_ascii=False))


def invalidate_source(name: str) -> None:
    path = store_path()
    if not path.exists():
        return
    try:
        with _store_lock():
            data = _read_store()
            entry = _entry(data, name)
            if not entry:
                return
            entry.update(at=0, attempted_at=0, claim=None, claimed_at=0)
            _write_store(data, name, entry)
    except (OSError, LockError, ValueError):
        pass


def drop_account(name: str, account: str) -> None:
    path = store_path()
    if not path.exists():
        return
    try:
        with _store_lock():
            data = _read_store()
            entry = _entry(data, name)
            if not entry:
                return
            rows = entry.get("rows")
            if isinstance(rows, list):
                entry["rows"] = [r for r in rows if not (isinstance(r, dict) and r.get("account") == account)]
            entry.update(at=0, attempted_at=0, claim=None, claimed_at=0)
            _write_store(data, name, entry)
    except (OSError, LockError, ValueError):
        pass


def stored(source: Source) -> list[ExternalAccount]:
    entry = _source_entry(_read_store(), source)
    rows = entry.get("rows")
    accounts = _parse(source, rows, _positive(entry.get("at"), 0) or None) if isinstance(rows, list) else []
    error = entry.get("error")
    if isinstance(error, str) and error:
        return [replace(account, error=error) for account in accounts] if accounts else [
            ExternalAccount(source.name, "-", error=error),
        ]
    return accounts


def due(source: Source, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    entry = _source_entry(_read_store(), source)
    return not any(_recent(entry, field, source.every, now) for field in ("attempted_at", "at")) and not _claimed(entry, source, now)


def _recent(entry: dict, field: str, seconds: float, now: float) -> bool:
    stamp = _positive(entry.get(field), 0)
    return bool(stamp and 0 <= now - stamp < seconds)


def _claimed(entry: dict, source: Source, now: float) -> bool:
    return _recent(entry, "claimed_at", source.timeout + 5, now)


def _claim(source: Source, force: bool) -> str | None:
    with _store_lock():
        data = _read_store()
        entry = _source_entry(data, source)
        now = time.time()
        if _claimed(entry, source, now):
            return None
        if not force and (
            _recent(entry, "attempted_at", source.every, now)
            or _recent(entry, "at", source.every, now)
        ):
            return None
        claim = uuid4().hex
        _write_store(
            data,
            source.name,
            {**entry, "claim": claim, "claimed_at": now, "source_key": _source_key(source)},
        )
        return claim


def _finish(source: Source, claim: str, rows: list, error: str) -> None:
    with _store_lock():
        data = _read_store()
        entry = _source_entry(data, source)
        if entry.get("claim") != claim:
            return
        now = time.time()
        if not error:
            entry.update(at=now, rows=_keep_last_windows(entry.get("rows"), rows, entry.get("at")))
        entry.update(attempted_at=now, claimed_at=0, claim=None, error=error)
        _write_store(data, source.name, entry)


def _credits(value: object) -> dict | None:
    if not isinstance(value, dict) or type(value.get("available")) is not int or value["available"] < 0:
        return None
    expiry = value.get("next_expiry")
    credits = {"available": value["available"], "next_expiry": expiry if isinstance(expiry, str) else None}
    scopes = value.get("by_scope")
    if isinstance(scopes, dict):
        counts = {
            name: scopes[name]
            for name in ("5h", "7d")
            if type(scopes.get(name)) is int and scopes[name] >= 0
        }
        if counts:
            credits["by_scope"] = counts
    if value.get("eligible") is False:
        credits["eligible"] = False
    kinds = [
        {
            "kind": str(k["kind"]),
            "count": k["count"],
            "expires": k.get("expires") if isinstance(k.get("expires"), str) else None,
        }
        for k in value.get("kinds") or []
        if isinstance(k, dict) and k.get("kind") and type(k.get("count")) is int and k["count"] >= 0
    ]
    if kinds:
        credits["kinds"] = kinds
    return credits


def _keep_last_windows(previous: object, rows: list, previous_at: float | None = None) -> list:
    last = {r.get("account"): r for r in previous if isinstance(r, dict)} if isinstance(previous, list) else {}
    kept = []
    for row in rows:
        old = last.get(row.get("account")) if isinstance(row, dict) else None
        signed_out = isinstance(row, dict) and str(row.get("error") or "").startswith("re-login needed")
        if (
            isinstance(row, dict)
            and not row.get("windows")
            and isinstance(old, dict)
            and old.get("windows")
            and not signed_out
        ):
            row = {
                **row,
                "windows": old["windows"],
                "fetched_at": old.get("fetched_at", previous_at),
                "plan": row.get("plan") or old.get("plan"),
                "error": f"{row.get('error') or 'not read'}; showing the last reading",
            }
        kept.append(row)
    return kept


def fetch(source: Source, *, force: bool = False) -> list[ExternalAccount]:
    try:
        claim = _claim(source, force)
    except (OSError, LockError):
        return [ExternalAccount(source.name, "-", error="Could not access the Watch cache")]
    if claim is None:
        return stored(source)
    error = ""
    rows = []
    try:
        if source.providers:
            rows = _builtin_rows(source, force)
        else:
            proc = _run(list(source.list_cmd), source.timeout)
            if proc.returncode != 0:
                error = f"list command exited with status {proc.returncode}"
            else:
                rows = json.loads(proc.stdout)
                if not isinstance(rows, list) or not _parse(source, rows, None):
                    error = "list output has no accounts"
    except subprocess.TimeoutExpired:
        error = "list command timed out"
    except (OSError, subprocess.SubprocessError):
        error = "Could not run the list command"
    except ValueError:
        error = "list output is not JSON"
    except Exception as exc:
        error = f"{source.name} lookup failed: {type(exc).__name__}"
    try:
        _finish(source, claim, rows, error)
    except (OSError, LockError):
        return [ExternalAccount(source.name, "-", error="Could not save the Watch cache")]
    return stored(source)


def mark_active(source: Source, account: str) -> None:
    with _store_lock():
        data = _read_store()
        entry = _source_entry(data, source)
        if not entry:
            return
        for row in entry.get("rows", []):
            if isinstance(row, dict):
                row["active"] = row.get("account") == account
        entry.update(claim=None, claimed_at=0)
        _write_store(data, source.name, entry)


def switch(source: Source, account: str) -> tuple[bool, str]:
    if source.providers:
        return _builtin_switch(source, account)
    if not source.switch_cmd:
        return False, f"{source.name} is view-only"
    cmd = [part.replace("{account}", account) for part in source.switch_cmd]
    try:
        proc = _run(cmd, source.timeout)
    except subprocess.TimeoutExpired:
        return False, "Switch command timed out"
    except (OSError, subprocess.SubprocessError):
        return False, "Could not run the switch command"
    if proc.returncode != 0:
        return False, f"switch command exited with status {proc.returncode}"
    return True, f"switched {source.name} to {account}"


def _iso(value: object) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            moment = datetime.fromtimestamp(value / 1000 if value >= 1e11 else value, timezone.utc)
        else:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OverflowError, OSError):
        return None


def _window_order(w) -> tuple:
    family, _, period = w.name.replace("Claude and GPT", "Claude").rpartition(" ")
    unit = {"m": 60, "h": 3600, "d": 86400}.get(period[-1:], 0)
    try:
        seconds = float(period[:-1]) * unit if unit else float("inf")
    except ValueError:
        seconds = float("inf")
    return (family != "Claude", family, seconds, w.name)


def _provider_metadata(provider: str) -> tuple[dict[str, str], dict]:
    from claude_swap.providers.account_meta import load_meta
    from claude_swap.providers.codex_policy import load_policies
    from claude_swap.providers.common import ProviderError, home

    root = home()
    try:
        aliases = load_meta(root / provider).aliases
    except ProviderError:
        aliases = {}
    try:
        policies = load_policies(root, provider)
    except ProviderError:
        policies = {}
    return aliases, policies


def _builtin_rows(source: Source, force: bool) -> list[dict]:
    from claude_swap.providers.codex_policy import Policy
    from claude_swap.providers.common import used_percent
    from claude_swap.providers.quota import SWITCHERS, collect_quota

    meta_cache: dict[str, tuple[dict[str, str], dict]] = {}
    rows = []
    for row in collect_quota(source.providers, refresh=force):
        if row.status == "unconfigured":
            continue
        account = row.account
        if row.provider in PRODUCT:
            account = (
                row.provider
                if account in ("-", "default", "CodexBar", "OpenCode", "Kimi CLI", "omp")
                else f"{row.provider} {account}"
            )
        product = PRODUCT.get(row.provider, "")
        note = row.note or ""
        credits = row.reset_credits
        error = row.error or ""
        if row.retry_at and row.retry_at > time.time():
            retry = datetime.fromtimestamp(row.retry_at, timezone.utc).astimezone()
            error = f"{error} / Retry {retry:%m-%d %H:%M}".strip(" /")
        alias = ""
        policy = Policy()
        if row.provider in SWITCHERS and row.login_ref:
            if row.provider not in meta_cache:
                meta_cache[row.provider] = _provider_metadata(row.provider)
            aliases, policies = meta_cache[row.provider]
            alias = aliases.get(row.login_ref, "")
            policy = policies.get(row.login_ref, Policy())
        rows.append({
            "account": account,
            "product": product or source.label,
            "active": row.active,
            "plan": row.plan,
            "note": note,
            "error": error,
            "fetched_at": row.fetched_at,
            "number": row.number or "",
            "alias": alias,
            "held": policy.held,
            "priority": policy.priority,
            "threshold": policy.threshold,
            "reset_credits": None if credits is None else {
                "available": credits.available_count,
                "next_expiry": credits.next_expiry,
                "by_scope": credits.by_scope,
                **({"eligible": False} if credits.eligible is False else {}),
            },
            "switchable": bool(row.switchable),
            "windows": [{
                "name": " ".join(x for x in (product, w.name.replace("Claude and GPT", "Claude")) if x),
                "used_pct": None if w.disabled or w.remaining_pct is None else used_percent(w.remaining_pct),
                "resets_at": w.resets_at,
                "note": (f"blocked ({w.note})" if w.note else "blocked") if w.disabled else (w.note or ""),
            } for w in sorted(row.windows, key=_window_order)],
        })
    return rows


def _builtin_switch(source: Source, account: str) -> tuple[bool, str]:
    from claude_swap.exceptions import LockError
    from claude_swap.providers.common import ProviderError, home
    from claude_swap.providers.quota import SWITCHERS, invalidate_quota

    switchers = [p for p in source.providers if p in SWITCHERS]
    if not switchers:
        return False, f"{source.name} is view-only"
    provider = switchers[0]
    store = SWITCHERS[provider](home())
    try:
        before = store.read_active()
        label = store.switch(account)
    except ProviderError as exc:
        return False, str(exc)
    except (LockError, OSError, ValueError):
        return False, "Could not access the local login store"
    invalidate_quota(provider)
    if before is not None and next(
        (a.login.identity for a in store.roster()[0] if a.label == label), None
    ) == before.identity:
        return True, f"{provider} account {label} is already active"
    return True, f"Active {provider} account {label}. Restart a running {provider} to use it"


def _plans_path() -> Path:
    return get_backup_root() / PLANS_NAME


def plan_overrides() -> dict[str, dict[str, str]]:
    try:
        data = json.loads(read_text_with_retry(_plans_path()))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        s: {a: n for a, n in accounts.items() if isinstance(n, str) and n.strip()}
        for s, accounts in data.items()
        if isinstance(accounts, dict)
    }


def set_plan(source: str, account: str, name: str | None) -> None:
    path = _plans_path()
    with FileLock(path.with_suffix(".lock")):
        data = plan_overrides()
        accounts = data.setdefault(source, {})
        if name and name.strip():
            accounts[account] = name.strip()
        else:
            accounts.pop(account, None)
        data = {s: a for s, a in data.items() if a}
        atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=1))


def plan_command(argv: list[str], prog: str) -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        prog=f"{prog} plan",
        description=(
            "Set the plan name shown for an account, "
            "for what a provider does not report (an Antigravity tier, a Kimi membership)."
        ),
    )
    parser.add_argument("source", nargs="?", help="watch source: agy, google-ai-ultra, codex, plans, or one of yours")
    parser.add_argument("account", nargs="?", help="account number, alias, email, or * for every account")
    parser.add_argument("name", nargs="?", help='plan name, e.g. "Ultra"')
    parser.add_argument("--unset", action="store_true", help="remove the name")
    args = parser.parse_args(argv)
    if args.source is None:
        plans = plan_overrides()
        if not plans:
            print("No plan names set. Example: cswap plan agy you@example.com Ultra")
        for source, accounts in plans.items():
            for account, name in accounts.items():
                print(f"{source}  {account}  {name}")
        return 0
    if args.account is None or (args.name is None and not args.unset):
        parser.error("give a source, an account (or *) and a name, or --unset")
    known = {s.name for s in load_sources()}
    if args.source not in known:
        parser.error(f"unknown source {args.source!r}; sources: {', '.join(sorted(known))}")
    target = args.account
    if args.source in ("agy", "codex") and target != "*":
        from claude_swap.providers.common import ProviderError, home
        from claude_swap.providers.quota import SWITCHERS

        try:
            target = SWITCHERS[args.source](home()).resolve(target).label
        except (ProviderError, OSError, ValueError):
            pass
    try:
        set_plan(args.source, target, None if args.unset else args.name)
    except (OSError, LockError):
        print("Could not save the plan name", file=sys.stderr)
        return 1
    invalidate_source(args.source)
    if args.source in ("agy", "codex"):
        from claude_swap.providers.quota import invalidate_quota

        invalidate_quota(args.source)
    shown = "removed" if args.unset else f"set to {args.name.strip()}"
    print(f"{args.source} {target}: plan {shown}")
    return 0
