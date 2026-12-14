# bedrock-lambda

Telegram bot on AWS Lambda. Every message goes straight to Amazon Bedrock.

## Design

- Webhook: Lambda Function URL, registered with Telegram `setWebhook`.
- Lambda region `ap-southeast-1`; Bedrock calls go to `us-east-1` (`BEDROCK_REGION`).
- Model ID: SSM parameter `<prefix>/MODEL_ID` (default `minimax.minimax-m2.5`).
- Telegram token: SSM SecureString `<prefix>/TELEGRAM_TOKEN`.
- Chat ID: Lambda environment variable `TELEGRAM_CHAT_ID`.
- Infra: CloudFormation in `infra/template.yaml`. Names are parameters.

## Local config

Real names (bot name, stack, function, SSM prefix, chat ID) live in
`config.local.json`, which is gitignored. Copy `config.example.json` to start.

## Layout

- `infra/`  CloudFormation template
- `src/`    Lambda handler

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

- Stateless: each message is one Bedrock `converse` call, no history.
- Fails closed: empty `TELEGRAM_CHAT_ID` means no replies.
- Requests without the correct webhook secret header get 403.

## Commands

- `/save <text or url> #tags`  store an item (a URL is detected and kept)
- `/list [n]`  newest first (default 10, max 30)
- `/search <words>`  every word must match (case-insensitive)
- `/delete <id>`  remove an item by its 8-character id
- `/web`  one-time sign-in link to the browse site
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
