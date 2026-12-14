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
                                                    └─> files ──> S3 kirobot-out-* (private)
                                              <── reply + file links ──┘
Browser ──> <bookmarks API>/kiro/<job>/<file> ──> kirobot-apps Lambda (bookmarks sign-in) ──> S3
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
| Chat model ID | SSM String `<prefix>/MODEL_ID` | Set by `/model`; warm Lambdas re-read it within 60s |
| Private file server | SSM Strings `<prefix>/APPS_API_ID`, `APPS_USER_POOL_ID`, `APPS_CLIENT_ID`, `APPS_AUTH_USER` | The agentic-bookmarks API and Cognito sign-in (see /code) |

`<prefix>` is `/q7bot` for this deployment. Each role can read only the parameters it needs: the webhook
reads TELEGRAM_TOKEN, WEBHOOK_SECRET and MODEL_ID and may write only MODEL_ID; the worker reads TELEGRAM_TOKEN;
the runtime reads KIRO_API_KEY. A changed CHAT_ID takes effect on the next pipeline run (it is copied at deploy time).

## Commands

- `/save <text or url> #tags`  store an item (a URL is detected and kept)
- `/list [n]`  newest first (default 10, max 30)
- `/search <words>`  every word must match (case-insensitive)
- `/delete <id>`  remove an item by its 8-character id
- `/web`  one-time sign-in link to the browse site
- `/code <task>`  run a Kiro job; reply to a result with `/code <more>` to continue, `/code end` to close
- `/model`  list the chat models with prices; `/model <name>` switches (`minimax`, `kimi`, `glm`)
- `/usage`  replies, tokens and cost per model this month and last month, plus `/code` jobs and minutes
- `/help`  list the commands (also `/start`)
- Any other text goes to the chat model.

Items live in DynamoDB (`chat` + `id`), kept if the stack is deleted.

## Chat models and usage

| `/model` name | Model | Bedrock ID | USD per 1M tokens in / out | Typical reply* |
|---|---|---|---|---|
| `minimax` (default) | MiniMax M2.5 | `minimax.minimax-m2.5` | $0.30 / $1.20 | $0.0011 |
| `glm` | GLM 5 | `zai.glm-5` | $1.00 / $3.20 | $0.0031 |
| `kimi` | Kimi K3 | `global.moonshotai.kimi-k3` (global inference profile) | $3.00 / $15.00 | $0.0135 |
| `sonnet` | Claude Sonnet 5.5 | `global.anthropic.claude-sonnet-5-5` | $2.00 / $10.00 | $0.0090 |
| `haiku` | Claude Haiku 5.5 | `global.anthropic.claude-haiku-5-5` | $0.10 / $0.50 | $0.0005 |

\*500 input and 800 output tokens. Prices are on-demand standard tier, checked 2026-12-14. MiniMax and
GLM are from the AWS Price List API. Kimi K3 is not in it yet, so its price is a third-party listing for
the global profile (the `us.` profile is listed 10% higher); check it on the Bedrock pricing page.
**`sonnet` and `haiku` are billed through AWS Marketplace** (Anthropic), not as Bedrock usage, and are not
in the Price List API: their prices are Anthropic's list prices (Haiku's applies to prompts up to 100k
tokens). If the account has not accepted the Marketplace offer for a model, its replies fail until an
admin does. `/model` shows the warning, and neither has been tested from this bot.
GLM 5.3 and 5.4 are listed in us-east-1 but this account gets "not available for this account", so `glm`
is GLM 5. The catalogue is `src/models.py`; add a model there after checking it answers in us-east-1.

`/model <name>` overwrites SSM `<prefix>/MODEL_ID` (the only parameter the webhook may write) and replies
with the new ID and price. The stack created that parameter with the `ModelId` template value; a later
deploy changes it back only if you change `ModelId` itself.

Every chat reply adds its tokens to a counter in the items table: `chat = _usage#<chat id>`,
`id = <YYYY-MM>#<model id>`, with `calls`, `inputTokens`, `outputTokens` and `usd` (atomic `ADD`, so
concurrent replies are not lost). `usd` uses the price in force that day, so later price edits do not
rewrite history. `/code` jobs are counted under `kiro-cli` as `calls` and `seconds` only: Kiro does not
report tokens or credits in headless mode, and credits are billed by your Kiro plan. A failed counter
update is logged and never stops a reply. Counters are not deleted; each is one small item per month.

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
- **Outputs are private.** Files created or changed during a job are copied to the private bucket
  `s3://kirobot-out-<account>-<region>/<job id>/` and linked as
  `https://<bookmarks API>/kiro/<job id>/<file>`. At most 30 files, 4 MB each, 20 MB per job; anything over
  is listed as "Not published" with the reason. Files are deleted after 90 days.
