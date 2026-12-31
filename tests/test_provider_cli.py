from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from claude_swap import cli as main_cli
from claude_swap import external
from claude_swap.providers import agy, cli as pcli, codex, codex_auto, common, quota
from claude_swap.providers.codex_policy import Policy, load_policies, set_policy


def _jwt(**claims) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


def _agy_doc(email: str) -> dict:
    return {
        "auth_method": "consumer",
        "id_token_email": email,
        "id_token": _jwt(email=email),
        "token": {
            "access_token": f"access-{email}",
            "refresh_token": f"refresh-{email}",
            "expiry": "2099-01-01T00:00:00Z",
        },
    }


def _codex_doc(email: str) -> dict:
    return {
        "auth_mode": "chatgpt",
        "tokens": {
            "account_id": f"ws-{email}",
            "id_token": _jwt(email=email, sub=email),
            "access_token": f"access-{email}",
            "refresh_token": f"refresh-{email}",
        },
    }


def _seed_agy(monkeypatch, root: Path, *emails: str, active_email: str | None = None):
    store = agy.AgyAccounts(root)
    logins = {email: store.parse(_agy_doc(email)) for email in emails}
    for email, login in logins.items():
        common.write_json(store.directory / f"{email}.json", login.data)
    live = {"login": logins[active_email] if active_email else None}
    monkeypatch.setattr(agy.AgyAccounts, "read_active", lambda self: live["login"])
    monkeypatch.setattr(agy.AgyAccounts, "write_active", lambda self, login: live.update(login=login))
    monkeypatch.setattr(agy.agy_keyring, "agy_processes", lambda: [])
    monkeypatch.setattr(pcli, "home", lambda: root)
    return store, logins, live


def test_agy_remove_deletes_primary_and_legacy_files_and_cleans_metadata(monkeypatch, tmp_path, capsys):
    root = tmp_path / ".cswap"
    store, logins, live = _seed_agy(
        monkeypatch, root, "a@example.com", "b@example.com", active_email="a@example.com"
    )
    legacy = Path.home() / ".nova" / "agy" / "b@example.com.json"
    common.write_json(legacy, logins["b@example.com"].data)
    store.set_alias("b@example.com", "spare")
    set_policy(root, "b@example.com", priority=5, held=True, threshold=80, provider="agy")
    store.map_directory("spare", tmp_path)
    external.set_plan("agy", "b@example.com", "Ultra 30TB")
    common.write_json(store.directory / agy.PIN_NAME, {"identity": "b@example.com", "at": 100})

    rc = pcli.provider_command("agy", ["remove", "spare", "--yes", "--json"], "cswap")
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["account"] == "b@example.com"
    assert payload["removedFiles"] == 2
    assert not (store.directory / "b@example.com.json").exists()
    assert not legacy.exists()
    assert not (store.directory / agy.PIN_NAME).exists()
    assert load_policies(root, "agy") == {}
    assert store.list_aliases() == []
    assert store.list_mappings() == []
    assert external.plan_overrides() == {}
    assert [acc.label for acc in store.roster()[0]] == ["a@example.com"]


def test_agy_remove_unsaved_active_fails_and_saved_active_warns(monkeypatch, tmp_path, capsys):
    root = tmp_path / ".cswap"
    store = agy.AgyAccounts(root)
    only_live = store.parse(_agy_doc("live@example.com"))
    monkeypatch.setattr(agy.AgyAccounts, "read_active", lambda self: only_live)
    monkeypatch.setattr(pcli, "home", lambda: root)

    rc = pcli.provider_command("agy", ["rm", "1", "--yes", "--json"], "cswap")
    assert rc == 1
    err = json.loads(capsys.readouterr().out)
    assert err["status"] == "error" and "no saved backup" in err["error"]

    store.add()
    rc = pcli.provider_command("agy", ["rm", "live@example.com", "--yes"], "cswap")
    captured = capsys.readouterr()
    assert rc == 0
    assert "Removed saved agy account live@example.com" in captured.out
    assert "still the live native agy login" in captured.err


