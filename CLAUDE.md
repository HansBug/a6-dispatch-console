# Working on A6 Dispatch Console

The console calculates procurement shares for a model. Sub2API routes inference and records the account that actually served a request. The unit of procurement is the first assignment of an independent session. Follow-up requests reuse a healthy compatible account. Preserve the public model name and the client's protocol.

## Repository layout

| Path | Responsibility |
| --- | --- |
| `backend/app/` | FastAPI, session and role checks, ORM models, planning jobs and publication status |
| `backend/alembic/` | Versioned PostgreSQL migrations for new and existing installations |
| `backend/dispatch/` | A6 market observations, the allocator, Sub2API integration, telemetry and read projections |
| `frontend/` | Authenticated Vue application, components and browser-side tests |
| `deploy/` | Runtime images, secret initialization and deployment extensions |
| `e2e/` | Cross-service acceptance tests |
| `.github/workflows/` | Continuous integration |

## Changing behavior

- Exercise new features through an HTTP, worker or UI entry point. Include a regression that fails on the previous behavior. For transactional and migration changes use PostgreSQL.
- Add a migration when changing persistent models. Exercise both a new database and a populated database at the preceding revision. Preserve existing password hashes, session ownership, procurement history and native bindings.
- A model with a verified market can have a procurement plan while its gateway is closed. Keep the calculated revision, publication intent and observed gateway revision distinct. Only mark a publication effective after reading it back from Sub2API.
- Use the authenticated user's role at the mutation endpoint. Keep publication credentials in the worker. Use synthetic API keys, model inventories and billing receipts for tests.
- Ask the planner for the exact model and protocol. Attribute usage by the verified native account and merchant binding. Retain timestamps, missing observations and sample counts when computing statistics.
- Changes to dependencies should update the Python or JavaScript lockfile in the same pull request. Run the repository checks and review the full diff before publishing.

See the [development guide](CONTRIBUTING.md) and [architecture](docs/architecture.md).
