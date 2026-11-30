# Contributing

Use Python 3.12, uv, Node.js 24, Docker Compose v2 and PostgreSQL 15 for local development. Run the commands from the repository root unless a directory change is shown.

Use a dedicated PostgreSQL database for the backend tests. Put its connection URI on the first line of an owner-readable file, then run the commands below. The workflow provides its own PostgreSQL service. It runs the complete backend suite on Python 3.12 and 3.13, measures statement and branch coverage and checks coverage for the worker and publisher. [Continuous integration](.github/workflows/ci.yml)

```sh
export WORKSPACE_TEST_DSN_FILE=/path/to/disposable-postgres.dsn
export A6_CATALOG_TEST_DSN="$(cat "$WORKSPACE_TEST_DSN_FILE")"
export OPENBLAS_NUM_THREADS=1 A6_HIGHS_THREADS=1
(cd backend && uv sync --locked && uv run --locked pytest --cov --cov-report=term:skip-covered)
(cd frontend && npm ci && npm run test:coverage && npm run build)
```

For the authenticated browser flow, run the integration fixture from the repository root. It starts real PostgreSQL, FastAPI and the worker and uses a local marketplace with known answers. The Vue tests also exercise all three protocol forms in Chromium. [Full-stack test](e2e/README.md)

When changing the native publishing contract, run the Python publisher against a locally built copy of the companion gateway. The fixture creates native groups and accounts, sends independent JSON and streaming requests, then reconciles supplier receipts with Sub2API usage and buyer debits. [Native publication fixture](e2e/native_publication/README.md)

Group changes to the API, its ORM state and its Vue consumer in one pull request. Add an example of the visible behavior and the commands used to verify it. Include migration and recovery notes when a release changes persistent state. Exercise registry and scheduler changes with the same model and protocol in both the request and the upstream receipt.

Operator secrets belong in the deployment's private configuration. Reproduce issues with anonymous fixtures, synthetic keys and aggregate measurements. [Project instructions](CLAUDE.md)
