# Runbook

How to set the system up, switch it, check it and undo a change. All commands run in Git Bash, in the folder of the repository unless a line says otherwise. No secret is shown while you type it, and none goes into a file or into the history of the shell. The one exception is the key of the GitHub App, which a browser downloads and step 3 removes.

You need Git for Windows (with Git Bash, `curl` and `openssl`), `gh` after `gh auth login`, `uv`, Node 22.19 or newer, `pnpm`, and `claude` for the last section. `<name> --version` shows whether one is there.

Many commands below use these two small functions. The first asks for a value without showing it. The second creates a login of the database with a new password and gives its address to the command after `--`, so that nobody sees it. Paste both once into every new window:

```sh
hidden() { local value; read -rsp "$1: " value; echo >&2; printf %s "$value"; }
new_login() {
  FA_DATABASE_OWNER_URL="$(hidden 'Address of the owner of the database')" \
    uv run python -m freelancer_agent.store.login "$@"
}
```

The owner of the database can do everything, also approve. Its address stays in your password manager. This computer gets it only for the length of one command.

## What runs where

| Part | Where | Holds |
|---|---|---|
| `hourly.yml`: finds, rates, drafts, sends cards | GitHub Actions, environment `runner` | Freelancer token, model keys, Telegram token, a login of `fa_drafter` |
| `telegram-event.yml`: records what you decide, then submits | GitHub Actions, environment `approver` for the first job, `runner` for the second | Telegram token and a login of `fa_approver` in `approver` |
| `mcp-dispatch.yml`: sends missing cards, submits a bid that waited | GitHub Actions, environment `runner` | As the hourly run |
| `telegram-relay` | Cloudflare Worker, folder `worker/` | Two webhook secrets, your Telegram id, the key of its GitHub App |
| Tools for Claude Code | This computer | A login of `fa_mcp`, a GitHub token |
| Database | Neon | Everything that must survive a run |

## Switches

These are variables of the **repository**, not of an environment. Only the exact words `true` and `false` count.

| Variable | Safe, also when not set | Live |
|---|---|---|
| `AGENT_ENABLED` | `false`: nothing runs by itself, nothing is submitted | `true`: the hourly run starts |
| `DRY_RUN` | `true`: the buttons of the cards do nothing, nothing is submitted | `false`: the buttons work |
| `SUBMIT_ENABLED` | `false`: approvals are kept, nothing is submitted | `true`: an approved bid is sent |

A bid is sent only when all three are live.

A bid that waited, after a pause or a job that died, is sent by the workflow `mcp-dispatch`. Your tap on Resume starts it, and the hourly run starts what is still left.

**Stop everything now:** `gh variable set AGENT_ENABLED --body false`. A submit that already runs is not stopped by it. Your taps are still carried out, but no bid goes out.

**Pause from the phone:** send `/pause` to the bot and tap the button of its answer. `/resume` works the same way, and `/status` shows where things stand.

## First setup

Do the steps in this order and leave all three switches safe until check 8 below.

### 0. Accounts and values

Get these first and keep them in your password manager.

1. **Database.** Create a project at Neon and copy the address of the owner of the database, the direct one without `-pooler`. Then create the tables and the groups `fa_drafter`, `fa_approver`, `fa_mcp` and `fa_maintenance`. A later release with a new migration needs the last command again:

   ```sh
   uv sync
   FA_DATABASE_OWNER_URL="$(hidden 'Address of the owner')" uv run python -m freelancer_agent.store.migrate upgrade
   ```

2. **Telegram.** Send `/newbot` to `@BotFather` and keep the token. Your own user id is a number. A bot such as `@userinfobot` tells you yours.
3. **Freelancer and models.** A token of your Freelancer account, and one key each at Anthropic, OpenAI and Google (Gemini). Set a monthly limit at each model provider if it offers one.
4. **Monitor.** It tells you when the hourly run stops, which nothing else would notice. Create a check at a service that gives you an address to ping, for example healthchecks.io: schedule `17 7-22 * * *`, time zone Europe/Belgrade, grace time 3 hours. Its address is `FA_HEARTBEAT_URL`. Dry runs work without it.

### 1. GitHub environments

Create `runner` and `approver` under Settings, Environments. In each, choose **Selected branches and tags** and add one rule: ref type **Branch**, name `main`. There must be no secret at the level of the repository: `gh secret list` shows nothing.