def test_agy_alias_swap_move_and_resolution(monkeypatch, tmp_path, capsys):
    root = tmp_path / ".cswap"
    store, _, _ = _seed_agy(
        monkeypatch, root, "alpha@example.com", "beta@example.com", "gamma@example.com", active_email="alpha@example.com"
    )

    assert pcli.provider_command("agy", ["alias", "2", "work", "--json"], "cswap") == 0
    assert json.loads(capsys.readouterr().out)["alias"] == "work"
    assert store.resolve("work").label == "beta@example.com"
    assert store.resolve("gamma").label == "gamma@example.com"

    assert pcli.provider_command("agy", ["alias", "--json"], "cswap") == 0
    aliases = json.loads(capsys.readouterr().out)["aliases"]
    assert aliases == [{"number": "2", "alias": "work", "account": "beta@example.com"}]

    assert pcli.provider_command("agy", ["move", "work", "1", "--json"], "cswap") == 0
    assert json.loads(capsys.readouterr().out)["changed"] is True
    assert [acc.label for acc in store.roster()[0]] == [
        "beta@example.com",
        "alpha@example.com",
        "gamma@example.com",
    ]

    assert pcli.provider_command("agy", ["swap", "2", "3", "--json"], "cswap") == 0
    capsys.readouterr()
    assert [acc.label for acc in store.roster()[0]] == [
        "beta@example.com",
        "gamma@example.com",
        "alpha@example.com",
    ]

    assert pcli.provider_command("agy", ["alias", "work", "--unset", "--json"], "cswap") == 0
    assert json.loads(capsys.readouterr().out)["alias"] is None


def test_agy_disable_enable_priority_threshold_and_auto_decide(monkeypatch, tmp_path, capsys):
    root = tmp_path / ".cswap"
    _seed_agy(monkeypatch, root, "a@example.com", "b@example.com", active_email="a@example.com")

    assert pcli.provider_command("agy", ["disable", "2", "--json"], "cswap") == 0
    assert json.loads(capsys.readouterr().out)["held"] is True

    assert pcli.provider_command("agy", ["enable", "2", "--json"], "cswap") == 0
    assert json.loads(capsys.readouterr().out)["held"] is False

    assert pcli.provider_command("agy", ["priority", "2", "7", "--json"], "cswap") == 0
    assert json.loads(capsys.readouterr().out)["priority"] == 7

    assert pcli.provider_command("agy", ["threshold", "1", "75", "--json"], "cswap") == 0
    assert json.loads(capsys.readouterr().out)["threshold"] == 75.0

    rows = [
        common.ProviderAccountQuota(
            "agy",
            "a@example.com",
            "1",
            True,
            True,
            windows=(common.QuotaWindow("Gemini 5h", 20.0), common.QuotaWindow("Gemini 7d", 80.0)),
            login_ref="a@example.com",
        ),
        common.ProviderAccountQuota(
            "agy",
            "b@example.com",
            "2",
            False,
            True,
            windows=(common.QuotaWindow("Gemini 5h", 90.0), common.QuotaWindow("Gemini 7d", 90.0)),
            login_ref="b@example.com",
        ),
    ]
    decision = codex_auto.decide(rows, threshold=90, policies=load_policies(root, "agy"), provider="agy")
    assert decision.kind == "switch" and decision.target == "b@example.com"

    assert pcli.provider_command("agy", ["threshold", "1", "--unset", "--json"], "cswap") == 0
    assert "threshold" not in json.loads(capsys.readouterr().out)
    assert codex_auto.decide(rows, threshold=90, policies=load_policies(root, "agy"), provider="agy").kind == "no-switch"


