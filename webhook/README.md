# webhook (q7-bot)

Telegram bot on AWS Lambda. Plain messages go to Amazon Bedrock. `/code <task>` runs a Kiro CLI job on
Amazon Bedrock AgentCore and replies with the result and links to the files it made. Every push to
`main` that touches `webhook/**` deploys it through CodePipeline.

## Architecture

```
Telegram ──webhook──> q7-bot Lambda (Function URL)
                        ├─ plain text ──> Bedrock converse ──> reply
                        ├─ /save /list /search /delete /web ──> DynamoDB
                        └─ /code ──async──> kirobot-code-worker Lambda (up to 15 min)
                                              └─> AgentCore runtime kirobot_code (kiro-cli)
                                                    └─> files ──> S3 kirobot-out-* ──> CloudFront
                                              <── reply + file links ──┘
GitHub push ──> CodePipeline q7-bot-pipeline ──> CodeBuild (tests, image, package) ──> CloudFormation q7-bot
```

- Lambda region `ap-southeast-1`; Bedrock chat calls go to `us-east-1` (`BEDROCK_REGION`).
- Infra is CloudFormation: `infra/template.yaml` (the app) and `infra/pipeline.yaml` (CI/CD). Names are parameters.

## Configuration

| What | Where | Notes |
|---|---|---|
| Telegram bot token | SSM SecureString `<prefix>/TELEGRAM_TOKEN` | Read at runtime by both Lambdas |
| Webhook secret | SSM SecureString `<prefix>/WEBHOOK_SECRET` | Made by `set-webhook`; also keys the web UI |
| Allowed chat ID | SSM String `<prefix>/CHAT_ID` | Copied into the Lambda env var `TELEGRAM_CHAT_ID` at deploy |
| Kiro API key | SSM SecureString `<prefix>/KIRO_API_KEY` | Read only by the `/code` runtime |
| Chat model ID | SSM String `<prefix>/MODEL_ID` | Edit any time; applies on the next cold start |

`<prefix>` is `/q7bot` for this deployment. Each role can read only the parameters it needs: the webhook
reads TELEGRAM_TOKEN, WEBHOOK_SECRET and MODEL_ID; the worker reads TELEGRAM_TOKEN; the runtime reads
KIRO_API_KEY. A changed CHAT_ID takes effect on the next pipeline run (it is copied at deploy time).

## Commands

- `/save <text or url> #tags`  store an item (a URL is detected and kept)
- `/list [n]`  newest first (default 10, max 30)
- `/search <words>`  every word must match (case-insensitive)
- `/delete <id>`  remove an item by its 8-character id
- `/web`  one-time sign-in link to the browse site
- `/code <task>`  run a Kiro job; reply to a result with `/code <more>` to continue, `/code end` to close
- `/help`  list the commands (also `/start`)
- Any other text goes to the chat model.

Items live in DynamoDB (`chat` + `id`), kept if the stack is deleted.

## /code (Kiro on AgentCore)

- **Modes.** Plain text always goes to the chat model, so nothing spends Kiro credits by accident.
  `/code <task>` starts a new AgentCore session (one microVM with its own workspace). Replying to a
  `/code` result with `/code <more>` continues in that workspace, so Kiro sees the files it made.
  Reply-to-session mappings are kept for 14 days. Idle sessions end after 30 minutes (2 hours maximum),
  and then the workspace is gone, so a later reply starts fresh.
- **Tools.** The `code` agent (`runtime/agent/code.json`) has file read, file write and web search.
  Shell, web fetch, subagents and MCP are denied, so Kiro writes scripts but cannot run them.
  Rules for Kiro are in `runtime/steering/code.md`.
- **Limits.** Only the configured chat ID. Prompt up to 4000 characters. A job stops after
  `KiroTimeoutSeconds` (600). At most 3 jobs at once (worker reserved concurrency). No retries, so a
  failed job is never run twice.
- **Outputs.** Files created or changed during a job are copied to
  `s3://kirobot-out-<account>-<region>/<job id>/` and linked as `https://<cloudfront domain>/<job id>/<file>`.
  At most 30 files, 5 MB each, 20 MB per job; anything over is listed as "Not published" with the reason.
  Links are public but unguessable (random job id) and expire after 90 days.
- **Served HTML.** CloudFront adds a CSP that blocks `fetch`, forms and external resources, so a
  generated page cannot send data anywhere. A page that loads a library from a CDN will not work; ask
  Kiro to keep everything in one file. Types a browser should not render are served as downloads.
- **The Kiro key.** The runtime reads it from SSM into memory on first use. Kiro has no shell and the
  steering forbids reading secrets, but its file-read tool could still read the process environment if
  a prompt hidden in a web page convinced it to. Keep `/code` limited to your own chat.
- **Image.** CodeBuild builds `runtime/` into ECR `kirobot-code-runtime`, tagged with a hash of that
  folder, so the runtime is rebuilt and updated only when `runtime/` changes. kiro-cli is pinned (version
  and SHA-256) in the Dockerfile.

## Telegram behaviour