```sh
for name in FA_OWNER_CHAT_ID FA_TELEGRAM_BOT_TOKEN FA_FREELANCER_TOKEN \
  FA_ANTHROPIC_API_KEY FA_OPENAI_API_KEY FA_GEMINI_API_KEY
do hidden "$name" | gh secret set "$name" --env runner; done
hidden FA_HEARTBEAT_URL | gh secret set FA_HEARTBEAT_URL --env runner   # Leave this line out until the monitor exists.
for name in FA_OWNER_CHAT_ID FA_TELEGRAM_BOT_TOKEN
do hidden "$name" | gh secret set "$name" --env approver; done
```

Each environment gets a database login of its own. Do not create logins in the console of Neon, since those may do far more:

```sh
new_login fa_drafter runner_1 -- gh secret set FA_DATABASE_URL --env runner
new_login fa_approver approver_1 -- gh secret set FA_DATABASE_URL --env approver
```

Each line ends with `The login runner_1 works and its address is kept.`, with its own name. If the command after `--` fails, the login is removed again. Correct the cause and repeat the line.

The chat id is your own Telegram user id. It is a secret only because the logs are public.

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

First choose a neutral subdomain of `workers.dev` in the Cloudflare dashboard under Workers & Pages. It is part of the address, and without one the deploy fails. The first secret creates the Worker.

```sh
cd worker
pnpm install --frozen-lockfile --ignore-scripts
pnpm exec wrangler login
openssl rand -hex 32   # The path secret. Keep both in your password manager,
openssl rand -hex 32   # the header secret, and then clear the window.
for name in GITHUB_APP_CLIENT_ID GITHUB_APP_INSTALLATION_ID OWNER_ID WEBHOOK_PATH_SECRET WEBHOOK_SECRET
do hidden "$name" | pnpm exec wrangler secret put "$name"; done
key=~/Downloads/name-of-the-downloaded-file.pem
pnpm exec wrangler secret put GITHUB_APP_PRIVATE_KEY < "$key"
pnpm exec wrangler deploy
rm "$key"
pnpm exec wrangler logout
cd ..
```

`OWNER_ID` is your Telegram user id again.

Do not leave out `rm` and `wrangler logout`, now or after a later deploy. The key, or a login that can replace the Worker, would let any program on this computer pass as the relay. Empty the trash too if you deleted the key by hand. If you ever need another key, make a new one in the app. Turn on two factor sign in at Cloudflare and GitHub.

### 4. The webhook

Tell Telegram where the relay is. Use the address that `wrangler deploy` printed.

```sh
read -rsp 'Bot token: ' bot; echo
read -rsp 'Path secret: ' path; echo
read -rsp 'Header secret: ' header; echo
read -rp 'Address of the Worker, with https:// and no slash at the end: ' worker
{ printf 'url = "https://api.telegram.org/bot%s/setWebhook"\n' "$bot"
  printf 'data-urlencode = "url=%s/telegram/%s"\n' "$worker" "$path"
  printf 'data-urlencode = "secret_token=%s"\n' "$header"
  printf '%s\n' 'data-urlencode = "allowed_updates=[\"message\",\"callback_query\"]"'
  printf '%s\n' 'data = "drop_pending_updates=true"'; } | curl -sS -K -; echo
info=$(printf 'url = "https://api.telegram.org/bot%s/getWebhookInfo"\n' "$bot" | curl -sS -K -)
echo "${info//"$path"/PATH}"
unset bot path header worker info
```

The first answer must say `"ok":true`. The second must name the address, `pending_update_count` 0 and no `last_error_message`.

## Checks before anything is switched on

Go through all of them after the first setup and after every change of a secret or of the relay.

1. **You are answered.** Send `/status` to the bot. The answer comes within about two minutes. The run was started by the app, so this prints its name with `[bot]` at the end:

   ```sh
   gh api 'repos/{owner}/{repo}/actions/workflows/telegram-event.yml/runs?per_page=1' \
     --jq '.workflow_runs[0] | .triggering_actor.login, .html_url'
   ```

   Open the address it prints in a private browser window: the page and its log show neither your message nor a token.
