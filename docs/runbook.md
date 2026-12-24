# Runbook

How to set the system up, switch it, check it and undo a change. All commands run in Git Bash in the folder of the repository. Commands that ask for a secret do not show it, and none of them puts one into a file or into the history of the shell.

## What runs where

| Part | Where | Holds |
|---|---|---|
| Hourly run, submit job | GitHub Actions, environment `runner` | Freelancer token, model keys, Telegram token, database login `fa_drafter` |
| Decide job | GitHub Actions, environment `approver` | Telegram token, database login `fa_approver` |
| Relay | Cloudflare Worker `telegram-relay` | Two webhook secrets, your Telegram id, the key of its GitHub App |
| Database | Neon | Everything that must survive a run |

## Switches

These are variables of the **repository**, not of an environment. Only the exact words `true` and `false` count.

| Variable | Off | On |
|---|---|---|
| `AGENT_ENABLED` | Nothing runs by itself, nothing is submitted | Hourly run |
| `DRY_RUN` | `true`, or not set: the buttons of the cards do nothing, nothing is submitted | `false` |
| `SUBMIT_ENABLED` | Approvals are kept, nothing is submitted | An approved bid is sent |

A bid that waited, after a pause or a job that died, is sent by the workflow `mcp-dispatch`. The hourly run starts it.

**Stop everything now:** `gh variable set AGENT_ENABLED --body false`. A submit that already runs is not stopped by it. Your taps are still carried out, but no bid goes out.

**Pause from the phone:** send `/pause` to the bot and tap the button of its answer. `/resume` works the same way, and `/status` shows where things stand.

## First setup

Do the steps in this order and leave all three switches off until the checks below have passed.

### 1. GitHub environments

`runner` and `approver` must exist and allow only the branch `main` (Settings, Environments, Deployment branches). There must be no secret at the level of the repository: `gh secret list` shows nothing.

```sh
for name in FA_OWNER_CHAT_ID FA_TELEGRAM_BOT_TOKEN FA_DATABASE_URL FA_FREELANCER_TOKEN \
  FA_ANTHROPIC_API_KEY FA_OPENAI_API_KEY FA_GEMINI_API_KEY FA_HEARTBEAT_URL
do echo "$name"; gh secret set "$name" --env runner; done
for name in FA_OWNER_CHAT_ID FA_TELEGRAM_BOT_TOKEN FA_DATABASE_URL
do echo "$name"; gh secret set "$name" --env approver; done
```

`FA_DATABASE_URL` differs: `runner` gets the login of `fa_drafter`, `approver` that of `fa_approver`. The chat id is your own Telegram user id. It is a secret only because the logs are public.

### 2. The GitHub App of the relay

The relay needs an identity that nobody else has. The decide job refuses every run that somebody else started, you included.

1. Open <https://github.com/settings/apps/new>. Choose a neutral name, since it is visible to everybody. Turn the webhook off.
2. Under repository permissions set **Actions** to **Read and write**. GitHub adds Metadata (read) by itself. Give it nothing else.
3. Allow the installation only on your own account and create the app. Note its **client id**.
4. Make sure the app is not public. Generate a private key. The browser downloads a `.pem` file, which step 3 removes again: whoever has it is the relay for GitHub.
5. Install the app, choose **Only select repositories** and this repository. The number at the end of the address of the installation page is the **installation id**.
6. Tell the decide job whom to accept. The name is the one in the address of the app, followed by `[bot]`:

```sh
gh variable set RELAY_ACTOR --env approver --body 'name-of-the-app[bot]'
```

### 3. The Worker

If Cloudflare asks for a subdomain of `workers.dev`, choose a neutral one. It is part of the address.

