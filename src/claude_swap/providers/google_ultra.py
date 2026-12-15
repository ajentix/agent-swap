"""Google AI Ultra subscription quota via the oh-my-pi (omp) CLI."""

from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Collection, Mapping
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from .common import (
    KST,
    ProviderAccountQuota,
    QuotaWindow,
    child_environment,
    display_text,
    email_label,
    object_dict,
    objects,
    process_options,
    reset_clock,
    timestamp,
)

PROVIDER = "google-ai-ultra"
CACHE_VERSION = 5
PLAN_NAME = "Ultra"
SIGN_IN_HINT = "Sign in with omp (/login google-ai-ultra)"
USAGE_TIMEOUT_S = 20
ACCOUNTS_TIMEOUT_S = 10
STATS_TIMEOUT_S = 5
LOG_LOOKBACK_DAYS = 31
_USAGE_LOG_MIN_BYTES = 1400
_UNATTRIBUTED_DENIAL_S = 86400
_MONTHLY_429_MARKER = "monthly Google AI Ultra allowance in third-party apps"
_OMP_EXTRA_ENV = frozenset({"USERPROFILE", "HOMEDRIVE", "HOMEPATH", "HOME", "APPDATA", "LOCALAPPDATA"})
_SESSION_CACHE_LOCK = threading.Lock()
_SESSION_CACHE: dict[str, tuple[int, int, str | None, tuple[tuple[datetime, str, float], ...]]] = {}


def find_omp_binary(user_home: Path | None = None) -> str | None:
    found = shutil.which("omp")
    if found:
        return found
    home_dir = Path.home() if user_home is None else user_home
    candidate = home_dir / ".bun" / "bin" / ("omp.exe" if sys.platform == "win32" else "omp")
    return str(candidate) if candidate.is_file() else None


def omp_agent_dir(user_home: Path | None = None) -> Path | None:
    explicit = os.environ.get("PI_CODING_AGENT_DIR", "").strip()
    if explicit:
        candidate = Path(explicit)
        if candidate.is_absolute():
            return candidate if candidate.is_dir() else None
    home_dir = Path.home() if user_home is None else user_home
    candidate = home_dir / ".omp" / "agent"
    return candidate if candidate.is_dir() else None


def omp_environment(agent_dir: Path) -> dict[str, str]:
    env = child_environment()
    for key, value in os.environ.items():
        if key.upper() in _OMP_EXTRA_ENV:
            env[key] = value
    env["PI_CODING_AGENT_DIR"] = str(agent_dir)
    return env


def _first_line(text: object) -> str | None:
    if not isinstance(text, str):
        return None
    for line in text.splitlines():
        cleaned = display_text(line)
        if cleaned:
            return cleaned
    return None


