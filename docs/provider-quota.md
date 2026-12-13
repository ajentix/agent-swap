# Provider quota and accounts

```sh
cswap quota
cswap quota --provider agy --provider codex --json --refresh
```

The table shows remaining quota, the active login (`*`), and reset times in KST. JSON has `schemaVersion` and an `accounts` array. Each row includes `provider`, `account`, `number`, `active`, `switchable`, `plan`, `windows`, `status` and `error`. Windows include `name`, `remaining_pct`, UTC `resets_at` and `disabled`. When Codex blocks a login, the window at its limit reads `remaining_pct` 0 and the other window keeps its own figure; `disabled` is set only when the block has no window at its limit to explain it. Missing values are `null`. `cswap list --json` still uses the Claude list schema.

Watch, quota, and Codex auto-switch share provider readings in `~/.cswap/quota_cache.json` (60 seconds by default; 300 seconds for Antigravity, with automatic backoff on HTTP 429/5xx; 120 seconds for Google AI Ultra). `--refresh` requests a fresh reading when no other collector holds the provider's claim and no `Retry-After` is active. Each account retains its own measurement time. The table shows read and retry times in KST. JSON adds Unix times `fetched_at` and `retry_at`, and the upstream `http_status` when available. Claude quota also reuses recent usage-endpoint readings and account backoff from the native Claude store. The direct quota collector calls usage endpoints, Antigravity's `/usage` command, or `omp usage --provider google-ai-ultra --json` for Google AI Ultra.

## Login diagnostics

```sh
cswap doctor
cswap doctor --provider codex --provider opencode-go --live --json
```

Without `--live`, doctor reads local credentials and reports their source, known expiry, configuration problems, and sign-in steps. `--live` also checks subscription access using usage endpoints and Antigravity's isolated `/usage` command. API-key Codex logins and inference-only Claude setup tokens have no subscription usage API access.

## Reset credits

Claude, ChatGPT Codex, and z.ai GLM subscriptions show a **Reset credits** row when the provider reports a balance. The time in that row is the next credit expiration in KST. A missing balance appears as `reset_credits: null` in quota JSON. Kimi Coding and OpenCode Go show the renewal times reported by their usage endpoints.

```sh
cswap quota --provider claude --provider codex --refresh
cswap reset claude 2 --list
cswap reset claude 2
cswap reset codex personal --list --json
cswap reset codex personal --credit 2
cswap reset zai-glm CodexBar --list
cswap reset zai-glm CodexBar --credit 1
```

In the TUI, open **All Providers Quota**, select an account and press `x`. Highlight a credit to see the limits it clears and whether it can be used now. Held credits show the known condition, such as reaching a usage limit or waiting for a cooldown. The screen also shows credits left and any previous request that can be retried. Press Enter on an available credit to review the account and affected limits before confirming. For scripts, `--yes` confirms the selected credit and `--json` prints the outcome. CLI credit numbers refer to the live order shown by `--list`.

- **Claude** shows the windows the grant clears, such as Fable, account-wide windows, or an explicitly all-limits grant. Claude chooses which grant is eligible next and may require reaching a limit or waiting out a cooldown.
- **Codex** shows each available credit and its expiration. With no explicit choice, it picks the earliest available expiration.
- **z.ai GLM** shows separate 5-hour and weekly counts for personal plans. Each use request targets exactly one pack and the limit designated by the provider.

After a reset, the provider's quota cache is invalidated. If the outcome is unknown, inspect the request in the TUI or with `--list`. For 24 hours, the TUI and `--retry` resend the same credit and request ID. Pending records live in `~/.cswap/reset_requests/`. The credit identifier is removed when the outcome is settled.