```sh
cd worker
pnpm install --frozen-lockfile --ignore-scripts
pnpm exec wrangler login
openssl rand -hex 32   # The path secret. Keep both in your password manager.
openssl rand -hex 32   # The header secret.
for name in GITHUB_APP_CLIENT_ID GITHUB_APP_INSTALLATION_ID OWNER_ID WEBHOOK_PATH_SECRET WEBHOOK_SECRET
do pnpm exec wrangler secret put "$name"; done
pnpm exec wrangler secret put GITHUB_APP_PRIVATE_KEY < /path/to/the-key.pem
pnpm exec wrangler deploy
rm /path/to/the-key.pem
pnpm exec wrangler logout
```

Do not leave out the last two lines, now or after a later deploy. The key, or a login that can replace the Worker, would let any program on this computer pass as the relay. Empty the trash too if you deleted the key by hand. If you ever need another key, make a new one in the app. Turn on two factor sign in at Cloudflare and GitHub.

### 4. The webhook

Tell Telegram where the relay is. Use the address that `wrangler deploy` printed.

```sh
read -rsp 'Bot token: ' bot; echo
read -rsp 'Path secret: ' path; echo
read -rsp 'Header secret: ' header; echo
read -rp 'Address of the Worker, with https://: ' worker
printf 'url = "https://api.telegram.org/bot%s/setWebhook"\n' "$bot" | curl -fsS -K - \
  --json "{\"url\":\"$worker/telegram/$path\",\"secret_token\":\"$header\",\"allowed_updates\":[\"message\",\"callback_query\"],\"drop_pending_updates\":true}"
printf 'url = "https://api.telegram.org/bot%s/getWebhookInfo"\n' "$bot" | curl -fsS -K - | sed "s/$path/PATH/"
unset bot path header worker
```

The second answer must name the address, `pending_update_count` 0 and no `last_error_message`.

## Checks before anything is switched on

Go through all of them after the first setup and after every change of a secret or of the relay.

1. **You are answered.** Send `/status` to the bot. The answer comes within about two minutes, and `gh run list --workflow telegram-event.yml` shows a run started by the app. Open that run in a private browser window: the page and its log show neither your message nor a token.
2. **Nobody else can start the job, not even you.** Run `gh workflow run telegram-event.yml -f event='{}'`. The run must fail, no submit job may start, and the bot must tell you that a job was started by your account.
3. **A run cannot be repeated by someone else.** Open the run of check 1 on GitHub and choose to run all jobs again. The same message must come.
4. **Other branches get nothing.** Push a branch and run the command of check 2 with `--ref` and its name. Both jobs must be skipped.
5. **Strangers learn nothing.** `curl -i -X POST` to the address of the Worker without the path answers 200 with an empty body, and so does the right path without the header. No run starts.
6. **Nothing of the relay is left on this computer.** `pnpm exec wrangler whoami` in `worker/` says that you are not logged in, and `ls ~/Downloads/*.pem` finds nothing.
7. **Pause and resume.** Send `/pause`, tap the button, and check with `/status`. Then the same with `/resume`.
8. **Dry run.** Set `AGENT_ENABLED` to `true`, with `DRY_RUN` still `true` and `SUBMIT_ENABLED` `false`, and start the hourly run by hand: `gh workflow run hourly.yml`. Cards arrive that say `TEST RUN` and whose buttons do nothing.
9. **The job for waiting bids starts and sends nothing by mistake.** With the switches as in check 8, run `gh workflow run mcp-dispatch.yml -f task=submit -f draft_id=none`. The bot must tell you that a submit was started without a valid draft id.

Only after all of these, and after a look at several days of dry runs: `DRY_RUN` to `false`, and last of all `SUBMIT_ENABLED` to `true`.

## When something is reported

| Message | What to do |
|---|---|
| A job was started by ..., not by the Telegram relay | If it was not you, rotate your GitHub tokens and look at the runs |
| Freelancer token rejected | Make a new one and set it in `runner` |
| May or may not have been sent, or may or may not have arrived | Do not bid by hand. The next hourly run checks and tells you |
| Not what you approved, draft cancelled | Switch everything off, rotate all database logins, look at the table `audit_log` |
| A submit was started without a valid draft id | Nothing was sent. If it was not you, rotate your GitHub tokens |
| The card of a new draft may be missing | Nothing. If the draft still waits, the next hourly run in your active hours sends it |
| A draft was cancelled, since it cannot be offered | Nothing was submitted. Ask Claude Code for a new one if you still want the project |
| `draft:reply` among the problems of a run | Somebody used the database login of this computer: no program here makes such a draft. It was cancelled. Rotate that login and the GitHub token of this computer |
| A tap or message was not finished | Send `/status`. If the card still has buttons, tap again |
| No sign of life from the monitor | Look at the hourly runs. GitHub turns a schedule off after 60 days without activity in a public repository |