def test_agy_switch_rotate_strategy_and_force(monkeypatch, tmp_path, capsys):
    root = tmp_path / ".cswap"
    _, _, live = _seed_agy(
        monkeypatch, root, "a@example.com", "b@example.com", "c@example.com", active_email="a@example.com"
    )
    set_policy(root, "b@example.com", held=True, provider="agy")

    assert pcli.provider_command("agy", ["switch", "--json"], "cswap") == 0
    rotated = json.loads(capsys.readouterr().out)
    assert rotated["account"] == "c@example.com"
    assert rotated["strategy"] == "rotate"
    assert rotated["switched"] is True
    assert live["login"].label == "c@example.com"

    fake_rows = [
        common.ProviderAccountQuota(
            "agy", "a@example.com", "1", False, True,
            windows=(common.QuotaWindow("Gemini 5h", 90.0), common.QuotaWindow("Claude and GPT 5h", 5.0)),
            login_ref="a@example.com",
        ),
        common.ProviderAccountQuota(
            "agy", "b@example.com", "2", False, True,
            windows=(common.QuotaWindow("Gemini 5h", 100.0), common.QuotaWindow("Claude and GPT 5h", 100.0)),
            login_ref="b@example.com",
        ),
        common.ProviderAccountQuota(
            "agy", "c@example.com", "3", True, True,
            windows=(common.QuotaWindow("Gemini 5h", 10.0), common.QuotaWindow("Claude and GPT 5h", 10.0)),
            login_ref="c@example.com",
        ),
    ]
    monkeypatch.setattr(pcli, "collect_quota", lambda *_a, **_k: fake_rows)
    assert pcli.provider_command("agy", ["switch", "--strategy", "best", "--family", "gemini", "--json"], "cswap") == 0
    picked = json.loads(capsys.readouterr().out)
    assert picked["account"] == "a@example.com"
    assert picked["strategy"] == "best"

    monkeypatch.setattr(agy.AgyAccounts, "read_active", lambda self: (_ for _ in ()).throw(common.ProviderError("corrupt")))
    assert pcli.provider_command("agy", ["switch", "3", "--force", "--json"], "cswap") == 0
    forced = json.loads(capsys.readouterr().out)
    assert forced["account"] == "c@example.com" and forced["status"] == "ok"


def test_agy_list_status_plan_pin_and_sessions(monkeypatch, tmp_path, capsys):
    root = tmp_path / ".cswap"
    store, _, _ = _seed_agy(
        monkeypatch, root, "a@example.com", "b@example.com", active_email="a@example.com"
    )
    store.set_alias("a@example.com", "main")
    set_policy(root, "b@example.com", held=True, priority=3, threshold=85, provider="agy")
    assert pcli.provider_command("agy", ["plan", "main", "Ultra 30TB", "--json"], "cswap") == 0
    assert json.loads(capsys.readouterr().out)["account"] == "a@example.com"

    assert pcli.provider_command("agy", ["pin", "--set", "main", "--json"], "cswap") == 0
    assert json.loads(capsys.readouterr().out)["account"] == "a@example.com"
    assert pcli.provider_command("agy", ["pin", "--json"], "cswap") == 0
    pin_data = json.loads(capsys.readouterr().out)
    assert pin_data["pinned"] is True and pin_data["matches"] is True

    monkeypatch.setattr(agy.agy_keyring, "agy_processes", lambda: [(4242, 9999999999.0)])
    assert pcli.provider_command("agy", ["sessions", "--json"], "cswap") == 0
    sess = json.loads(capsys.readouterr().out)["sessions"]
    assert len(sess) == 1 and sess[0]["pid"] == 4242 and sess[0]["alias"] == "main"

    assert pcli.provider_command("agy", ["ls", "--no-quota"], "cswap") == 0
    out = capsys.readouterr().out
    assert "main" in out and "Ultra 30TB" in out and "(held)" in out and "p:3" in out and "th 85%" in out

    monkeypatch.setattr(
        pcli,
        "collect_quota",
        lambda *_a, **_k: [
            common.ProviderAccountQuota(
                "agy", "a@example.com", "1", True, True, plan="Ultra 30TB",
                windows=(common.QuotaWindow("Gemini 5h", 80.0),), login_ref="a@example.com",
            )
        ],
    )
    assert pcli.provider_command("agy", ["status", "--json"], "cswap") == 0
    status_payload = json.loads(capsys.readouterr().out)
    assert status_payload["active"]["alias"] == "main"
    assert status_payload["active"]["plan"] == "Ultra 30TB"
    assert status_payload["totalSaved"] == 2

    assert pcli.provider_command("agy", ["pin", "--release", "--json"], "cswap") == 0
    assert json.loads(capsys.readouterr().out)["released"] is True