- **Sign-in.** `kirobot-apps` (`src/apps.py`) serves those links, on the agentic-bookmarks HTTP API
  (route `GET /kiro/{proxy+}`), only to the bookmarks app's signed-in user. It reads that app's
  `__Host-bmk_session` cookie (Cognito's ID token) and checks it the way `travel-korea/cloud` does:
  signature against the user pool's keys, issuer, audience, expiry, and that it is `APPS_AUTH_USER`.
  Without a valid session it redirects to the bookmarks sign-in, which returns you to the bookmarks
  home page afterwards, so tap the link again. Sessions last 12 hours.
- **Sandboxed pages.** The pages share an origin with the bookmarks app, so every response has a CSP
  with `sandbox` (no `allow-same-origin`): a page runs in an opaque origin and cannot call the bookmarks
  API with your cookie or read its pages. `connect-src` and `form-action` are `'none'`, so it cannot send
  data anywhere. In exchange, pages must be one self-contained HTML file (linked CSS/JS, CDN scripts and
  web fonts do not load) and have no browser storage (`localStorage` throws). The steering tells Kiro this,
  and to offer JSON export/import when you want to keep data. PDFs are served without the sandbox so the
  browser's viewer works; files a browser should not render are downloads.
- **Depends on agentic-bookmarks.** The route lives on that app's API, and the four values come from
  SSM `/q7bot/APPS_API_ID`, `APPS_USER_POOL_ID`, `APPS_CLIENT_ID`, `APPS_AUTH_USER` (copied from the
  `bmk-web` function's settings). If that API is recreated, update them and re-deploy.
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
              `store.py` (DynamoDB and SSM), `models.py` (chat model catalogue and prices), `web.py` (web UI),
              `apps.py` (private /code file server; built with pyjwt into `build/apps` by the buildspec)
- `runtime/`  Kiro container for AgentCore: `Dockerfile`, `server.py`, `agent/code.json`, `steering/code.md`
- `tests/`    offline unit tests: `python -m unittest discover -s webhook/tests` (from the repo root)
- `scripts/`  `deploy.py set-webhook`
- `buildspec.yml`  what CodeBuild runs on each push

## Cost

Estimated on 2026-12-14 from AWS Price List API list prices (Singapore, except Bedrock in us-east-1) and
the stack's own CloudWatch usage. Prices are before free tier, and free tiers are shared with everything
else in the account. Kiro credits used by `/code` are billed by your Kiro plan, not by AWS.

**Fixed monthly cost (no messages at all): about $0.05.** Nothing in the stack bills while idle except
storage: the ECR runtime images (about 0.25 to 0.7 GB at $0.10/GB-month; layers are shared and the
lifecycle rule keeps 10 images) and a few KB of S3, DynamoDB and logs. Lambda, AgentCore, API Gateway,
DynamoDB on-demand and CodePipeline V2 charge only per use. The SSM parameters are standard tier (free).
There is no Secrets Manager secret, NAT gateway, WAF or load balancer.

**Per use**

| Action | What bills | Cost each |
|---|---|---|
| Chat message (500 tokens in, 800 out) | the model's tokens (see Chat models: $0.0011 MiniMax, $0.0031 GLM 5, $0.0135 Kimi K3); Lambda 256 MB about 1 s | $0.001 to $0.014 |
| `/code` job | AgentCore runtime (Arm, V2): $0.1276/vCPU-hour + $0.0169/GB-hour, per second; worker Lambda 256 MB for the job's length | $0.0005 to $0.015 |
| `/code` output files | S3 $0.025/GB-month (deleted after 90 days); each view is one API Gateway HTTP API request ($1.25 per 1M in Singapore) and one short Lambda call | under $0.001 |
| `/save`, `/list`, `/search` | DynamoDB on-demand: $0.71 per 1M writes, $0.1425 per 1M reads | under $0.00001 |
| Deploy without a runtime change | CodeBuild Arm small $0.004/min (about 1 to 2 min) + CodePipeline V2 $0.002 per action-minute | about $0.01 |
| Deploy with a runtime image rebuild | the same, about 6 to 7 min | about $0.04 |

The `/code` range depends on how long the session lives. The low end (measured: 0.0015 vCPU-hours and
0.012 GB-hours per job) is a job whose session is closed right away. The high end assumes a 1.5 GB
session left to the 30-minute idle timeout, if memory keeps billing while idle. Reply `/code end` when you
are done to keep it at the low end.

**Measured, last 30 days (q7-bot since 2026-11-08, `/code` since 2026-12-14)**

| Item | Usage | Cost |
|---|---|---|
| q7-bot Lambda | 34 invocations, 7.2 GB-seconds | $0.0001 |
| Worker Lambda | 1 invocation, 10 GB-seconds | $0.0002 |
| Bedrock MiniMax M2.5 | 51 input + 1,680 output tokens | $0.002 |
| AgentCore runtime | 4 sessions: 0.0058 vCPU-hours, 0.049 GB-hours | $0.0016 |
| CodeBuild | 30 build minutes (5 builds, 2 failed) | $0.12 |
| CodePipeline V2 | about 30 action-minutes | $0.06 |
| ECR, S3, DynamoDB, logs, CloudFront (since removed) | storage and a few requests | about $0.05 |
| **Total** | | **about $0.23** |

Almost all of it is the one-off deploys while `/code` was built. A typical month of light use
(300 chat messages, 30 `/code` jobs, 4 deploys) comes to roughly $0.40 to $1.00 on MiniMax M2.5, or about
$4.20 to $4.70 if every message used Kimi K3. `/usage` shows the actual chat spend.

To see actual cost per resource, activate the `app` tag as a cost allocation tag in the Billing console
(Cost allocation tags), then filter Cost Explorer by `app = kirobot`. Tags apply from activation onwards.

## Resource names

`/code` resources use the `ResourcePrefix` parameter (default `kirobot`): worker `kirobot-code-worker`,
runtime `kirobot_code` (AgentCore names cannot contain hyphens), bucket `kirobot-out-<account>-<region>`,
ECR repo `kirobot-code-runtime`, file server `kirobot-apps`. The original bot
keeps its names (`q7-bot`, `q7bot-items`, `/q7bot/*`), since renaming would recreate them. The stack
tags every resource `app=kirobot`, so the Tag Editor lists them all.