A tap that stays without any effect: `getWebhookInfo` (step 4) shows what Telegram saw, and `pnpm exec wrangler tail` in `worker/` shows a code for each update, for example `token_http_401` for a wrong key or `http_404` for a missing workflow.

## Rotating secrets

Twice a year, and at once if one may have leaked. The old one stays valid until the last step, so nothing is lost in between.

| Secret | How |
|---|---|
| Key of the GitHub App | New key in the app, set it as in step 3, do check 1, delete the old key in the app |
| Webhook secrets | New values as in step 3, then step 4 at once. Taps in between are delivered again by Telegram only if the relay failed, so tap again if one had no effect |
| Telegram token | `/revoke` at BotFather, set it in `runner` and `approver`, then step 4 |
| Freelancer token, model keys | New one at the provider, set it in `runner`, delete the old one |
| Database logins | New password at Neon, set it in the environment, one login at a time |

If the key of the app may have been stolen: delete it in the settings of the app **first**, then make a new one. Until the new one is set, taps are not carried out and Telegram delivers them again. Look at the runs of the last days, and check that all workflows are still on: `gh workflow list --all`.

A free Cloudflare account serves 100,000 requests a day. If taps stop working and `wrangler tail` shows nothing at all, look at the number of requests in the Cloudflare dashboard. It starts again at midnight UTC.

## Undoing a change

* **Code of the jobs:** revert the pull request. The jobs keep nothing between runs.
* **Relay:** `pnpm exec wrangler rollback` in `worker/`.
* **Turn the relay off:** call `deleteWebhook` the same way as in step 4. Approved bids are still sent by the hourly run if the switches are on.
* **Database:** migrations only add things until a later release, so the code before still works. Restore points are described at Neon under the branch `main`.
* **Before going back past the check for off platform wording (#24):** cancel the waiting drafts that carry the warning `off_platform`, since the older code does not know it.

## Claude Code on this computer

It can read the stored projects and drafts, store a bid that Claude wrote as a draft, and ask GitHub to send its card or a bid you approved. It cannot approve anything.

It needs two secrets in Windows Credential Manager. The commands below ask for them:

* `database_url`: the login of `fa_mcp`, never another one.
* `github_token`: a fine grained token for this repository only, with **Actions** set to **Read and write** and nothing else, and with an end date (<https://github.com/settings/personal-access-tokens/new>). Without it drafts are still stored, and their cards come with the next hourly run.

```sh
uv run keyring set freelancer-agent database_url
uv run keyring set freelancer-agent github_token
claude mcp add freelancer --scope user \
  --env "FA_GITHUB_REPOSITORY=$(gh repo view --json nameWithOwner --jq .nameWithOwner)" \
  -- uv --directory "$(cygpath -m "$PWD")" run python -m freelancer_agent.mcp_server
```

To check it, ask Claude Code for the latest projects. A login that may do more than read projects and create drafts is refused with the words `must be the one of fa_mcp`.

The following rules make accidents less likely. They are no protection against somebody who controls the computer, and the design does not count on them. Add them to `permissions.deny` in the settings of the user:

```json
[
  "Bash(cmdkey *)",
  "Bash(vaultcmd *)",
  "Bash(keyring *)",
  "Bash(gh workflow run telegram-event.yml *)",
  "Bash(gh secret *)",
  "Read(**/.env)",
  "Read(**/*.pem)",
  "WebFetch(domain:freelancer.com)",
  "WebFetch(domain:www.freelancer.com)"
]
```
