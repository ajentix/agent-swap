from __future__ import annotations

import shutil
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

from claude_swap import oauth

from .api import CODING_ENDPOINTS, _credential, coding_plan_config
from .codex_policy import Policy, load_policies
from .common import ProviderError, display_text, home, jwt_claims, object_dict, objects, read_json, timestamp
from .google_ultra import PROVIDER as GOOGLE_ULTRA_PROVIDER, list_google_ultra_accounts
from .quota import PROVIDERS, SWITCHERS, collect_quota


@dataclass(frozen=True)
class Check:
    provider: str
    account: str
    source: str
    status: str
    number: str | None = None
    active: bool = False
    expires_at: str | None = None
    quota_status: str | None = None
    action: str | None = None
    detail: str | None = None


_SIGN_IN = {
    "claude": "claude /login, then cswap add",
    "agy": "agy, then cswap agy add",
    GOOGLE_ULTRA_PROVIDER: "Run `omp login google-ai-ultra` (or `/login` in omp)",
    "codex": "codex login, then cswap codex add",
    **{
        name: f"Configure {settings[1][0]} or sign in with the provider"
        for name, settings in CODING_ENDPOINTS.items()
    },
}


def _local_status(expires: str | None) -> str:
    if expires and datetime.fromisoformat(expires).timestamp() <= time.time():
        return "expired"
    return "configured"


def _claude_checks() -> list[Check]:
    from claude_swap.switcher import ClaudeAccountSwitcher

    rows = []
    for number, email, _, _, active, credentials, _ in ClaudeAccountSwitcher()._build_accounts_info():
        blob = oauth.extract_oauth_data(credentials) or {}
        expires = timestamp(blob.get("expiresAt"))
        token = blob.get("accessToken")
        token = token if isinstance(token, str) else None
        refresh = blob.get("refreshToken")
        status = _local_status(expires) if token else "unavailable"
        if oauth.is_setup_token(blob):
            status = "quota-unavailable"
        label = display_text(email, credentials, token, refresh if isinstance(refresh, str) else None) or "account"
        rows.append(
            Check(
                "claude",
                label,
                "Claude Code login" if active else "cswap saved login",
                status,
                str(number),
                active,
                expires,
                action=_SIGN_IN["claude"] if status != "configured" else None,
            )
        )
    return rows


def _native_checks(provider: str, root: Path) -> list[Check]:
    store = SWITCHERS[provider](root)
    accounts, error = store.roster()
    try:
        policies = load_policies(root, provider)
    except ProviderError:
        policies = {}
    rows = []
    for account in accounts:
        data = account.login.data
        if provider == "codex":
            access = object_dict(data.get("tokens")).get("access_token")
            expires = timestamp(jwt_claims(access).get("exp"))
            status = _local_status(expires) if access else "quota-unavailable"
            active_source = "Codex auth.json"
        else:
            expires = timestamp(object_dict(data.get("token")).get("expiry"))
            status = _local_status(expires)
            active_source = "Antigravity native login"
        legacy = account.path and account.path.parent != store.directory
        if account.active and account.path is None:
            source = f"{active_source} (unsaved)"
        elif account.active:
            source = active_source
        elif legacy:
            source = "Legacy stash"
        else:
            source = "cswap saved login"
        policy = policies.get(account.login.identity, Policy())
        notes = []
        if account.alias:
            notes.append(f"alias {account.alias}")
        if policy.held:
            notes.append("held")
        if policy.priority:
            notes.append(f"priority {policy.priority}")
        if policy.threshold is not None:
            notes.append(f"threshold {policy.threshold:g}%")
        action = _SIGN_IN[provider] if status != "configured" else (
            f"cswap {provider} add" if account.path is None else None
        )
        rows.append(
            Check(
                provider,
                account.label,
                source,
                status,
                account.number,
                account.active,
                expires,
                action=action,
                detail=", ".join(notes) if notes else None,
            )
        )
    if error:
        rows.append(Check(provider, "-", "local login store", "error", action=_SIGN_IN[provider], detail=error))
    if not shutil.which(provider):
        rows.append(Check(provider, "-", "PATH", "cli-missing", action=f"Install the {provider} CLI"))
    return rows


def _cached_google_ultra_meta(root: Path) -> dict[str, tuple[str, str | None]]:
    try:
        cache = read_json(root / "quota_cache.json") or {}
    except (OSError, ValueError):
        return {}
    entry = object_dict(cache.get(GOOGLE_ULTRA_PROVIDER))
    meta: dict[str, tuple[str, str | None]] = {}
    for row in objects(entry.get("rows")):
        ref = display_text(row.get("login_ref"))
        account = display_text(row.get("account"))
        if ref and account and account != "-":
            meta[ref] = (account, display_text(row.get("note")))
    return meta


