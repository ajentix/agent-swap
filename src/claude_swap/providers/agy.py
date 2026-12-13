from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from . import agy_keyring
from .accounts import Account, AddResult, LocalAccounts, Login
from .common import (
    ProviderAccountQuota,
    ProviderError,
    child_environment,
    display_text,
    email_label,
    jwt_claims,
    object_dict,
    objects,
    process_options,
    read_json,
    timestamp,
    window,
    write_json,
)

USAGE_TIMEOUT = 35
MIN_RAM = 1024 ** 3
USAGE_SLOTS = threading.BoundedSemaphore(2)
MAX_OUTPUT = 1024 * 1024
PIN_NAME = ".active-pin.json"
CLOUD_CODE = "https://daily-cloudcode-pa.googleapis.com/v1internal"
HTTP_USER_AGENT = "antigravity/cli/1.5.20 (cswap; os_type={os}; auth_method=consumer)"
HTTP_TIMEOUT = 20
BACKOFF_429_S = 300.0
BACKOFF_5XX_S = 120.0
RELOGIN = "re-login needed: sign in to this account with agy, then run cswap agy add"
TIER_LABELS = {
    "free-tier": "Free",
    "standard-tier": "Standard",
    "g1-pro-tier": "Pro",
    "g1-ultra-tier": "Ultra",
}
_UNKNOWN_SUBCOMMAND = (b"unknown command", b"unknown subcommand", b"unrecognized command", b"no such command")
_AUTH_MARKERS = (
    b"authentication required",
    b"not logged in",
    b"invalid_grant",
    b"login required",
    b"re-authenticate",
)


