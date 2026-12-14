# bedrock-lambda

Telegram bot on AWS Lambda. Plain messages go to Amazon Bedrock. `/code <task>` runs a Kiro CLI job on
Amazon Bedrock AgentCore and replies with the result and links to the files it made.

## Design

- Webhook: Lambda Function URL, registered with Telegram `setWebhook`.
- Lambda region `ap-southeast-1`; Bedrock calls go to `us-east-1` (`BEDROCK_REGION`).
- Model ID: SSM parameter `<prefix>/MODEL_ID` (default `minimax.minimax-m2.5`).
- Telegram token: SSM SecureString `<prefix>/TELEGRAM_TOKEN`.
- Chat ID: Lambda environment variable `TELEGRAM_CHAT_ID`.
- Infra: CloudFormation in `infra/template.yaml`. Names are parameters.

## /code (Kiro on AgentCore)

```
Telegram -> webhook Lambda (auth, picks a session) -> worker Lambda (async, up to 15 min)
         -> AgentCore runtime: kiro-cli (src: runtime/)
         -> files copied to the results bucket -> CloudFront -> links sent back in Telegram
```

- `/code <task>` starts a new session. Reply to a `/code` result with `/code <more>` to continue
  it in the same workspace. `/code end` as a reply closes that session. Idle sessions end after 30
  minutes (2 hours maximum). Plain text always goes to chat mode, so nothing spends Kiro credits by accident.
- Kiro runs the `code` agent (`runtime/agent/code.json`): file read, file write and web search.
  **Shell, web fetch, subagents and MCP are denied.** It cannot run code, so it writes scripts but does
  not execute them.
- Only the configured chat ID can use it. The prompt limit is 4000 characters and a job stops after
  `KiroTimeoutSeconds` (600). At most 3 jobs run at once (worker reserved concurrency).
- Files created or changed during a job are copied to `s3://<prefix>-out-<account>-<region>/<job id>/`
  and linked as `https://<cloudfront domain>/<job id>/<file>`. Limits: 30 files, 5 MB each, 20 MB per job.
  Links are public but unguessable (random job id) and expire after 90 days. HTML is served with a CSP
  that blocks `fetch`, forms and external resources, so a generated page cannot send data anywhere.
  A generated page that needs a CDN script will not load.
- The Kiro API key is read from Secrets Manager (`kiro-api-key`, owned by the QrKiro stack) into
  the wrapper's memory. Kiro has no shell, but a prompt injected through web search results could still
  try to make it read its own process environment. Keep `/code` limited to your chat, and treat the
  key as exposed to anything Kiro can read.
- The runtime image is built from `runtime/` by the pipeline and tagged with a hash of that folder.
  It is rebuilt only when `runtime/` changes. kiro-cli is pinned in the Dockerfile.

Everything for `/code` is named with the `ResourcePrefix` parameter (default `kirobot`): worker
`kirobot-code-worker`, runtime `kirobot_code`, bucket `kirobot-out-<account>-<region>`, ECR repo
`kirobot-code-runtime`. The stack also tags every resource `app=kirobot`.

## Local config

Real names (bot name, stack, function, SSM prefix, chat ID) live in
`config.local.json`, which is gitignored. Copy `config.example.json` to start.

## Layout

- `infra/`    `template.yaml` (the app stack) and `pipeline.yaml` (CodePipeline, ECR, deploy roles)
- `src/`      Lambda code: `lambda_function.py` (webhook), `worker.py` (/code), `tgapi.py`, `store.py`, `web.py`
- `runtime/`  Kiro container for AgentCore: `Dockerfile`, `server.py`, `agent/`, `steering/`
- `tests/`    offline unit tests: `python -m unittest discover -s webhook/tests`
- `buildspec.yml`  what CodeBuild runs on each push

## Deploy

Pushes to the GitHub branch that touch `webhook/**` run CodePipeline
(GitHub, then CodeBuild). CodeBuild lints, runs `aws cloudformation package`
on `infra/template.yaml` (which zips `src/`), and deploys the app stack through a
CloudFormation service role. `buildspec.yml` has the steps.

One-time setup, by hand (the pipeline cannot change its own permissions):

1. Put the secrets and the chat ID in SSM (never in git):
   - `aws ssm put-parameter --name <prefix>/TELEGRAM_TOKEN --type SecureString --value <token>`
   - `aws ssm put-parameter --name <prefix>/CHAT_ID --type String --value <chat id>`
2. Deploy the pipeline stack, using an AVAILABLE CodeConnections GitHub connection
   whose GitHub App can see the repo:
   `aws cloudformation deploy --stack-name <name>-pipeline --template-file infra/pipeline.yaml
   --capabilities CAPABILITY_IAM --parameter-overrides GitHubConnectionArn=<arn>`
   (override `AppStackName`, `FunctionName`, `SsmPrefix`, `TableName` if they differ).
3. `python scripts/deploy.py set-webhook` creates `<prefix>/WEBHOOK_SECRET` if
   missing and registers the Function URL with Telegram. Only needed once, or after
   the Function URL changes.

Change the model any time by editing SSM `<prefix>/MODEL_ID`. The Lambda caches
it per warm container, so changes apply on the next cold start.

## Behavior

- Chat mode is stateless: each message is one Bedrock `converse` call, no history.
- Fails closed: empty `TELEGRAM_CHAT_ID` means no replies.
- Requests without the correct webhook secret header get 403.

## Commands

- `/save <text or url> #tags`  store an item (a URL is detected and kept)
- `/list [n]`  newest first (default 10, max 30)
- `/search <words>`  every word must match (case-insensitive)
- `/delete <id>`  remove an item by its 8-character id
- `/web`  one-time sign-in link to the browse site
- `/code <task>`  run a Kiro job (reply to a result to continue it, `/code end` to close)
- `/help`  list the commands (also `/start`)
- Any other text goes to the model.

Items live in DynamoDB (`chat` + `id`), kept if the stack is deleted.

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

## Telegram behaviour

- While the model works, the bot shows "typing..." (renewed every 4s). No
  placeholder message is sent, so nothing needs cleaning up.
- Replies over 4000 characters are split at a newline or space and labeled
  `[1/3]`. At most 8 parts; longer output is cut with a note.
- Link previews are off. `set-webhook` also registers the `/` command menu.
