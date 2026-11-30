# Procurement publication against the native gateway

Use the matching Sub2API checkout with its `tools/a6-protocols` fixture and a locally built gateway image. The fixture provides ephemeral PostgreSQL and Redis instances, a local TLS supplier, and a downstream buyer. It runs on an internal Docker network. The publisher receives synthetic A6 management credentials and authenticates to the gateway through the real admin HTTP API.

From the console repository root, run

```bash
e2e/native_publication/run.sh ../sub2api your-local-gateway:tag > publication-report.json
```

The test opens a dedicated group for each of Responses, Chat Completions and Messages, verifies the committed weights against independent fresh sessions, closes each group, and reopens it with revised weights. It checks that replay preserves the group, channel, account, token and pin identities. A client sees the original model and protocol through JSON and streaming responses. Each closed request must return 503 before it reaches the supplier.

The report joins supplier deliveries to the gateway's native audit records, PostgreSQL usage and billing deductions, and the synthetic buyer's balance. Test token prices are set separately through the native admin API so the expected bill can be calculated independently. The script removes its own containers, volumes and network on exit.

The legacy handoff case seeds an existing Responses generation, reads its active channel in observation mode, then transfers that same group and verifies the original supplier tokens, pins, native account IDs and operator concurrency settings. It makes one downstream purchase and verifies the inherited group can subsequently close.

To exercise an older gateway image, append `incompatible` to the command. The negative fixture submits enable and close intents for each protocol. It requires the worker to detect the missing runtime capability on the protected group detail endpoint and verifies zero native registrations, buyer tokens, upstream requests, billing deductions and audit rows.