class AgyAccounts(LocalAccounts):
    provider = "agy"
    command = "agy"
    relative_auth = Path(".gemini/antigravity-cli/antigravity-oauth-token")

    def parse(self, data: dict) -> Login:
        raw = object_dict(data.get("token")) or data
        access = raw.get("access_token") or raw.get("accessToken")
        refresh = raw.get("refresh_token") or raw.get("refreshToken")
        id_token = data.get("id_token") or data.get("idToken")
        claim_email = email_label(jwt_claims(id_token).get("email"))
        email = email_label(data.get("id_token_email")) or claim_email
        if email and claim_email and email != claim_email:
            raise ProviderError("Antigravity login has conflicting email fields")
        if not email or not isinstance(access, str) or not access:
            raise ProviderError("Antigravity login is missing an email or access token")
        if data.get("auth_method") not in (None, "consumer") or any(
            data.get(key) for key in ("wif_provider", "saved_wif_provider", "project_id", "region")
        ):
            raise ProviderError("Only direct Google OAuth Antigravity logins are supported")
        token = {**raw} if raw is not data else {}
        token.update(access_token=access, token_type="Bearer")
        if isinstance(refresh, str) and refresh:
            token["refresh_token"] = refresh
        expiry = raw.get("expiry") or raw.get("expires_at") or raw.get("expiresAt")
        if parsed := timestamp(expiry):
            token["expiry"] = parsed
        normalized = dict(data) if raw is not data else {}
        normalized.update(token=token, id_token_email=email, auth_method="consumer")
        if isinstance(id_token, str) and id_token:
            normalized["id_token"] = id_token
        secrets = tuple(item for item in (access, refresh, id_token) if isinstance(item, str) and item)
        if email in secrets:
            raise ProviderError("Antigravity login has an invalid email")
        return Login(email, email, normalized, secrets)

    def stash_paths(self) -> list[Path]:
        saved = super().stash_paths()
        legacy = Path.home() / ".nova" / "agy"
        extra = (
            sorted(
                (item for item in legacy.glob("*.json") if not item.name.startswith(".")),
                key=lambda item: item.stem.casefold(),
            )
            if legacy.exists()
            else []
        )
        return [*saved, *extra]

    def _native(self) -> bytes | None:
        if sys.platform == "win32":
            return agy_keyring.windows_read()
        if sys.platform == "darwin":
            return agy_keyring.mac_read()
        return None

    def read_active(self) -> Login | None:
        native = self._native()
        data = json.loads(native) if native is not None else read_json(Path.home() / self.relative_auth)
        if data is not None and not isinstance(data, dict):
            raise ProviderError("Invalid Antigravity login format")
        return self.parse(data) if data is not None else None

    def write_active(self, login: Login) -> None:
        raw = json.dumps(login.data, separators=(",", ":")).encode("utf-8")
        if sys.platform == "win32":
            agy_keyring.windows_write(raw)
        elif sys.platform == "darwin":
            agy_keyring.mac_write(raw)
        else:
            write_json(Path.home() / self.relative_auth, login.data)

    def _before_switch(self, target: Account) -> tuple[Path, dict | None]:
        path = self.directory / PIN_NAME
        try:
            previous = read_json(path)
        except (OSError, ValueError):
            previous = None
        now = time.time()
        history = self._history()
        if not history or history[-1][1] != target.login.identity:
            history = [*history[-49:], [now, target.login.identity]]
        write_json(path, {"identity": target.login.identity, "at": now, "history": history})
        return path, previous

    def _rollback_switch(self, state: object) -> None:
        if not isinstance(state, tuple) or len(state) != 2:
            return
        path, previous = state
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            write_json(path, previous)

    def _after_remove(self, account: Account) -> None:
        path = self.directory / PIN_NAME
        try:
            pin = read_json(path)
        except (OSError, ValueError):
            return
        if isinstance(pin, dict) and pin.get("identity") == account.login.identity:
            path.unlink(missing_ok=True)

    def _history(self) -> list[list]:
        try:
            pin = read_json(self.directory / PIN_NAME)
        except (OSError, ValueError):
            return []
        if not isinstance(pin, dict):
            return []
        history = pin.get("history") or [[pin.get("at"), pin.get("identity")]]
        return [
            item for item in history
            if isinstance(item, list) and len(item) == 2
            and isinstance(item[0], (int, float)) and isinstance(item[1], str)
        ]

    def sessions(self) -> list[tuple[str | None, float]]:
        history = sorted(self._history())
        labels = {account.login.identity: account.label for account in self.roster()[0]}
        found = []
        for _pid, started in agy_keyring.agy_processes():
            owner = next((identity for at, identity in reversed(history) if at <= started), None)
            found.append((labels.get(owner, owner) if owner else None, started))
        return sorted(found, key=lambda item: item[1])

    def session_details(self) -> list[dict]:
        history = sorted(self._history())
        accounts, _ = self.roster()
        by_id = {account.login.identity: account for account in accounts}
        found = []
        for pid, started in agy_keyring.agy_processes():
            owner = next((identity for at, identity in reversed(history) if at <= started), None)
            account = by_id.get(owner) if owner else None
            found.append({
                "pid": pid,
                "started_at": started,
                "account": account.label if account else owner,
                "alias": account.alias if account else "",
                "number": account.number if account else None,
            })
        return sorted(found, key=lambda item: item["started_at"])

    def pin_status(self) -> dict:
        path = self.directory / PIN_NAME
        try:
            pin = read_json(path)
        except (OSError, ValueError):
            pin = None
        accounts, _ = self.roster()
        by_id = {account.login.identity: account for account in accounts}
        active, _ = self._current()
        pinned_id = pin.get("identity") if isinstance(pin, dict) and isinstance(pin.get("identity"), str) else None
        pinned_acc = by_id.get(pinned_id) if pinned_id else None
        active_acc = by_id.get(active.identity) if active else None
        pinned_at = pin.get("at") if isinstance(pin, dict) and type(pin.get("at")) in (int, float) else None
        return {
            "pinned": pinned_id is not None,
            "account": pinned_acc.label if pinned_acc else pinned_id,
            "alias": pinned_acc.alias if pinned_acc else "",
            "number": pinned_acc.number if pinned_acc else None,
            "pinned_at": pinned_at,
            "active": active_acc.label if active_acc else (active.label if active else None),
            "matches": bool(pinned_id and active and active.identity == pinned_id),
        }

    def set_pin(self, identifier: str | None = None) -> str:
        with self._lock():
            accounts, _ = self.roster()
            if identifier is None:
                target = next((acc for acc in accounts if acc.active), None)
                if target is None:
                    raise ProviderError("No active Antigravity login to pin")
            else:
                target, _ = self._resolve(identifier, accounts)
            if target.path is None:
                raise ProviderError("Save this Antigravity login with cswap agy add before pinning it")
            self._before_switch(target)
            return target.label

    def clear_pin(self) -> bool:
        with self._lock():
            path = self.directory / PIN_NAME
            existed = path.exists()
            path.unlink(missing_ok=True)
            return existed

    def hold_pin(self) -> str | None:
        path = self.directory / PIN_NAME
        try:
            pin = read_json(path)
            active = self.read_active()
        except (ProviderError, OSError, ValueError):
            return None
        identity = pin.get("identity") if isinstance(pin, dict) else None
        if not isinstance(identity, str) or active is None or active.identity == identity:
            return None
        accounts, _ = self.roster()
        target = next((a for a in accounts if a.login.identity == identity and a.path is not None), None)
        if target is None or not any(a.path is not None and a.login.identity == active.identity for a in accounts):
            path.unlink(missing_ok=True)
            return None
        try:
            label = self.switch(target.label, expected_identity=identity, expected_active=active.identity)
        except ProviderError:
            return None
        return (
            f"A running agy wrote {active.label} back to the keyring; restored {label}. "
            "Restart agy sessions started before the switch"
        )

    def login(self, *, alias: str | None = None) -> AddResult:
        executable = shutil.which(self.command)
        if not executable:
            raise ProviderError(f"{self.command} CLI is not installed")
        with tempfile.TemporaryDirectory(prefix="cswap-agy-login-") as tmp:
            profile = Path(tmp)
            staged = profile / self.relative_auth
            subprocess.run([executable], env=self.environment(profile))
            data = read_json(staged)
            if data is None:
                raise ProviderError("No Antigravity login was completed in the scratch session")
            return self._save_login_data(data, alias=alias)

    def environment(self, profile: Path) -> dict[str, str]:
        env = child_environment()
        env.update(
            HOME=str(profile),
            USERPROFILE=str(profile),
            SSH_TTY="cswap",
            AGY_CLI_DISABLE_AUTO_UPDATE="true",
            XDG_CONFIG_HOME=str(profile / ".config"),
            XDG_DATA_HOME=str(profile / ".local/share"),
            APPDATA=str(profile / "AppData/Roaming"),
            LOCALAPPDATA=str(profile / "AppData/Local"),
        )
        return env


