# Hosted insta-manager (Vercel) — deploy checklist

What you get: a remote MCP server that Claude (claude.ai and the mobile app) can add as a **custom connector**.
Claude gives it a Google Drive video link, a caption and a time; the server stores the job in Postgres and a
Vercel cron posts it to Instagram — with your computer off.

```
Claude (claude.ai / app) --MCP over HTTPS--> /s/<MCP_SECRET>/mcp  (Vercel, this repo)
                                                |-- jobs in Postgres (Neon)
Vercel Cron --every 5 min--> /api/run-due  --> downloads the video from Drive --> Instagram Graph API
```

## 0. Before you start (do this once)
- **Reset your Meta App Secret and revoke the tokens you pasted in chat**, then re-run the token exchange yourself
  (`insta-manager auth exchange --token ...`). Anything pasted into a chat should be treated as exposed.
- Run `python hosted/prepare_env.py`. It writes `~/.insta-manager/vercel-env.txt` (INSTA_ACCOUNTS, MCP_SECRET,
  CRON_SECRET) **without printing them**. You will paste these into Vercel yourself.

## 1. Vercel project
1. Push this branch to GitHub (or merge it), then Vercel → **Add New → Project** → import the `insta-manager` repo.
2. Root Directory: the repo root. Framework preset: **Other** (or FastAPI if it asks). The entrypoint is `app.py`.
3. **Storage → Create → Neon (Postgres)** and connect it to the project. That adds `DATABASE_URL` for you.
4. **Settings → Environment Variables**: add `INSTA_ACCOUNTS`, `MCP_SECRET`, `CRON_SECRET` from `vercel-env.txt`
   (mark them **Sensitive**). Optional: `INSTA_MANAGER_API_VERSION` (default v21.0), `HOSTED_MAX_LATE_MINUTES`
   (default 360), `HOSTED_MAX_VIDEO_MB` (default 100).
5. Deploy. Open `https://<project>.vercel.app/health` → `{"ok": true}`.

Vercel installs from `[project] dependencies` in `pyproject.toml` (not extras, not requirements.txt), so `mcp` and `psycopg` are listed there.
add `hosted` to the dependencies (`pip install ".[hosted]"`) or move `mcp` and `psycopg[binary]` into
`[project] dependencies`.

## 2. What triggers the posting
Vercel's free (Hobby) plan may only allow a cron once a day, so the 5-minute trigger is a **GitHub Actions**
workflow (`.github/workflows/run-due.yml`) that calls `/api/run-due`. `vercel.json` keeps one daily cron as a backup.
In the GitHub repo: **Settings -> Secrets and variables -> Actions -> New repository secret**, add:
- `RUN_DUE_URL` = `https://<project>.vercel.app/api/run-due`
- `CRON_SECRET` = the same value you put in Vercel

Then Actions -> **run-due** -> **Run workflow** once to test (it should print `HTTP 200`).
Notes: GitHub may delay scheduled runs by several minutes, and pauses scheduled workflows on a repo with no activity
for 60 days (a commit or a manual run wakes it). On Vercel Pro you can instead set `"schedule": "*/5 * * * *"` in
`vercel.json` and delete the workflow. Posts go out on the first run after their time, so expect up to ~5-15 minutes
of delay. Jobs more than `HOSTED_MAX_LATE_MINUTES` late are marked **missed** and never posted (so a long outage
cannot dump a pile of old reels at once).

## 3. Connect Claude
claude.ai → Settings → **Connectors → Add custom connector** → URL:

`https://<project>.vercel.app/s/<MCP_SECRET>/mcp`

The secret is part of the URL, so **treat the URL like a password**. To rotate it, change `MCP_SECRET` in Vercel,
redeploy, and re-add the connector. (Claude Code can use `/mcp` with an `Authorization: Bearer <MCP_SECRET>` header.)

## 4. Google Drive videos
For each video: Drive → **Share → General access → Anyone with the link → Viewer**, then copy the link. The server
downloads it itself at posting time. Files must be MP4/MOV, ≤ `HOSTED_MAX_VIDEO_MB`. Very heavy repeated downloads
can hit Google's per-file quota (then the job fails with a clear message).

## 5. First test
Ask Claude: “list my Instagram accounts”, “check this Drive link: …”, then schedule **one** reel on the secondary
account a few minutes ahead (dry run first, then confirm). Watch it appear under `schedule_list` as `done`.

## Connect accounts with Instagram Login (no Facebook Page) - branch feature/ig-login-oauth
1. Meta app -> Add product **Instagram** -> **API setup with Instagram login**. Copy that product's **Instagram app ID and secret**
   (they differ from the app's main ID/secret) and add them in Vercel as `IG_APP_ID` and `IG_APP_SECRET`.
2. In the same screen add this **OAuth redirect URI**: `https://<project>.vercel.app/connect/callback`.
3. Run `python hosted/prepare_env.py` and paste the new `TOKEN_ENC_KEY` into Vercel (Sensitive). Optional: `PUBLIC_BASE_URL`.
4. While the app is in development mode, add each Instagram account as an app **Instagram Tester** (and accept the invite in Instagram).
5. Ask Claude for `connect_instagram_link`, open it, approve. The account then shows in `list_accounts` (login: instagram).
Tokens last ~60 days; the daily cron refreshes any within 7 days of expiry. `disconnect_account` deletes one.
Accounts must be Business or Creator. Not yet verified against live Instagram: the resumable upload endpoint for these tokens.

## Tools
`list_accounts`, `publishing_limit`, `check_drive_link`, `schedule_reel`, `schedule_list`, `schedule_cancel`,
`publish_reel_now`, `run_due_now`, `connect_instagram_link`, `disconnect_account`, `account_insights`, `media_insights`, `list_comments`.
Anything that posts or changes state is a dry run unless `confirm=true`.

## Limits and known gaps
- Not yet tested against a real Drive file or a real Vercel deployment (everything else is covered by tests and a
  local end-to-end run over HTTP with the official MCP client).
- Function time limit: set to 300 s in `vercel.json`; a Reel normally finishes in about a minute.
- The Instagram AI label cannot be set through the API; turn it on in the app if you want it.
- The secret in the URL can appear in Vercel's request logs. Keep the project private.