def test_agy_map_unmap_run_export_import_and_purge(monkeypatch, tmp_path, capsys):
    root = tmp_path / ".cswap"
    store, _, _ = _seed_agy(
        monkeypatch, root, "a@example.com", "b@example.com", active_email="a@example.com"
    )
    store.set_alias("b@example.com", "dev")
    set_policy(root, "b@example.com", priority=4, threshold=82, provider="agy")
    project_dir = tmp_path / "repo" / "sub"
    project_dir.mkdir(parents=True)

    assert pcli.provider_command("agy", ["map", "dev", str(tmp_path / "repo"), "--json"], "cswap") == 0
    capsys.readouterr()
    monkeypatch.chdir(project_dir)
    launched = []
    monkeypatch.setattr(agy.AgyAccounts, "_run_account", lambda self, acc, args: (launched.append((acc.label, args)) or 0))
    assert pcli.provider_command("agy", ["run", "--", "--version"], "cswap") == 0
    assert launched == [("b@example.com", ["--version"])]

    assert pcli.provider_command("agy", ["unmap", str(tmp_path / "repo"), "--json"], "cswap") == 0
    assert json.loads(capsys.readouterr().out)["removed"] is True

    bundle = tmp_path / "agy-export.json"
    assert pcli.provider_command("agy", ["export", str(bundle)], "cswap") == 0
    capsys.readouterr()
    assert bundle.exists()

    assert pcli.provider_command("agy", ["purge", "--yes", "--json"], "cswap") == 0
    assert json.loads(capsys.readouterr().out)["removed"] == 2
    assert store.saved_roster() == []

    assert pcli.provider_command("agy", ["import", str(bundle), "--json"], "cswap") == 0
    imported = json.loads(capsys.readouterr().out)
    assert imported["imported"] == 2 and imported["skipped"] == 0
    assert store.resolve("dev").label == "b@example.com"
    assert load_policies(root, "agy")["b@example.com"] == Policy(priority=4, held=False, threshold=82.0)

    assert pcli.provider_command("agy", ["import", str(bundle), "--json"], "cswap") == 0
    assert json.loads(capsys.readouterr().out)["skipped"] == 2


def test_codex_login_and_remove_and_top_level_provider_routing(monkeypatch, tmp_path, capsys):
    root = tmp_path / ".cswap"
    monkeypatch.setattr(pcli, "home", lambda: root)
    monkeypatch.setattr(codex.CodexAccounts, "read_active", lambda self: None)
    monkeypatch.setattr("claude_swap.providers.codex.shutil.which", lambda _: "codex")

    def fake_run(cmd, env):
        assert "login" in cmd and "--device-auth" in cmd
        common.write_json(Path(env["CODEX_HOME"]) / "auth.json", _codex_doc("fresh@example.com"))
        return CompletedProcess(cmd, 0)

    monkeypatch.setattr("claude_swap.providers.codex.subprocess.run", fake_run)
    assert pcli.provider_command("codex", ["login", "work", "--device-auth", "--alias", "wk", "--json"], "cswap") == 0
    logged = json.loads(capsys.readouterr().out)
    assert logged["account"] == "work" and logged["alias"] == "wk" and logged["created"] is True

    monkeypatch.setattr(main_cli, "_use_native_tls", lambda: None)
    monkeypatch.setattr(sys, "argv", ["cswap", "remove", "wk", "--provider", "codex", "--yes", "--json"])
    with pytest.raises(SystemExit) as excinfo:
        main_cli.main()
    assert excinfo.value.code == 0
    assert json.loads(capsys.readouterr().out)["account"] == "work"


def test_top_level_antigravity_alias_and_cross_provider_hint(monkeypatch, tmp_path, capsys):
    root = tmp_path / ".cswap"
    _seed_agy(monkeypatch, root, "only-agy@example.com", active_email=None)
    monkeypatch.setattr(common, "home", lambda: root)
    monkeypatch.setattr("claude_swap.providers.common.home", lambda: root)
    monkeypatch.setattr(main_cli, "_use_native_tls", lambda: None)

    monkeypatch.setattr(sys, "argv", ["cswap", "antigravity", "list", "--no-quota", "--json"])
    with pytest.raises(SystemExit) as excinfo:
        main_cli.main()
    assert excinfo.value.code == 0
    rows = json.loads(capsys.readouterr().out)["accounts"]
    assert [r["account"] for r in rows] == ["only-agy@example.com"]

    from claude_swap.exceptions import AccountNotFoundError

    monkeypatch.setattr(
        main_cli.ClaudeAccountSwitcher,
        "remove_account",
        lambda self, ident, assume_yes=False: (_ for _ in ()).throw(
            AccountNotFoundError(f"No account found with identifier: {ident}")
        ),
    )
    monkeypatch.setattr(sys, "argv", ["cswap", "remove", "only-agy@example.com"])
    with pytest.raises(SystemExit) as excinfo:
        main_cli.main()
    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert "No account found" in err
    assert "cswap agy remove only-agy@example.com" in err