def parse_agy(data: dict) -> tuple:
    command = object_dict(data.get("command"))
    if data.get("status", "SUCCESS") != "SUCCESS" or command.get("name", "usage") != "usage":
        raise ProviderError("Antigravity usage command did not succeed")
    windows = []
    for group in objects(object_dict(command.get("data")).get("groups")):
        for bucket in objects(group.get("buckets")):
            fields = (
                group.get("display_name"), group.get("displayName"), group.get("name"),
                bucket.get("name"), bucket.get("display_name"), bucket.get("displayName"),
                bucket.get("id"), bucket.get("bucketId"), bucket.get("window"),
            )
            description = " ".join(item.lower() for item in fields if isinstance(item, str))
            family = (
                "Gemini" if "gemini" in description
                else "Claude and GPT" if "claude" in description or "gpt" in description
                else None
            )
            if family is None:
                continue
            marker = str(bucket.get("window", "")).lower()
            if marker in ("weekly", "7d") or "7d" in description or "weekly" in description:
                period = "7d"
            elif marker == "5h" or "5h" in description or "5 hour" in description:
                period = "5h"
            else:
                continue
            fraction = bucket.get("remaining_fraction", bucket.get("remainingFraction"))
            if fraction is None:
                remaining = object_dict(bucket.get("remaining"))
                fraction = remaining.get("remainingFraction")
                if fraction is None and remaining.get("case") == "remainingFraction":
                    fraction = remaining.get("value")
            reset = bucket.get("reset_time", bucket.get("resetTime"))
            if isinstance(fraction, (int, float)) and fraction >= 1:
                reset = None
            disabled = bucket.get("disabled") is True
            note = None
            if disabled:
                bucket_desc = str(bucket.get("description") or "").lower()
                if "weekly limit" in bucket_desc or "7d" in bucket_desc:
                    note = "7d exhausted"
            windows.append(
                window(f"{family} {period}", fraction, reset, scale=100, disabled=disabled, note=note)
            )
    exhausted_weekly = {
        item.name[:-3]
        for item in windows
        if item.name.endswith(" 7d") and item.remaining_pct is not None and item.remaining_pct <= 0
    }
    windows = [
        replace(item, note="7d exhausted")
        if item.disabled and item.note is None and item.name.endswith(" 5h") and item.name[:-3] in exhausted_weekly
        else item
        for item in windows
    ]
    if not any(item.remaining_pct is not None or item.disabled for item in windows):
        raise ProviderError("Antigravity returned no quota windows")
    return tuple(windows)