def _epoch_seconds(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        epoch = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(epoch) or epoch <= 0:
        return None
    return epoch / 1000.0 if epoch >= 1e11 else epoch


def _fraction_pct(amount: dict) -> float | None:
    remaining = amount.get("remainingFraction")
    if remaining is not None and not isinstance(remaining, bool):
        try:
            pct = float(remaining) * 100.0
            if math.isfinite(pct):
                return round(min(100.0, max(0.0, pct)), 1)
        except (TypeError, ValueError, OverflowError):
            pass
    used = amount.get("usedFraction")
    if used is not None and not isinstance(used, bool):
        try:
            pct = 100.0 - float(used) * 100.0
            if math.isfinite(pct):
                return round(min(100.0, max(0.0, pct)), 1)
        except (TypeError, ValueError, OverflowError):
            pass
    return None


def _normalize_window_label(item: dict, win: dict) -> str:
    raw_label = display_text(item.get("label")) or display_text(item.get("id")) or "Allowance"
    item_id = str(item.get("id") or "").strip().casefold()
    if item_id == "monthly" or raw_label.casefold() in ("monthly", "monthly allowance"):
        return "Monthly"
    return raw_label


def _parse_windows(limits: list[dict]) -> tuple[QuotaWindow, ...]:
    parsed: list[tuple[str, float | None, str | None, bool]] = []
    for item in limits:
        amount = object_dict(item.get("amount"))
        win = object_dict(item.get("window"))
        remaining_pct = _fraction_pct(amount)
        resets_at = timestamp(win.get("resetsAt"))
        disabled = item.get("status") == "exhausted" and remaining_pct is None
        label = _normalize_window_label(item, win)
        parsed.append((label, remaining_pct, resets_at, disabled))
    if not parsed:
        return ()
    if len(parsed) >= 2:
        first_pct, first_reset, first_disabled = parsed[0][1], parsed[0][2], parsed[0][3]
        same_meta = all(r == first_reset and d == first_disabled for _, _, r, d in parsed)
        if same_meta:
            pcts = [p for _, p, _, _ in parsed]
            if all(p is None for p in pcts):
                return (QuotaWindow("Monthly", None, first_reset, first_disabled),)
            if all(p is not None for p in pcts) and max(pcts) - min(pcts) <= 0.1 + 1e-9:
                return (QuotaWindow("Monthly", first_pct, first_reset, first_disabled),)
    windows: list[QuotaWindow] = []
    seen_labels: set[str] = set()
    for label, remaining_pct, resets_at, disabled in parsed:
        if label in seen_labels:
            continue
        seen_labels.add(label)
        windows.append(QuotaWindow(label, remaining_pct, resets_at, disabled))
    return tuple(windows)


def _account_identity(source: dict) -> tuple[str, str | None, str | None]:
    email = email_label(source.get("email"))
    account_id = display_text(source.get("accountId"))
    label = email or account_id or PROVIDER
    return label, email, account_id


def _is_seen(
    label: str,
    email: str | None,
    account_id: str | None,
    seen_ids: set[str],
    seen_labels: set[str],
) -> bool:
    if account_id and account_id in seen_ids:
        return True
    if email and email in seen_labels:
        return True
    if label != PROVIDER and label in seen_labels:
        return True
    return False


def _mark_seen(
    label: str,
    email: str | None,
    account_id: str | None,
    seen_ids: set[str],
    seen_labels: set[str],
) -> None:
    if account_id:
        seen_ids.add(account_id)
    if email:
        seen_labels.add(email)
    if label != PROVIDER:
        seen_labels.add(label)


def _format_tokens(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.0f}K"
    return str(count)


def _local_omp_usage_summary(binary: str, agent_dir: Path) -> str | None:
    """Best-effort local omp request/token summary while Google's quota meter returns empty."""
    try:
        proc = subprocess.run(
            [binary, "stats", "--summary", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=STATS_TIMEOUT_S,
            env=omp_environment(agent_dir),
            **process_options(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    start = proc.stdout.find("{")
    if start < 0:
        return None
    try:
        data = json.loads(proc.stdout[start:])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    reqs = 0
    tokens = 0
    for row in objects(data.get("byModel")):
        if row.get("provider") != PROVIDER:
            continue
        r = row.get("totalRequests")
        inp = row.get("totalInputTokens")
        out = row.get("totalOutputTokens")
        if isinstance(r, (int, float)) and not isinstance(r, bool):
            reqs += int(r)
        if isinstance(inp, (int, float)) and not isinstance(inp, bool):
            tokens += int(inp)
        if isinstance(out, (int, float)) and not isinstance(out, bool):
            tokens += int(out)
    if reqs <= 0:
        return None
    return f"omp {reqs} req · {_format_tokens(tokens)} tok"


def _session_accounts(agent_dir: Path) -> dict[str, str]:
    """Map OMP session IDs to google-ai-ultra identity keys via sticky-session cache."""
    try:
        uri = (agent_dir / "agent.db").absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as db:
            creds = {
                cred_id: identity_key
                for cred_id, identity_key in db.execute(
                    "SELECT id, identity_key FROM auth_credentials WHERE provider = ?",
                    (PROVIDER,),
                )
                if isinstance(identity_key, str) and identity_key
            }
            if not creds:
                return {}
            prefix = f"session:sticky:{PROVIDER}:"
            mapping: dict[str, str] = {}
            for key, raw_value in db.execute(
                "SELECT key, value FROM cache WHERE key LIKE ?",
                (prefix + "%",),
            ):
                if not isinstance(key, str) or not isinstance(raw_value, str):
                    continue
                session_id = key[len(prefix):]
                if not session_id:
                    continue
                try:
                    data = json.loads(raw_value)
                except ValueError:
                    continue
                if isinstance(data, dict):
                    identity_key = creds.get(data.get("credentialId"))
                    if identity_key:
                        mapping[session_id] = identity_key
            return mapping
    except (OSError, sqlite3.Error):
        return {}


def _format_spend(usd: float, reqs: int) -> str | None:
    if reqs <= 0:
        return None
    if usd >= 100.0:
        return f"~${usd:.0f} · {reqs} req"
    if usd >= 0.05:
        return f"~${usd:.1f} · {reqs} req"
    return f"{reqs} req"


def _parse_session_file(path: Path) -> tuple[str | None, tuple[tuple[datetime, str, float], ...]]:
    """Extract session ID and (timestamp, 'ok'|'denied', cost_usd) events for google-ai-ultra."""
    try:
        st = path.stat()
    except OSError:
        return None, ()
    key = str(path)
    with _SESSION_CACHE_LOCK:
        cached = _SESSION_CACHE.get(key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2], cached[3]
    try:
        data = path.read_bytes()
    except OSError:
        return None, ()
    if b"google-ai-ultra" not in data:
        with _SESSION_CACHE_LOCK:
            _SESSION_CACHE[key] = (st.st_mtime_ns, st.st_size, None, ())
        return None, ()
    stem = path.stem
    sid = stem.split("_", 1)[1] if "_" in stem else None
    lines = data.splitlines()
    if not sid and lines:
        try:
            hdr = object_dict(json.loads(lines[0]))
            raw_id = hdr.get("id")
            if isinstance(raw_id, str) and raw_id:
                sid = raw_id
        except (ValueError, RecursionError):
            pass
    events: list[tuple[datetime, str, float]] = []
    for line in lines:
        if b"google-ai-ultra" not in line:
            continue
        try:
            row = object_dict(json.loads(line))
        except (ValueError, RecursionError):
            continue
        msg = object_dict(row.get("message")) or row
        if msg.get("provider") != PROVIDER:
            continue
        raw_ts = row.get("timestamp") or msg.get("timestamp")
        try:
            when = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue
        if not when.tzinfo:
            continue
        stop = msg.get("stopReason")
        if stop == "error" and _MONTHLY_429_MARKER in str(msg.get("errorMessage") or ""):
            events.append((when, "denied", 0.0))
        elif stop in ("stop", "toolUse"):
            usage = object_dict(msg.get("usage"))
            cost = object_dict(usage.get("cost"))
            total = cost.get("total")
            usd = float(total) if isinstance(total, (int, float)) and not isinstance(total, bool) and math.isfinite(total) else 0.0
            events.append((when, "ok", max(0.0, usd)))
    parsed = tuple(events)
    with _SESSION_CACHE_LOCK:
        if len(_SESSION_CACHE) > 2000:
            _SESSION_CACHE.clear()
        _SESSION_CACHE[key] = (st.st_mtime_ns, st.st_size, sid, parsed)
    return sid, parsed


def _resolve_session_identity(path: Path, sid: str | None, session_map: dict[str, str]) -> str | None:
    if sid and sid in session_map:
        return session_map[sid]
    for part in reversed(path.parts[:-1]):
        if "_" in part:
            cand = part.split("_", 1)[1]
            if cand in session_map:
                return session_map[cand]
    return None


def _scan_activity_and_spend(
    agent_dir: Path,
    now: datetime,
) -> tuple[dict[str, tuple[str, datetime]], datetime | None, dict[str, str]]:
    """Scan OMP logs and session JSONL files for per-account status and API-equivalent spend."""
    cutoff = now - timedelta(days=LOG_LOOKBACK_DAYS)
    unattributed_cutoff = now - timedelta(seconds=_UNATTRIBUTED_DENIAL_S)
    session_map = _session_accounts(agent_dir)

    per_account: dict[str, tuple[str, datetime]] = {}
    last_denial_by_account: dict[str, datetime] = {}
    unattributed_latest = unattributed_cutoff
    unattributed_denied = False

    def record_event(identity_key: str | None, kind: str, when: datetime) -> None:
        nonlocal unattributed_latest, unattributed_denied
        if identity_key:
            if kind == "denied":
                prev_d = last_denial_by_account.get(identity_key)
                if prev_d is None or when > prev_d:
                    last_denial_by_account[identity_key] = when
            prev = per_account.get(identity_key)
            if prev is None or when >= prev[1]:
                per_account[identity_key] = (kind, when)
        elif when > unattributed_latest:
            unattributed_latest, unattributed_denied = when, (kind == "denied")

    logs = agent_dir.parent / "logs"
    if logs.is_dir():
        candidates: list[tuple[str, int]] = []
        try:
            with os.scandir(logs) as entries:
                for entry in entries:
                    if not (entry.name.startswith("omp.") and entry.name.endswith(".log")):
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    if st.st_mtime < cutoff.timestamp():
                        continue
                    candidates.append((entry.path, st.st_size))
        except OSError:
            candidates = []

        skip_poll_logs = len(candidates) > 100
        for path_str, size in candidates:
            if skip_poll_logs and size < _USAGE_LOG_MIN_BYTES:
                continue
            try:
                data = Path(path_str).read_bytes()
            except OSError:
                continue
            if b"google-ai-ultra" not in data:
                continue
            if b"agent turn ended with provider error" not in data and b"agent_end maintenance routing" not in data:
                continue
            for line in data.splitlines():
                if b"google-ai-ultra" not in line:
                    continue
                try:
                    event = object_dict(json.loads(line))
                    when = datetime.fromisoformat(str(event.get("timestamp")))
                except (ValueError, RecursionError):
                    continue
                if event.get("provider") != PROVIDER or not when.tzinfo or not cutoff < when <= now:
                    continue
                msg = event.get("message")
                if (
                    msg == "agent turn ended with provider error"
                    and event.get("errorStatus") == 429
                    and _MONTHLY_429_MARKER in str(event.get("errorMessage"))
                ):
                    kind = "denied"
                elif msg == "agent_end maintenance routing" and event.get("stopReason") in ("stop", "toolUse"):
                    kind = "ok"
                else:
                    continue
                session_id = event.get("sessionId")
                identity_key = session_map.get(session_id) if isinstance(session_id, str) else None
                record_event(identity_key, kind, when)

    # Also inspect session JSONL files: catches fallback/subcall monthly 429s not written
    # to omp.*.log and attributes API-equivalent spend (including cache reads) per account.
    session_turns: dict[str, list[tuple[datetime, float]]] = {}
    sessions_dir = agent_dir / "sessions"
    if sessions_dir.is_dir():
        try:
            for path in sessions_dir.rglob("*.jsonl"):
                try:
                    if path.stat().st_mtime < cutoff.timestamp():
                        continue
                except OSError:
                    continue
                sid, events = _parse_session_file(path)
                if not events:
                    continue
                identity_key = _resolve_session_identity(path, sid, session_map)
                for when, kind, usd in events:
                    if not cutoff < when <= now:
                        continue
                    record_event(identity_key, kind, when)
                    if identity_key and kind == "ok":
                        session_turns.setdefault(identity_key, []).append((when, usd))
        except OSError:
            pass

    spend_by_account: dict[str, str] = {}
    for identity_key, turns in session_turns.items():
        state = per_account.get(identity_key)
        last_429 = last_denial_by_account.get(identity_key)
        if state is not None and state[0] == "ok" and last_429 is not None and state[1] > last_429:
            cycle_turns = [(w, u) for w, u in turns if w > last_429]
        else:
            cycle_turns = turns
        label = _format_spend(sum(u for _, u in cycle_turns), len(cycle_turns))
        if label:
            spend_by_account[identity_key] = label

    per_account_kst = {key: (kind, when.astimezone(KST)) for key, (kind, when) in per_account.items()}
    unattributed = unattributed_latest.astimezone(KST) if unattributed_denied else None
    return per_account_kst, unattributed, spend_by_account


def _account_activity(agent_dir: Path, now: datetime) -> tuple[dict[str, tuple[str, datetime]], datetime | None]:
    """Scan OMP logs and sessions for per-account third-party monthly 429s and successful turns."""
    per_account, unattributed, _spend = _scan_activity_and_spend(agent_dir, now)
    return per_account, unattributed


def _monthly_denial(agent_dir: Path, now: datetime) -> datetime | None:
    """Latest unattributed 24-hour monthly 429 across OMP logs, if not cleared by a later ok turn."""
    per_account, unattributed = _account_activity(agent_dir, now)
    if unattributed is not None:
        return unattributed
    denied_times = [when for kind, when in per_account.values() if kind == "denied" and when > now - timedelta(days=1)]
    return max(denied_times) if denied_times else None


def _blocked_login_deadlines(agent_dir: Path, now: datetime) -> dict[str, float]:
    """Read identities with an active, provider-wide OMP cooldown and their expiry epoch seconds."""
    try:
        uri = (agent_dir / "agent.db").absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as db:
            deadlines: dict[str, float] = {}
            for key, until_ms in db.execute(
                """SELECT a.identity_key, MAX(b.blocked_until_ms) FROM auth_credential_blocks b
                   JOIN auth_credentials a ON a.id = b.credential_id
                   WHERE a.provider = ? AND b.provider_key = ? AND b.block_scope = ''
                   AND b.blocked_until_ms > ?
                   GROUP BY a.identity_key""",
                (PROVIDER, PROVIDER + ":oauth", now.timestamp() * 1000),
            ):
                if isinstance(key, str) and key:
                    epoch = _epoch_seconds(until_ms)
                    if epoch is not None:
                        deadlines[key] = epoch
            return deadlines
    except (OSError, sqlite3.Error):
        return {}


def _blocked_logins(agent_dir: Path, now: datetime) -> set[str]:
    """Read only identities with an active, provider-wide OMP cooldown."""
    return set(_blocked_login_deadlines(agent_dir, now))


def _blocked_state(
    blocked: Collection[str] | Mapping[str, float] | None,
    account_id: str | None,
    email: str | None,
) -> tuple[bool, float | None]:
    if not blocked:
        return False, None
    keys = [
        k
        for k in (
            f"account:{account_id}" if account_id else None,
            f"email:{email}" if email else None,
        )
        if k
    ]
    if isinstance(blocked, Mapping):
        for key in keys:
            if key in blocked:
                return True, _epoch_seconds(blocked[key])
        return False, None
    for key in keys:
        if key in blocked:
            return True, None
    return False, None


def _cooldown_message(until_s: float | None, now_dt: datetime) -> str:
    if until_s is None:
        return "OMP cooldown"
    clock = reset_clock(timestamp(until_s), now_dt)
    return f"OMP cooldown until {clock} KST" if clock != "-" else "OMP cooldown"


def parse_google_ultra_usage(
    payload: dict,
    *,
    now: datetime | None = None,
    local_usage: str | None = None,
    denial: datetime | None = None,
    blocked: Collection[str] | Mapping[str, float] | None = None,
    activity: dict[str, tuple[str, datetime]] | None = None,
    spend: dict[str, str] | None = None,
) -> list[ProviderAccountQuota]:
    now_dt = datetime.now(KST) if now is None else now.astimezone(KST)
    default_fetched_at = _epoch_seconds(payload.get("generatedAt")) or time.time()
    rows: list[ProviderAccountQuota] = []
    seen_ids: set[str] = set()
    seen_labels: set[str] = set()
    for report in objects(payload.get("reports")):
        if report.get("provider") != PROVIDER:
            continue
        meta = object_dict(report.get("metadata"))
        label, email, account_id = _account_identity(meta)
        if _is_seen(label, email, account_id, seen_ids, seen_labels):
            continue
        _mark_seen(label, email, account_id, seen_ids, seen_labels)
        fetched_at = _epoch_seconds(report.get("fetchedAt")) or default_fetched_at
        windows = _parse_windows(objects(report.get("limits")))
        paused, paused_until = _blocked_state(blocked, account_id, email)
        has_quota = not windows or any(
            w.remaining_pct is not None and w.remaining_pct > 0.0 and not w.disabled for w in windows
        )
        if paused and has_quota:
            status = "blocked"
            error = _cooldown_message(paused_until, now_dt)
            windows = tuple(replace(w, note=w.note or "OMP cooldown") for w in windows)
        else:
            status = "ok"
            error = None
        rows.append(
            ProviderAccountQuota(
                PROVIDER,
                label,
                plan=PLAN_NAME,
                windows=windows,
                status=status,
                error=error,
                fetched_at=fetched_at,
                login_ref=account_id,
            )
        )

    for item in objects(payload.get("disabledCredentials")):
        if item.get("provider") != PROVIDER:
            continue
        label, email, account_id = _account_identity(item)
        if _is_seen(label, email, account_id, seen_ids, seen_labels):
            continue
        _mark_seen(label, email, account_id, seen_ids, seen_labels)
        resets_at = timestamp(item.get("disabledUntil"))
        cause = display_text(item.get("disabledCause")) or "allowance paused"
        rows.append(
            ProviderAccountQuota(
                PROVIDER,
                label,
                plan=PLAN_NAME,
                windows=(QuotaWindow("Monthly", 0.0, resets_at, disabled=True),),
                status="ok",
                error=cause,
                fetched_at=default_fetched_at,
                login_ref=account_id,
            )
        )

    for item in objects(payload.get("accountsWithoutUsage")):
        if item.get("provider") != PROVIDER:
            continue
        label, email, account_id = _account_identity(item)
        if _is_seen(label, email, account_id, seen_ids, seen_labels):
            continue
        _mark_seen(label, email, account_id, seen_ids, seen_labels)
        refresh_ts = timestamp(item.get("refreshExpires"))
        if refresh_ts and datetime.fromisoformat(refresh_ts).timestamp() <= now_dt.timestamp():
            rows.append(
                ProviderAccountQuota(
                    PROVIDER,
                    label,
                    plan=PLAN_NAME,
                    windows=(),
                    status="error",
                    error="re-login needed (omp /login google-ai-ultra)",
                    fetched_at=default_fetched_at,
                    login_ref=account_id,
                )
            )
        else:
            relogin_note = f"OAuth relogin {reset_clock(refresh_ts, now_dt)} KST" if refresh_ts else None
            acct_spend = None
            if spend:
                acct_spend = spend.get(f"account:{account_id}") or (
                    spend.get(f"email:{email}") if email else None
                )
            usage_tag = acct_spend or local_usage
            meter_note = f"no Google meter yet ({usage_tag})" if usage_tag else "no Google meter yet"
            paused, paused_until = _blocked_state(blocked, account_id, email)
            account_state = None
            if activity:
                account_state = activity.get(f"account:{account_id}") or (
                    activity.get(f"email:{email}") if email else None
                )
            if account_state is not None:
                kind, when = account_state
                when_str = reset_clock(when.isoformat(), now_dt)
                if kind == "denied":
                    meter_note = (
                        f"third-party monthly 429 ({when_str} KST · {acct_spend})"
                        if acct_spend
                        else f"third-party monthly 429 ({when_str} KST)"
                    )
                else:
                    base_ok = f"no Google meter · last ok {when_str} KST"
                    meter_note = f"{base_ok} ({usage_tag})" if usage_tag else base_ok
            elif denial and (_epoch_seconds(item.get("authorizedAt")) or 0) <= denial.timestamp():
                meter_note = f"OMP third-party limit hit (429) {denial:%m-%d %H:%M} KST"
            rows.append(
                ProviderAccountQuota(
                    PROVIDER,
                    label,
                    plan=PLAN_NAME,
                    windows=(QuotaWindow("Monthly", None, None, note=meter_note),),
                    status="blocked" if paused else "unknown",
                    error=_cooldown_message(paused_until, now_dt) if paused else None,
                    note=relogin_note,
                    fetched_at=default_fetched_at,
                    login_ref=account_id,
                )
            )

    if not rows:
        return [ProviderAccountQuota(PROVIDER, "-", status="unconfigured", error=SIGN_IN_HINT)]
    return rows


def collect_google_ultra(user_home: Path | None = None) -> list[ProviderAccountQuota]:
    agent_dir = omp_agent_dir(user_home)
    if agent_dir is None:
        return [ProviderAccountQuota(PROVIDER, "-", status="unconfigured", error=SIGN_IN_HINT)]
    binary = find_omp_binary(user_home)
    if binary is None:
        return [ProviderAccountQuota(PROVIDER, "-", status="unconfigured", error=SIGN_IN_HINT)]
    try:
        proc = subprocess.run(
            [binary, "usage", "--provider", PROVIDER, "--no-extensions", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=USAGE_TIMEOUT_S,
            env=omp_environment(agent_dir),
            **process_options(),
        )
    except subprocess.TimeoutExpired:
        return [ProviderAccountQuota(PROVIDER, "-", status="error", error="omp usage timed out")]
    except (OSError, subprocess.SubprocessError):
        return [ProviderAccountQuota(PROVIDER, "-", status="error", error="Could not run omp")]
    if proc.returncode != 0:
        detail = _first_line(proc.stderr) or _first_line(proc.stdout)
        message = f"omp usage failed: {detail}" if detail else f"omp usage exited with status {proc.returncode}"
        return [ProviderAccountQuota(PROVIDER, "-", status="error", error=display_text(message) or "omp usage failed")]
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return [ProviderAccountQuota(PROVIDER, "-", status="error", error="omp usage returned invalid JSON")]
    if not isinstance(payload, dict):
        return [ProviderAccountQuota(PROVIDER, "-", status="error", error="omp usage returned invalid JSON")]
    reports = [r for r in objects(payload.get("reports")) if r.get("provider") == PROVIDER]
    disabled = [d for d in objects(payload.get("disabledCredentials")) if d.get("provider") == PROVIDER]
    without = [a for a in objects(payload.get("accountsWithoutUsage")) if a.get("provider") == PROVIDER]
    local_usage = _local_omp_usage_summary(binary, agent_dir) if not reports and not disabled and len(without) == 1 else None
    now = datetime.now(KST)
    activity, unattributed_denial, spend = _scan_activity_and_spend(agent_dir, now) if without else ({}, None, {})
    blocked = _blocked_login_deadlines(agent_dir, now) if (reports or without) else None
    return parse_google_ultra_usage(
        payload, now=now, local_usage=local_usage,
        denial=unattributed_denial,
        blocked=blocked,
        activity=activity,
        spend=spend,
    )


def google_ultra_jobs(root: Path, *, user_home: Path | None = None) -> list[Callable[[], ProviderAccountQuota]]:
    del root
    rows = collect_google_ultra(user_home=user_home)
    return [lambda row=row: row for row in rows]


def _identity_label(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.startswith("email:"):
        rest = raw[6:]
        return email_label(rest) or display_text(rest)
    if raw.startswith("account:"):
        return display_text(raw[8:])
    return display_text(raw)


def list_google_ultra_accounts(user_home: Path | None = None) -> tuple[list[str], str | None, str]:
    """Read local Google AI Ultra accounts from omp without network calls.

    Returns ``(accounts, error, state)`` where ``state`` is one of
    ``"ok"``, ``"unconfigured"``, ``"cli-missing"``, or ``"error"``.
    """
    agent_dir = omp_agent_dir(user_home)
    if agent_dir is None:
        return [], None, "unconfigured"
    binary = find_omp_binary(user_home)
    if binary is None:
        return [], None, "cli-missing"
    try:
        proc = subprocess.run(
            [binary, "usage", "accounts", "--provider", PROVIDER, "--no-extensions", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=ACCOUNTS_TIMEOUT_S,
            env=omp_environment(agent_dir),
            **process_options(),
        )
    except subprocess.TimeoutExpired:
        return [], "omp usage accounts timed out", "error"
    except (OSError, subprocess.SubprocessError):
        return [], "Could not run omp", "error"
    if proc.returncode != 0:
        detail = _first_line(proc.stderr) or _first_line(proc.stdout)
        message = f"omp usage accounts failed: {detail}" if detail else f"omp usage accounts exited with status {proc.returncode}"
        return [], display_text(message) or "omp usage accounts failed", "error"
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return [], "omp usage accounts returned invalid JSON", "error"
    if not isinstance(payload, dict):
        return [], "omp usage accounts returned invalid JSON", "error"
    accounts: list[str] = []
    seen: set[str] = set()
    for item in objects(payload.get("accounts")):
        if item.get("provider") != PROVIDER:
            continue
        label = _identity_label(item.get("identityKey")) or PROVIDER
        if label in seen:
            continue
        seen.add(label)
        accounts.append(label)
    if not accounts:
        return [], None, "unconfigured"
    return accounts, None, "ok"