def _google_ultra_checks(root: Path, *, use_cache: bool = True, user_home: Path | None = None) -> list[Check]:
    accounts, error, state = list_google_ultra_accounts(user_home=user_home)
    if state == "unconfigured":
        return []
    if state == "cli-missing":
        return [Check(GOOGLE_ULTRA_PROVIDER, "-", "PATH", "cli-missing", action="Install omp or add it to PATH")]
    if state == "error":
        return [
            Check(
                GOOGLE_ULTRA_PROVIDER,
                "-",
                "omp",
                "error",
                action=_SIGN_IN[GOOGLE_ULTRA_PROVIDER],
                detail=error,
            )
        ]
    cached = _cached_google_ultra_meta(root) if use_cache else {}
    checks: list[Check] = []
    for label in accounts:
        mapped = cached.get(label)
        if mapped is not None:
            account_label, note = mapped
            checks.append(Check(GOOGLE_ULTRA_PROVIDER, account_label, "omp", "configured", detail=note))
        else:
            checks.append(Check(GOOGLE_ULTRA_PROVIDER, label, "omp", "configured"))
    return checks


def _coding_checks(provider: str, root: Path) -> list[Check]:
    _, settings, source = coding_plan_config(root, provider)
    rows = []
    for label, fields in sorted(settings.items()):
        key = _credential(fields, "api_key")
        session = _credential(fields, "session")
        rows.append(
            Check(
                provider,
                display_text(label, key, session) or "account",
                source or "-",
                "configured" if key else "missing-key",
                action=None if key else _SIGN_IN[provider],
            )
        )
    return rows


def diagnose(providers=PROVIDERS, *, live: bool = False, root: Path | None = None) -> list[Check]:
    root = home() if root is None else root
    providers = tuple(dict.fromkeys(providers))
    results = []
    for provider in providers:
        try:
            if provider == "claude":
                rows = _claude_checks()
            elif provider == GOOGLE_ULTRA_PROVIDER:
                rows = _google_ultra_checks(root, use_cache=not live)
            elif provider in SWITCHERS:
                rows = _native_checks(provider, root)
            else:
                rows = _coding_checks(provider, root)
        except (ProviderError, OSError, ValueError):
            rows = [Check(provider, "-", "local login store", "error", action=_SIGN_IN[provider])]
        results.extend(rows or [Check(provider, "-", "-", "unconfigured", action=_SIGN_IN[provider])])
    if not live:
        return results
    readings = collect_quota(providers, refresh=True, refresh_login=False, root=root)
    by_account = {(r.provider, r.number or r.account): r for r in readings}
    by_ref = {(r.provider, r.login_ref): r for r in readings if r.login_ref}
    checked = []
    for row in results:
        reading = by_account.get((row.provider, row.number or row.account))
        if reading is None:
            reading = by_ref.get((row.provider, row.account))
        if reading is None or row.status in {"cli-missing", "error"}:
            if row.provider == GOOGLE_ULTRA_PROVIDER and row.status == "configured":
                mapped = _cached_google_ultra_meta(root).get(row.account)
                if mapped is not None:
                    row = replace(row, account=mapped[0], detail=row.detail or mapped[1])
            checked.append(row)
            continue
        action = row.action
        if reading.http_status in {401, 403}:
            action = _SIGN_IN[row.provider] if reading.http_status == 401 else "Verify subscription access for this login"
        elif reading.status == "error" and (reading.error or "").startswith("re-login needed"):
            action = _SIGN_IN[row.provider]
        account = reading.account if row.provider == GOOGLE_ULTRA_PROVIDER and reading.account != "-" else row.account
        if reading.error:
            detail = reading.error
        elif row.provider == GOOGLE_ULTRA_PROVIDER:
            parts = [p for p in (reading.note, *(w.note for w in reading.windows if w.note)) if p]
            detail = " · ".join(parts) if parts else row.detail
        else:
            detail = row.detail
        checked.append(replace(row, account=account, quota_status=reading.status, detail=detail, action=action))
    return checked


def print_doctor_rows(rows: list[Check], json_output: bool) -> None:
    import json

    if json_output:
        print(json.dumps({"schemaVersion": 1, "accounts": [asdict(row) for row in rows]}))
        return
    from claude_swap import printer

    for row in rows:
        prefix = "*" if row.active else " "
        slot = f"{row.number} " if row.number else ""
        head = f"{prefix} [{row.provider}] {slot}{row.account}"
        print(printer.bolded(head) if row.active else head)
        parts = [f"source: {row.source}", f"login: {row.status}"]
        if row.expires_at:
            parts.append(f"expires: {row.expires_at}")
        if row.quota_status:
            parts.append(f"quota: {row.quota_status}")
        if row.detail:
            parts.append(row.detail)
        print("    " + "  ·  ".join(parts))
        if row.action:
            print(f"    {printer.muted('action:')} {row.action}")


def doctor_command(argv: list[str], prog: str) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog=f"{prog} doctor", description="Diagnose provider logins and quota access")
    parser.add_argument("--provider", action="append", choices=PROVIDERS)
    parser.add_argument("--live", action="store_true", help="Check subscription access using usage endpoints")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    rows = diagnose(args.provider or PROVIDERS, live=args.live)
    print_doctor_rows(rows, args.json)
    return 0