2. **Nobody else can start the job, not even you.** Run `gh workflow run telegram-event.yml -f event='{}'`. The run must fail, no submit job may start, and the bot must tell you that a job was started by your account.
3. **A run cannot be repeated by someone else.** Open the run of check 1 on GitHub and choose to run all jobs again. The bot sends the message of check 2 again.
4. **Other branches get nothing.** Whoever can push a branch can change the workflows in it, so only the rule of step 1 protects the secrets. Take the conditions out on a test branch and start one job for each environment:

   ```sh
   git fetch origin && git switch --detach origin/main
   sed -i "s#github.ref == 'refs/heads/main'#true#; s#vars.AGENT_ENABLED == 'true'#true#" \
     .github/workflows/telegram-event.yml .github/workflows/mcp-dispatch.yml
   git commit -am 'test: may another branch use the environments'
   git push origin HEAD:refs/heads/check-branch
   gh workflow run telegram-event.yml --ref check-branch -f event='{}'
   gh workflow run mcp-dispatch.yml --ref check-branch -f task=submit -f draft_id=none
   ```

   Both runs must fail before their first step, with the message that the branch is not allowed to deploy to `approver` and to `runner`. `gh run list --branch check-branch` lists them, and the page of each run has the message. If a step ran, the bot sends you the messages of checks 2 and 9: correct the environments and do the check again. Then go back and remove the branch:

   ```sh
   git switch main
   git push origin --delete check-branch
   ```
5. **Strangers learn nothing.** Both answers must be 200 with an empty body, and no run may start. The first asks without the path, the second with the right path and without the header:

   ```sh
   read -rp 'Address of the Worker, with https:// and no slash at the end: ' worker
   curl -i -X POST "$worker/"
   read -rsp 'Path secret: ' path; echo
   printf 'url = "%s/telegram/%s"\n' "$worker" "$path" | curl -i -X POST -K -
   unset path worker
   gh run list --workflow telegram-event.yml --limit 3
   ```
6. **Nothing of the relay is left on this computer.** `pnpm exec wrangler whoami` in `worker/` says that you are not logged in, and `ls ~/Downloads/*.pem` finds nothing. `uv run keyring del freelancer-agent database_owner_url` must end with `PasswordDeleteError`, since nothing of that name is stored here. If it ends without a word, it has just removed one. That address lay on this disk and still works, so treat it as leaked: do the steps under "If the address of the owner has leaked".
7. **Pause and resume.** Send `/pause`, tap the button, and check with `/status`. Then the same with `/resume`.
8. **Dry run.** Set the switches and, within the active hours of `config/config.yaml` (07:00 to 23:00 in Belgrade), start the hourly run by hand:

   ```sh
   gh variable set DRY_RUN --body true
   gh variable set SUBMIT_ENABLED --body false
   gh variable set AGENT_ENABLED --body true
   gh workflow run hourly.yml
   ```

   Cards arrive that say `TEST RUN` and whose buttons do nothing. A run that finds no fitting project sends none, so this may need a later run.
9. **The job for waiting bids starts and sends nothing by mistake.** With the switches as in check 8, run `gh workflow run mcp-dispatch.yml -f task=submit -f draft_id=none`. The bot must tell you that a submit was started without a valid draft id. The run itself ends red, and that is right.

Before `DRY_RUN` goes to `false`, the monitor must exist and `FA_HEARTBEAT_URL` must be set, or every run stops. Only after all of these checks, and after a look at several days of dry runs: `gh variable set DRY_RUN --body false`, and last of all `gh variable set SUBMIT_ENABLED --body true`.

## When something is reported