def test_agy_switch_next_available_strategy(monkeypatch, tmp_path, capsys):
    root = tmp_path / ".cswap"
    _, _, live = _seed_agy(
        monkeypatch, root, "a@example.com", "b@example.com", "c@example.com", active_email="a@example.com"
    )
    fake_rows = [
        common.ProviderAccountQuota(
            "agy", "a@example.com", "1", True, True,
            windows=(common.QuotaWindow("Gemini 5h", 5.0),), login_ref="a@example.com",
        ),
        common.ProviderAccountQuota(
            "agy", "b@example.com", "2", False, True,
            windows=(common.QuotaWindow("Gemini 5h", 0.0),), login_ref="b@example.com",
        ),
        common.ProviderAccountQuota(
            "agy", "c@example.com", "3", False, True,
            windows=(common.QuotaWindow("Gemini 5h", 60.0),), login_ref="c@example.com",
        ),
    ]
    monkeypatch.setattr(pcli, "collect_quota", lambda *_a, **_k: fake_rows)
    assert pcli.provider_command("agy", ["switch", "--strategy", "next-available", "--json"], "cswap") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["account"] == "c@example.com"
    assert out["strategy"] == "next-available"
    assert live["login"].label == "c@example.com"


def test_external_card_renders_number_alias_and_policy_badges():
    from claude_swap.tui import widgets

    acc = external.ExternalAccount(
        source="agy",
        account="a@example.com",
        active=True,
        plan="Ultra",
        product="agy",
        number="2",
        alias="main",
        held=True,
        priority=5,
        threshold=85.0,
        windows=(external.ExternalWindow("Claude 5h", 10.0),),
    )
    header = widgets.external_card_text(acc, 140, prefix="agy").plain.splitlines()[0]
    assert header.startswith(" 2  main (a@example.com)")
    assert "(held)" in header and "p:5" in header and "th 85%" in header and "Ultra" in header


@pytest.mark.asyncio
async def test_tui_dashboard_and_quota_manage_agy_accounts(monkeypatch, tmp_path):
    from textual.widgets import DataTable, ListView, Static

    from claude_swap.tui import quota as tui_quota
    from claude_swap.tui.modals import ConfirmModal
    from claude_swap.tui.widgets import MenuItem
    from tests.test_tui import FakeSwitcher, make_account, make_app, menu_select, settle

    root = tmp_path / ".cswap"
    store, _, _ = _seed_agy(monkeypatch, root, "a@example.com", "b@example.com", active_email="a@example.com")
    monkeypatch.setattr("claude_swap.providers.common.home", lambda: root)
    monkeypatch.setattr(tui_quota, "home", lambda: root)

    fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
    app = make_app(fake)
    async with app.run_test(size=(110, 34)) as pilot:
        await settle(pilot)
        await menu_select(pilot, "disable-menu")
        menu = app.screen.query_one("#menu", ListView)
        labels = [item.query_one(Static).render().plain for item in menu.query(MenuItem)]
        assert any("[agy] 2  b@example.com" in lbl for lbl in labels)
        await menu_select(pilot, "provider-disable:agy:b@example.com")
        await settle(pilot)
        assert load_policies(root, "agy")["b@example.com"].held is True

        await menu_select(pilot, "remove-menu")
        await menu_select(pilot, "provider-remove:agy:b@example.com")
        assert isinstance(app.screen, ConfirmModal)
        await pilot.press("y")
        await settle(pilot)
        assert [acc.label for acc in store.saved_roster()] == ["a@example.com"]