def _kill_tree(process: subprocess.Popen) -> None:
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                **process_options(),
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        if process.poll() is None:
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            if process.poll() is None:
                process.kill()


def _run_usage_command(executable: str, args: list[str], home: Path, env: dict[str, str]) -> tuple[bytes, bytes, int]:
    options = process_options() or {"start_new_session": True}
    with subprocess.Popen(
        [executable, *args],
        cwd=home,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **options,
    ) as proc:
        auth = threading.Event()
        too_large = threading.Event()
        output = bytearray()
        stderr_head = bytearray()

        def drain(stream, capture: bool) -> None:
            tail = b""
            for part in iter(lambda: stream.read1(4096), b""):
                lowered = part.lower()
                combined = tail + lowered
                if any(marker in combined for marker in _AUTH_MARKERS):
                    auth.set()
                tail = combined[-64:]
                if capture:
                    if len(output) + len(part) > MAX_OUTPUT:
                        too_large.set()
                    else:
                        output.extend(part)
                elif len(stderr_head) < 512:
                    stderr_head.extend(lowered[: 512 - len(stderr_head)])

        readers = [
            threading.Thread(target=drain, args=(proc.stdout, True), daemon=True),
            threading.Thread(target=drain, args=(proc.stderr, False), daemon=True),
        ]
        for reader in readers:
            reader.start()
        end = time.monotonic() + USAGE_TIMEOUT
        try:
            while proc.poll() is None or any(reader.is_alive() for reader in readers):
                if auth.wait(0.05) or too_large.is_set() or time.monotonic() >= end:
                    if auth.is_set():
                        raise ProviderError(RELOGIN)
                    if too_large.is_set():
                        raise ProviderError("Antigravity usage response exceeded the size limit")
                    raise ProviderError("Antigravity usage command timed out")
        except BaseException:
            _kill_tree(proc)
            raise
        if auth.is_set():
            raise ProviderError(RELOGIN)
        if too_large.is_set():
            raise ProviderError("Antigravity usage response exceeded the size limit")
        return bytes(output), bytes(stderr_head), proc.returncode


def _scoped_usage(executable: str, home: Path, env: dict[str, str]) -> dict:
    output, stderr_head, code = _run_usage_command(executable, ["usage", "--json"], home, env)
    if code != 0 and any(marker in stderr_head for marker in _UNKNOWN_SUBCOMMAND):
        output, _, code = _run_usage_command(executable, ["-p", "/usage", "--output-format", "json"], home, env)
    if code != 0:
        raise ProviderError("Antigravity usage command failed")
    try:
        data = json.loads(output)
    except ValueError:
        raise ProviderError("Antigravity returned invalid quota JSON") from None
    if not isinstance(data, dict):
        raise ProviderError("Antigravity returned invalid quota JSON")
    return data


def _post(method: str, body: dict, access: str) -> dict:
    request = urllib.request.Request(
        f"{CLOUD_CODE}:{method}",
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {access}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": HTTP_USER_AGENT.format(os="windows" if sys.platform == "win32" else sys.platform),
        },
    )
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
        data = json.loads(response.read(MAX_OUTPUT))
    if not isinstance(data, dict):
        raise ValueError
    return data