- While the model or Kiro works, the bot shows "typing..." (renewed every 4s). No placeholder message is
  sent, so nothing needs cleaning up. `/code` first replies "Working on it", then sends the result later.
- Long replies are split into numbered messages (`[1/3]`, `[2/3]`, ...) at a newline or space. Each part
  is at most 4000 UTF-16 code units, which is how Telegram counts its 4096 limit (an emoji counts as 2).
  Empty parts are never sent. At most 8 parts; anything longer ends with "(output cut: too long)".
- Chat replies that hit the model's 4096-token limit end with "(reply cut: the model reached its length
  limit)". `/code` replies show up to 8000 characters of Kiro's message and end with "(reply cut)" if
  there was more. The files are always complete.
- If Telegram rate-limits a burst (HTTP 429), the bot waits the `retry_after` Telegram asks for (at most
  30s) and retries up to 3 times.
- Replying to any part of a multi-part `/code` result continues that session.
- Link previews are off. `set-webhook` also registers the `/` command menu.

## Web UI (`<function url>/web`)

- Read-only: search box, table, CSV download. It cannot change or delete items.
- Sign-in: `/web` makes a link that works once and expires in 10 minutes. The
  link opens a page with a Sign in button (so link previews cannot use it up).
  Clicking trades it for an 8-hour session cookie (`Secure`, `HttpOnly`,
  `SameSite=Strict`). Used link IDs are kept in the table (`chat = _auth`) and
  removed by TTL.
- Keys: HMAC-SHA256 derived from `<prefix>/WEBHOOK_SECRET`. Rotating that secret
  signs everyone out.
- Output is HTML-escaped, a CSP is set, and CSV cells that start with `=`, `+`,
  `-` or `@` are prefixed with `'` so spreadsheets do not run them.
- Only the configured chat's items are shown.

## Security

- Fails closed: an empty `TELEGRAM_CHAT_ID` means no replies.
- Requests without the correct webhook secret header get 403.
- Each push deploys through a CloudFormation service role that can only touch this bot's named
  resources. The pipeline stack itself is deployed by hand, so a push cannot widen its own permissions.

## Deploy

Pushes to `main` that touch `webhook/**` run CodePipeline. CodeBuild (`buildspec.yml`) runs:

1. `cfn-lint` on both templates and the unit tests.
2. Builds and pushes the runtime image, only if its hash tag is not already in ECR.
3. `aws cloudformation package` (zips `src/`) and `aws cloudformation deploy` of the app stack.

One-time setup, by hand:

1. Put the secrets and the chat ID in SSM (never in git). Use `--cli-input-json` or a shell variable
   so the values stay out of your shell history:
   - `<prefix>/TELEGRAM_TOKEN` (SecureString), from @BotFather
   - `<prefix>/CHAT_ID` (String), your Telegram chat ID
   - `<prefix>/KIRO_API_KEY` (SecureString), a `ksk_...` key from app.kiro.dev
2. Deploy the pipeline stack, using an AVAILABLE CodeConnections GitHub connection whose GitHub App can
   see the repo:
   `aws cloudformation deploy --stack-name q7-bot-pipeline --template-file infra/pipeline.yaml
   --capabilities CAPABILITY_IAM --parameter-overrides GitHubConnectionArn=<arn>`
   (override `AppStackName`, `FunctionName`, `SsmPrefix`, `TableName`, `ResourcePrefix` if they differ).
   Re-deploy it by hand whenever `infra/pipeline.yaml` changes.
3. Push to `main`, or start the pipeline from the console.
4. `python scripts/deploy.py set-webhook` creates `<prefix>/WEBHOOK_SECRET` if missing, registers the
   Function URL with Telegram and sets the command menu. Needed once, or after the URL or menu changes.
   It reads names from `config.local.json` (gitignored; copy `config.example.json`).

## Layout

- `infra/`    `template.yaml` (the app stack) and `pipeline.yaml` (CodePipeline, ECR, deploy roles)
- `src/`      Lambda code: `lambda_function.py` (webhook), `worker.py` (/code), `tgapi.py` (Telegram),
              `store.py` (DynamoDB and SSM), `web.py` (web UI)
- `runtime/`  Kiro container for AgentCore: `Dockerfile`, `server.py`, `agent/code.json`, `steering/code.md`
- `tests/`    offline unit tests: `python -m unittest discover -s webhook/tests` (from the repo root)
- `scripts/`  `deploy.py set-webhook`
- `buildspec.yml`  what CodeBuild runs on each push

## Resource names

`/code` resources use the `ResourcePrefix` parameter (default `kirobot`): worker `kirobot-code-worker`,
runtime `kirobot_code` (AgentCore names cannot contain hyphens), bucket `kirobot-out-<account>-<region>`,
ECR repo `kirobot-code-runtime`, CloudFront `kirobot-out-oac` and `kirobot-out-headers`. The original bot
keeps its names (`q7-bot`, `q7bot-items`, `/q7bot/*`), since renaming would recreate them. The stack
tags every resource `app=kirobot`, so the Tag Editor lists them all.