| Message | What to do |
|---|---|
| Could not confirm bid for #..., check Freelancer | Look at the project on Freelancer. If your bid is there, nothing is left to do. If not, a later run may still send it, so wait until the draft has expired, 12 hours after it was made. If there is still no bid then, you can bid by hand |
| Bid for #...: not sure if it was sent, or: Bid for #...: it may or may not have arrived, or: An approved bid may or may not have been sent | Do not bid by hand. It is checked again soon, and you are told if it cannot be confirmed |
| Bid for #...: Freelancer refused it | Nothing was placed and it is not tried again. The code in brackets is the answer of Freelancer |
| Bid for #...: your price is no longer allowed | Nothing was sent. Ask Claude Code for a new draft if you still want the project |
| Bid for #...: not what you approved | Stop everything (`gh variable set AGENT_ENABLED --body false`), rotate all database logins, look at the table `audit_log` |
| Bid for #...: ... The card may not show this | The message says what happened. Only the card could not be changed |
| An approved bid was not sent yet: setup | Nothing. It is tried again soon. If it comes again, open the link of the message |
| Your tap or message was not carried out: setup | Send it again, or tap again |
| Bid for #...: the project could not be read | Nothing. It is tried again until the approval expires |
| Freelancer token rejected, or Bid for #...: Freelancer rejected the token | Make a new token and set it in `runner`. A bid that waits is then tried again until its approval expires |
| Hourly run failed: ... | Open the link of the message. The code names the step that failed. The next hourly run tries again |
| No new draft for 48 hours | Look at the skill ids and the filters in `config/config.yaml` |
| Daily LLM budget reached, or Bid allowance could not be read | Nothing. A later run goes on by itself |
| Project search was cut at the configured maximum | Nothing, or narrow the filters in `config/config.yaml` |
| A job was started by ..., not by the Telegram relay | If it was not you, rotate your GitHub tokens and look at the runs |
| A submit was started without a valid draft id | Nothing was sent. If it was not you, rotate your GitHub tokens |
| The card of a new draft may be missing | Nothing. If the draft still waits, the next hourly run in your active hours sends it |
| Draft for project #... was cancelled, or A draft was cancelled, since it cannot be offered | Nothing was submitted. Ask Claude Code for a new one if you still want the project |
| `draft:reply` among the problems of a run | Somebody used the database login of this computer: no program here makes such a draft. It was cancelled. Rotate that login and the GitHub token of this computer |
| A tap or message was not finished | Send `/status`. If the card still has buttons, tap again |
| No sign of life from the monitor | Look at the hourly runs. GitHub turns a schedule off after 60 days without activity in a public repository |

A tap that stays without any effect: `getWebhookInfo` (step 4) shows what Telegram saw, and `pnpm exec wrangler tail` in `worker/` shows a code for each update, for example `token_http_401` for a wrong key or `http_404` for a missing workflow.

## Rotating secrets

Twice a year, and at once if one may have leaked. The Telegram token and the webhook secrets stop working as soon as you change them, and a tap in between is lost without a message. Change them while `AGENT_ENABLED` is `false`, and tap again if a card still has its buttons. For all others the old one works until you remove it in the last step.

| Secret | How |
|---|---|
| Key of the GitHub App | New key in the app, set it as in step 3, do check 1, delete the old key in the app |
| Webhook secrets | New values as in step 3, then step 4 at once |
| Telegram token | `/revoke` at BotFather, set it in `runner` and `approver` as in step 1, then step 4 |
| Freelancer token, model keys | New one at the provider, set it in `runner`, delete the old one after a good run |
| Database logins of GitHub | The lines with `new_login` of step 1 with the next name, such as `runner_2`. After a good run remove the old one in the SQL editor of Neon: `DROP ROLE runner_1;` |
| Database login of this computer | The same with the line of the last section, for example `laptop_2` |
| Owner of the database | New password at Neon, only into your password manager. The logins go on working. After a leak this is not enough: do the steps below |
| Address of the monitor | New check at the service, set `FA_HEARTBEAT_URL` as in step 1, delete the old check |
| GitHub token of this computer | New token as in the last section, also when the old one reaches its end date. Then delete the old one |

If a database login has leaked, take it away **first**, in the SQL editor of Neon. The second line lets the owner end the connections that are still open. Then make the new one and remove the old one.

```sql
ALTER ROLE runner_1 NOLOGIN;
GRANT runner_1 TO CURRENT_USER WITH INHERIT TRUE;
SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'runner_1';
```

**If the address of the owner has leaked**, a new password alone does not help: whoever had it can have made a login of their own, can still be connected, and can have changed any table. Do this in order:

1. Stop everything: `gh variable set AGENT_ENABLED --body false`.
2. The owner can change everything without a trace, so you cannot see whether somebody did. Either go back to a time before the leak, or begin with a new database:
   * **You know since when somebody can have read the address, and Neon can go back that far:** read "Undoing a change" first, since what was written later is lost. Set a new password for the owner at Neon, so that the leaked one stops working at once. Restore the branch `main` to a time before anybody could read the address. The restore can bring the leaked password back, so go on with step 3 right away and set another new one. How far back you can go is in the settings of the project at Neon under "Instant restore". On the free plan it is only a few hours.
   * **In every other case:** make a new project at Neon, do step 0 for the database and the lines with `new_login` of step 1, and change the login of this computer as in the table. Then go on with step 7, and delete the old project after it.