def _plan_label(assist: dict, secrets: tuple[str, ...]) -> str | None:
    for key in ("paidTier", "currentTier"):
        tier = assist.get(key)
        if isinstance(tier, str):
            raw = TIER_LABELS.get(tier.lower(), tier)
            if label := display_text(raw, *secrets):
                return label
        elif isinstance(tier, dict):
            tier_id = tier.get("id")
            if isinstance(tier_id, str) and tier_id.lower() in TIER_LABELS:
                return TIER_LABELS[tier_id.lower()]
            if label := display_text(tier.get("name") or tier_id, *secrets):
                return label
    return None


def _http_usage(login: Login) -> tuple[dict, str | None] | None:
    token = object_dict(login.data.get("token"))
    access, expiry = token.get("access_token"), timestamp(token.get("expiry"))
    if not isinstance(access, str) or not access or not expiry:
        return None
    try:
        if datetime.fromisoformat(expiry.replace("Z", "+00:00")).timestamp() < time.time() + 60:
            return None
        project = "default-cli-project"
        assist = _post(
            "loadCodeAssist",
            {
                "cloudaicompanionProject": project,
                "metadata": {
                    "ideType": "IDE_UNSPECIFIED",
                    "platform": "PLATFORM_UNSPECIFIED",
                    "pluginType": "GEMINI",
                    "duetProject": project,
                },
            },
            access,
        )
        plan = _plan_label(assist, login.secrets)
        project = assist.get("cloudaicompanionProject") or project
        summary = _post("retrieveUserQuotaSummary", {"project": project}, access)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return None
        from .api import retry_at

        header = exc.headers.get("Retry-After") if exc.headers else None
        deadline = retry_at(header)
        if deadline is None:
            if exc.code == 429:
                deadline = time.time() + BACKOFF_429_S
            elif 500 <= exc.code < 600:
                deadline = time.time() + BACKOFF_5XX_S
        raise ProviderError(
            f"Antigravity quota request failed (HTTP {exc.code})",
            status_code=exc.code,
            retry_after=deadline,
        ) from None
    except (OSError, ValueError):
        raise ProviderError("Antigravity quota request failed") from None
    return {"status": "SUCCESS", "command": {"name": "usage", "data": summary}}, plan


def _is_held(store: AgyAccounts, identity: str) -> bool:
    from .codex_policy import Policy, load_policies

    try:
        return load_policies(store.directory.parent, "agy").get(identity, Policy()).held
    except ProviderError:
        return False


def agy_quota(store: AgyAccounts, account: Account) -> ProviderAccountQuota:
    row = ProviderAccountQuota(
        "agy",
        account.label,
        account.number,
        account.active,
        True,
        login_ref=account.login.identity,
    )
    plan: str | None = None
    try:
        fetched = _http_usage(account.login)
    except ProviderError as exc:
        return replace(row, status="error", error=str(exc), retry_at=exc.retry_after, http_status=exc.status_code)
    if fetched is not None:
        result, plan = fetched
        try:
            return replace(row, plan=plan, windows=parse_agy(result))
        except ProviderError:
            pass
    if not account.active and _is_held(store, account.login.identity):
        return replace(row, plan=plan, status="skipped", error="Account is held")
    with USAGE_SLOTS:
        try:
            available = agy_keyring.available_ram()
            if available is not None and available < MIN_RAM:
                return replace(row, plan=plan, status="skipped", error="Antigravity requires 1 GiB of available RAM")
            executable = shutil.which("agy")
            if not executable:
                raise ProviderError("agy CLI is not installed")
            with tempfile.TemporaryDirectory(prefix="cswap-agy-usage-") as tmp:
                home = Path(tmp)
                staged = home / store.relative_auth
                write_json(staged, account.login.data)
                result = _scoped_usage(executable, home, store.environment(home))
                store.preserve_session_login(account, staged)
            return replace(row, plan=plan, windows=parse_agy(result))
        except ProviderError as exc:
            return replace(row, plan=plan, status="error", error=str(exc))
        except (OSError, ValueError):
            return replace(row, plan=plan, status="error", error="Unable to read Antigravity quota")