Protocol references include [OpenAI Codex's reset client](https://github.com/openai/codex/blob/main/codex-rs/backend-client/src/client/rate_limit_resets.rs), [Claude redemption in Sub2API](https://github.com/Wei-Shaw/sub2api/blob/main/backend/internal/service/claude_reset_redeem.go), [z.ai pack operations in MaxPool](https://github.com/2solarmax/maxpool/blob/HEAD/src/zai-reset-cards.js), and [OpenCodex's retry fix](https://github.com/lidge-jun/opencodex/pull/3919).

## Local accounts

After signing in with the provider CLI, save the login. Repeat after signing in to another account, or sign in directly inside an isolated scratch profile with `login`.

```sh
cswap agy add [--alias main]
cswap agy login [--alias work]
cswap codex add [personal] [--alias work]
cswap codex login [personal] [--device-auth] [--alias work]
cswap agy list [--refresh] [--usable-first] [--no-quota] [--json]
cswap agy status [--refresh] [--json]
cswap agy switch [account] [--strategy best|next-available] [--family gemini|claude] [--force] [--json]
cswap agy remove <account> [--yes] [--json]
cswap agy disable <account>
cswap agy enable <account>
cswap agy alias [account] [name | --unset]
cswap agy priority [account] [tier | --unset]
cswap agy threshold [account] [pct | --unset]
cswap agy swap <a> <b>
cswap agy move <a> <slot>
cswap agy plan [account|*] [name | --unset]
cswap agy map [account] [path]
cswap agy unmap [path]
cswap agy run [account] -- --version
cswap agy sessions [--json]
cswap agy pin [--set <account> | --check | --release] [--json]
cswap agy doctor [--live] [--json]
cswap agy export <path|-> [--account <account>]
cswap agy import <path|-> [--force] [--json]
cswap agy purge [--yes] [--json]
```

Every `agy` command (except `sessions` and `pin`) works identically under `cswap codex ...`, and top-level account commands also accept `--provider agy|codex` (for example `cswap remove 4 --provider agy --yes`). Aliases `ls=list`, `rm=remove`, and `antigravity=agy` are supported.

Antigravity uses Credential Manager on Windows and Keychain on macOS. Saved logins live in `~/.cswap/agy/`. Accounts under `~/.nova/agy/` are also discovered, and `cswap agy remove` removes matching backups from both locations together with the account's alias, policy, directory mappings, plan override, and active pin. Antigravity quota is read over HTTP from the endpoint agy's `/usage` uses, with each login's saved access token. When that token has expired or is refused, cswap asks the agy CLI once in an isolated temporary home, which also renews the token, so the CLI starts about once an hour per account. Those CLI checks run at most two at a time, and on Windows one is skipped below 1 GiB of available RAM.

Codex uses the direct CLI login in `~/.codex/auth.json` and saves profiles in `~/.cswap/codex/`. Use file-based Codex authentication for this workflow. ChatGPT OAuth logins have subscription quota. API-key logins can be saved and switched and show quota as unavailable.

When a saved Codex login is more than 8 days past its last refresh, nearly expired, or returns 401 to a usage request, cswap can refresh it after verifying its account identity. Refresh, activation, and a scoped run of the same login wait for each other. The live login remains under Codex CLI's control. For an expired saved login, sign in with `codex` and run `cswap codex add` again. The `codex auto --dry-run` command only reads usage.

### Automatic Codex and Antigravity switching

```sh
cswap codex auto                        # check every 60s, switch before a limit
cswap agy auto                          # the same for saved Antigravity logins
cswap agy auto --family gemini          # watch only the Gemini group (or claude: Claude and GPT)
cswap codex auto --threshold 85         # 5-hour line
cswap codex auto --weekly-threshold 97  # weekly line (default: the same)
cswap codex auto --once --json          # one check for a scheduler; exit 0 switched, 1 error, 2 nothing, 3 blocked
cswap codex auto --once --dry-run --json
cswap codex policy                      # list each login's priority and hold
cswap codex policy personal --priority 5
cswap codex policy personal --hold
cswap codex policy personal --release
cswap agy policy 2 --priority 5         # agy takes the same policy commands
cswap agy policy --family gemini        # persist default group(s) watched by cswap auto (all = both)
```

`agy auto` takes every `codex auto` option. Antigravity reports a 5-hour and a weekly window for Gemini and for Claude and GPT; by default a window in either group at its line moves the login, `--family` overrides that for one run, and `cswap agy policy --family` saves the default used by both `cswap auto` and `cswap agy auto`. Held inactive accounts skip the CLI fallback when their access token expires or is refused. Each CLI fallback runs `agy usage --json` (or `-p /usage` on older CLIs), so an account whose token has expired is not read, and nothing switches to it, while less than 1 GiB of RAM is available on Windows. A running agy session keeps its login. Restart it to use the new one.

An agy that started on another login writes that login back to the keyring each time it refreshes its token, about once an hour. cswap remembers the agy login it last installed (`switch`, `auto`, or `s` in `cswap watch`), and while `cswap watch` or `cswap agy auto` runs it puts that login back within seconds and says so. The login that was written back keeps its refreshed token in its saved file. Signing in to an account cswap has not saved releases the pin.

The Antigravity heading in `cswap watch` counts the agy processes running and the account each holds: the one cswap installed last before it started, or "from before cswap's record" for an older one. Those older ones are the sessions that may write a login back.

### Codex reset credits on a block

```sh
cswap codex autoreset --on       # spend a reset credit when the active login is blocked
cswap codex autoreset --off
cswap codex autoreset --dry-run  # what a check would do now, without redeeming
cswap codex autoreset            # one check now
```

The policy is off until `--on`. When on, `cswap watch` (after each new Codex reading) and `cswap auto` (every pass) redeem one credit when the active login is blocked by its 5-hour or weekly limit, no other saved login has quota left, and the block would last more than 15 minutes. A block is paid once at most: a later reading that still shows it, another process or another check does not pay again, and an outcome left unknown is retried with the same request. A named model's own limit does not count. Each attempt is a line in `~/.cswap/codex/auto-resets.jsonl`, and the watch and the `cswap auto` log show it once. A credit resets the ChatGPT account, so every machine signed in to it is unblocked.

An account on hold is excluded from automatic selection and can still be selected manually. Higher priority wins among accounts eligible under the threshold and improvement rules. Ties use remaining quota. Per-account thresholds (`cswap agy threshold <account> <pct>` or `cswap agy policy <account> --threshold <pct>`) override the global threshold for that login. Defaults are priority 0, no hold, and the global threshold. Policy, aliases, slot order, and directory mappings follow the login when its label or slot changes. Dry-run shows each account's status, priority, headroom, and the selected account. A five-minute cooldown follows each automatic switch.

`switch` saves the outgoing login before installing the selected one (unless `--force` is passed). Bare `switch` rotates to the next eligible saved login, and `--strategy best` or `--strategy next-available` picks by remaining quota. `run` launches the CLI with a temporary profile and passes it the arguments after `--`; omitting the account uses the current directory's mapping from `map`. Stashed files contain credentials and should be kept private. In the Textual quota screen (`p`), use `r` to refresh, arrows and Enter to switch, `d` to hold or release, `Delete`/`D` to remove a saved login, `a` to save the active login, `x` for reset credits, or the displayed number keys for the first nine inactive switchable accounts.

## Coding plans

Use the `KIMI_CODING_API_KEY`, `ZAI_API_KEY` and `OPENCODE_GO_API_KEY` environment variables, or put account definitions in `~/.cswap/providers.toml`. A provider can have multiple named tables. `api_key_env` names an environment variable. `api_key` can hold the value directly in a private config file. OpenCode Go can also use `session_env`, `session` or the `OPENCODE_GO_SESSION` environment variable for its `x-opencode-session` header.

When a provider has no explicit configuration, `cswap` checks existing CodexBar and OpenCode logins, then the managed Kimi CLI configuration for Kimi Coding, and finally `omp` (`omp token`) for Kimi Coding and z.ai GLM. These credential stores are read-only. A provider without a key shows `unconfigured`.

```toml
[kimi-coding.personal]
api_key_env = "KIMI_CODING_API_KEY"

[zai-glm.personal]
api_key_env = "ZAI_API_KEY"

[opencode-go.personal]
api_key_env = "OPENCODE_GO_API_KEY"
session_env = "OPENCODE_GO_SESSION"
```

Coding-plan rows are usage-only. HTTP errors appear in the affected row.

On Windows, install over the existing `cswap` tool from PowerShell and check the three plans together:

```powershell
uv tool install --force 'git+https://github.com/ajentix/claude-swap.git@main'
cswap quota --refresh --provider kimi-coding --provider zai-glm --provider opencode-go
```

The install uses the existing Claude account store for that Windows user. Antigravity and Codex read that user's active native logins. A subscription is discoverable when its key is available in an environment variable, in `providers.toml`, or in a supported local credential store.

When OMP returns no Google meter, the account status is `unknown` or `blocked` during an active OMP login cooldown. The `google-ai-ultra` third-party monthly pool is separate from Antigravity's 5h/7d weekly pool. Using OMP's local sticky-session cache, logs, and session JSONL files (up to 31 days), each unmetered login shows its own latest third-party monthly 429 or latest successful turn along with local API-equivalent spend and request count (including cache reads, reset after recovery from a 429); unattributed logs fall back to the most recent 24-hour provider warning. Neither cooldown expiry nor OAuth relogin expiry indicates the monthly reset.