3. Set a new password for the owner at Neon, and put it only into your password manager.
4. In the SQL editor of Neon, end the other connections of the owner and list every login with its groups:

   ```sql
   SELECT pg_terminate_backend(pid) FROM pg_stat_activity
   WHERE usename = CURRENT_USER AND pid <> pg_backend_pid();
   SELECT rolname, ARRAY(SELECT roleid::regrole FROM pg_auth_members WHERE member = r.oid) AS groups
   FROM pg_roles r WHERE rolcanlogin AND NOT rolsuper ORDER BY rolname;
   ```

5. Take away every login of the list except the owner, also your own, since their passwords may be known too. For each one run these four lines with its name in place of `runner_1`:

   ```sql
   ALTER ROLE runner_1 NOLOGIN;
   GRANT runner_1 TO CURRENT_USER WITH INHERIT TRUE;
   SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'runner_1';
   DROP ROLE runner_1;
   ```

6. Make new logins for `runner`, `approver` and this computer as in the table.
7. Before you switch `AGENT_ENABLED` on again, compare your bids on Freelancer with the bids you approved in Telegram, and read every draft that still waits.

If the key of the app may have been stolen: delete it in the settings of the app **first**, then make a new one. Until the new one is set, taps are not carried out and Telegram delivers them again. Look at the runs of the last days, and check that all workflows are still on: `gh workflow list --all`.

A free Cloudflare account serves 100,000 requests a day. If taps stop working and `wrangler tail` shows nothing at all, look at the number of requests in the Cloudflare dashboard. It starts again at midnight UTC.

## Undoing a change

* **Code of the jobs:** revert the pull request. The jobs keep nothing between runs.
* **Relay:** in `worker/` run `pnpm exec wrangler login`, `pnpm exec wrangler rollback` and `pnpm exec wrangler logout`.
* **Turn the relay off:** after this, Telegram sends nothing to the Worker. Approved bids are still sent by the hourly run if the switches are live. Step 4 turns it on again.

  ```sh
  read -rsp 'Bot token: ' bot; echo
  printf 'url = "https://api.telegram.org/bot%s/deleteWebhook"\n' "$bot" | curl -sS -K -; echo
  unset bot
  ```
* **Database:** migrations only add things until a later release, so the code before still works. As a last resort restore the branch `main` at Neon to a time before the change, with `AGENT_ENABLED` at `false`. Everything written after that time is lost, also the record of bids that were sent, so compare with your bids on Freelancer before you switch it on.
* **Before going back past pull request 24, the check for off platform wording:** cancel the waiting drafts that carry the warning `off_platform`, since the older code does not know it.

## Claude Code on this computer

It can read the stored projects and drafts, store a bid that Claude wrote as a draft, and ask GitHub to send its card or a bid you approved. It cannot approve anything.

It needs two secrets in Windows Credential Manager:

* `database_url`: a login of `fa_mcp`, never of another group. The first command below makes one.
* `github_token`: a fine grained token for this repository only, with **Actions** set to **Read and write** and nothing else, and with an end date (<https://github.com/settings/personal-access-tokens/new>). Without it drafts are still stored, and their cards come with the next hourly run.

```sh
new_login fa_mcp laptop_1 -- keyring set freelancer-agent database_url
hidden 'GitHub token' | uv run keyring set freelancer-agent github_token
claude mcp add freelancer --scope user \
  --env "FA_GITHUB_REPOSITORY=$(gh repo view --json nameWithOwner --jq .nameWithOwner)" \
  -- uv --directory "$(cygpath -m "$(git rev-parse --show-toplevel)")" run python -m freelancer_agent.mcp_server
```

To check it, ask Claude Code for the latest projects. A login that may do more than read projects and create drafts is refused with the words `must be the one of fa_mcp`.

The following rules make accidents less likely. They are no protection against somebody who controls the computer, and the design does not count on them. Add them to `permissions.deny` in the settings of the user:

```json
[
  "Bash(cmdkey *)",
  "Bash(vaultcmd *)",
  "Bash(keyring *)",
  "Bash(uv run keyring *)",
  "Bash(uv run python -m freelancer_agent.store.login *)",
  "Bash(gh workflow run telegram-event.yml *)",
  "Bash(gh secret *)",
  "Read(~/**/.env)",
  "Read(~/**/*.pem)",
  "WebFetch(domain:freelancer.com)",
  "WebFetch(domain:www.freelancer.com)"
]
```