@pytest.mark.asyncio
async def test_tui_quota_screen_hold_and_remove_agy(monkeypatch, tmp_path):
    from claude_swap.tui import quota as tui_quota
    from claude_swap.tui.modals import ConfirmModal
    from tests.test_tui import FakeSwitcher, make_account, make_app, settle

    root = tmp_path / ".cswap"
    store, _, _ = _seed_agy(monkeypatch, root, "a@example.com", "b@example.com", active_email="a@example.com")
    monkeypatch.setattr(tui_quota, "home", lambda: root)
    monkeypatch.setattr(tui_quota, "invalidate_quota", lambda _: None)
    monkeypatch.setattr(
        tui_quota,
        "collect_quota",
        lambda **_: [
            common.ProviderAccountQuota("agy", acc.label, acc.number, acc.active, True, login_ref=acc.login.identity)
            for acc in store.saved_roster()
        ],
    )
    app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
    async with app.run_test(size=(110, 34)) as pilot:
        await settle(pilot)
        await pilot.press("p")
        await settle(pilot)
        await pilot.press("down", "d")
        await settle(pilot)
        assert load_policies(root, "agy")["b@example.com"].held is True
        await pilot.press("D")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmModal)
        await pilot.press("y")
        await settle(pilot)
        assert [acc.label for acc in store.saved_roster()] == ["a@example.com"]


@pytest.mark.asyncio
async def test_tui_watch_screen_holds_and_removes_agy_item(monkeypatch, tmp_path):
    from textual.widgets import ListView

    from claude_swap.tui.dashboard import WatchScreen
    from claude_swap.tui.modals import ConfirmModal
    from claude_swap.tui.widgets import ExternalItem
    from tests.test_tui import FakeSwitcher, make_account, make_app, settle

    root = tmp_path / ".cswap"
    store, _, _ = _seed_agy(monkeypatch, root, "a@example.com", "b@example.com", active_email="a@example.com")
    monkeypatch.setattr("claude_swap.providers.common.home", lambda: root)
    monkeypatch.setattr(external, "get_backup_root", lambda: tmp_path)
    src = external.Source("agy", title="Antigravity", providers=("agy",))
    monkeypatch.setattr(external, "load_sources", lambda path=None: [src])
    ext_rows = [
        external.ExternalAccount("agy", "a@example.com", active=True, switchable=True, number="1"),
        external.ExternalAccount("agy", "b@example.com", active=False, switchable=True, number="2"),
    ]
    monkeypatch.setattr(external, "stored", lambda s: list(ext_rows))
    monkeypatch.setattr(external, "fetch", lambda s, force=False: list(ext_rows))
    monkeypatch.setattr(quota, "invalidate_quota", lambda *_a, **_k: None)

    app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
    async with app.run_test(size=(110, 34)) as pilot:
        await settle(pilot)
        await pilot.press("w")
        await settle(pilot)
        assert isinstance(app.screen, WatchScreen)
        await pilot.press("s")
        await pilot.pause()
        listview = app.screen.query_one("#accounts", ListView)
        target_index = next(
            i for i, child in enumerate(listview.children)
            if isinstance(child, ExternalItem) and child.acc.account == "b@example.com"
        )
        listview.index = target_index
        await pilot.pause()
        await pilot.press("d")
        await settle(pilot)
        assert load_policies(root, "agy")["b@example.com"].held is True

        await pilot.press("s")
        await pilot.pause()
        listview.index = target_index
        await pilot.pause()
        await pilot.press("x")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmModal)
        await pilot.press("y")
        await settle(pilot)
        assert [acc.label for acc in store.saved_roster()] == ["a@example.com"]


@pytest.mark.asyncio
async def test_auto_screen_threshold_adjust_updates_companion(monkeypatch, tmp_path):
    from claude_swap.providers import companion
    from claude_swap.tui import autoview
    from tests.test_tui import FakeSwitcher, make_account, make_app, settle

    class StubEngine:
        def __init__(self, switcher, settings, on_event, *, dry_run=True):
            self.dry_run = dry_run
            self.demoted_from_live = False
            self.threshold = settings.threshold

        def run_loop(self):
            return 0

        def stop(self):
            pass

        def wake(self):
            pass

        def apply_threshold(self, value):
            self.threshold = value

    monkeypatch.setattr(autoview, "AutoSwitchEngine", StubEngine)
    monkeypatch.setattr(companion.ProviderAuto, "start", lambda self: None)
    app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
    async with app.run_test(size=(100, 34)) as pilot:
        await settle(pilot)
        await pilot.press("g")
        await settle(pilot)
        initial = app.screen._companion.threshold
        await pilot.press("t", "right", "right")
        await pilot.pause()
        assert app.screen._companion.threshold == initial + 2.0
