# Procurement publication against the native gateway

Use the matching Sub2API checkout with its `tools/a6-protocols` fixture and a locally built gateway image. The fixture provides ephemeral PostgreSQL and Redis instances, a local TLS supplier, and a downstream buyer. It runs on an internal Docker network. The publisher receives synthetic A6 management credentials and authenticates to the gateway through the real admin HTTP API.

From the console repository root, run

```bash
e2e/native_publication/run.sh ../sub2api your-local-gateway:tag > publication-report.json
```

The test opens a dedicated group for each of Responses, Chat Completions and Messages, verifies the committed weights against independent fresh sessions, closes each group, and reopens it with revised weights. It checks that replay preserves the group, channel, account, token and pin identities. A client sees the original model and protocol through JSON and streaming responses. Each closed request must return 503 before it reaches the supplier.

The report joins supplier deliveries to the gateway's native audit records, PostgreSQL usage and billing deductions, and the synthetic buyer's balance. Test token prices are set separately through the native admin API so the expected bill can be calculated independently. The script removes its own containers, volumes and network on exit.
