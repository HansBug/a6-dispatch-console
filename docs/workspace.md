# Run the operator workspace

From the repository root, use Docker Engine with Docker Compose v2. Compose builds the Vue dashboard and runs PostgreSQL 15, the FastAPI session service and the read-only dashboard observer. The public checkout starts with one example model and an empty controller state. Market, routing and spend values appear when their corresponding observations are available.

```sh
docker compose build init
docker compose up -d --wait
docker compose exec -T api cat /run/workspace/api/admin.password
```

Open <http://127.0.0.1:8000/> and sign in as `workspace-owner` with the generated password. The last command displays the initial password to the operator who runs it. After changing it in **我的账号**, use the updated password. Select **用户管理** to create a viewer or operator with a separate login. Docker named volumes retain the database, model registry, palette and generated credentials across `docker compose down` and subsequent starts.

To use a different host port, export `WORKSPACE_PORT` before running Compose. To choose the first administrator name, set `WORKSPACE_BOOTSTRAP_USERNAME` before initializing the database. A username must start with a lowercase letter and contain 3 to 48 lowercase letters, digits, underscores, dots or hyphens.

## Connect a controller

Set these variables in the shell that starts Compose. Only the public workspace port is published, on loopback. The observer shares the API's network namespace and listens on `127.0.0.1:8001`.

| Variable | Purpose |
| --- | --- |
| `A6_ACTIVE_MODEL`, `A6_GROUP_ID`, `A6_CHANNEL_ID` | Native Responses model and numeric Sub2API binding. Defaults are `example-model`, `1` and `1`. Set these before the first database initialization. |
| `A6_ACTIVE_VENDOR` | `openai`, `anthropic` or `other`. Defaults to `other`. |
| `A6_CONTROLLER_STATE` | Absolute path to this controller's state directory. Compose mounts it read-only into the observer. Readers use the inventory, policy, status, portfolio snapshots and accounting journals written by the controller. |
| `A6_API_ORIGIN`, `A6_MARKET_ORIGIN` | Public provider and marketplace origins. The latter defaults to the former. Configure the real endpoints for source links and on-demand public listing verification. |
| `SUB2API_CONSOLE_URL` | Operator-facing native console origin for links to groups, channels, accounts and usage. |
| `SUB2API_RUNTIME_IMAGE` | Expected native image tag when comparing a continuous-mode capacity report with the current deployment. |

The SQL migrations initialize a fresh, dedicated `a6workspace` database. The database keeps the primary model and native group/channel binding acquired at initialization. On restart, the API checks that these settings still match. Use a separate Compose project for a different primary binding. Catalog edits and archived watch models are tracked with optimistic revisions and an audit trail. The API writes `models.json` and `colors.json` into the shared config volume. A portfolio collector can mount that volume read-only and use `models.json` as its registry.

The optional [controller integration](../live/stack/observer.compose.yaml) runs the restricted read broker alongside the observer. With a manually managed deployment, place both in the same loopback network namespace. Pass `--broker-key-file /run/secrets/native-read` and `--admin-url http://127.0.0.1:8002` to `python -m live.dashboard.server` in addition to `--state /var/lib/a6/state`. The operator-supplied file contains the broker's scoped `SUB2API_ADMIN_KEY=…` line. With the default Compose command, the observer reads only local files. The workspace and observer have a separate service token for their internal read requests.

## Local development

The UI uses Node 24 and npm. Its production entry point runs `vue-tsc` and Vite, and writes the generated bundle to `live/dashboard/site/`.

```sh
cd live/dashboard/web
npm ci
npm test
npm run build
```

For hot reload, run the Compose API on port 8000 and include the Vite origin before starting it. From the repository root, run the following in one shell, then visit <http://127.0.0.1:5173/>.

```sh
export WORKSPACE_PUBLIC_ORIGINS=http://127.0.0.1:8000,http://127.0.0.1:5173
docker compose up -d --wait
cd live/dashboard/web
npm run dev
```

The API checks the browser's Origin on writes and requires a current CSRF token for authenticated changes. The session cookie is HttpOnly and SameSite=Strict. PostgreSQL tracks expiry, login rate limits and revoked sessions. Both observer queries and compiled UI assets require a signed-in workspace session at the public API.

## Integration tests

The HTTP suite expects an empty `a6workspace` database. Use a new, dedicated Compose project for these commands. Dashboard tests generate their model bindings, telemetry and receipts in temporary directories. Catalog and palette tests use disposable PostgreSQL schemas.

```sh
docker compose build init
docker compose -p a6-workspace-tests up -d --wait db
docker compose -p a6-workspace-tests run --rm --no-deps --entrypoint sh api -c '
  export WORKSPACE_TEST_DSN_FILE="$WORKSPACE_DATABASE_URL_FILE"
  export A6_CATALOG_TEST_DSN="$(cat "$WORKSPACE_DATABASE_URL_FILE")"
  python -m unittest -v live.workspace_api.test_catalog live.workspace_api.test_palette \
    live.workspace_api.test_http live.dashboard.test_dashboard
'
```

`docker compose -p a6-workspace-tests down -v` removes that disposable project's containers and volumes after the suite. Start with a new test database on subsequent runs.

`live/dashboard/web/tests/signin_browser.py` exercises the built dashboard in Chromium. With a running local workspace, pass its loopback URL, a private file containing the current password and optionally `--username`, `--model` or `--chrome`. This test requires Python Playwright with Chromium installed. It checks protected assets, the model and ledger pages, and session revocation across two browser tabs.
