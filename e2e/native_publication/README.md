# Procurement publication against the native gateway

Use the matching Sub2API checkout with its `tools/a6-protocols` fixture and a locally built gateway image. The fixture provides ephemeral PostgreSQL and Redis instances, a local TLS supplier, and a downstream buyer. It runs on an internal Docker network. The publisher receives synthetic A6 management credentials and authenticates to the gateway through the real admin HTTP API.

From the console repository root, run

```bash
e2e/native_publication/run.sh ../sub2api your-local-gateway:tag > publication-report.json
```

The test opens a dedicated group for each of Responses, Chat Completions and Messages, verifies the committed weights against independent fresh sessions, closes each group, and reopens it with revised weights. It checks that replay preserves the group, channel, account, token and pin identities. A client sees the original model and protocol through JSON and streaming responses. Each closed request must return 503 before it reaches the supplier.

The local A6 issuer enforces the batch-create token field whitelist and returns HTTP 400 with `token_batch_invalid` for an unknown field. Issued tokens carry the provider's ordinary routing default. For each published model, the worker must request a pin with `fallback_to_smart_routing=false`, read the effective pin and resolve the token route to the one intended supplier and channel. The report counts the six model pins and their route readbacks.

The report joins supplier deliveries to the gateway's native audit records, PostgreSQL usage and billing deductions, and the synthetic buyer's balance. Test token prices are set separately through the native admin API so the expected bill can be calculated independently. The script removes its own containers, volumes and network on exit.

The legacy handoff case seeds an existing Responses generation, reads its active channel in observation mode, then transfers that same group and verifies the original supplier tokens, pins, native account IDs and operator concurrency settings. It makes one downstream purchase and verifies the inherited group can subsequently close.

The report preserves these 41 downstream requests under `publication_baseline`. A further six requests exercise a buyer key issuance cooldown. An existing session opens on one incumbent, then a new plan gives the other incumbent all fresh sessions. The local A6 issuer holds a third supplier's token request open while the test reads the new gateway revision and sends three purchases, including JSON and streaming requests. The issuer then returns HTTP 429. The test replays the same plan and sends two more purchases. In both phases it checks that the original session stays on its native account and every new session goes to the other incumbent. The public scope must show the effective revision and the pending supplier, and the immediate replay must leave the number of token creation requests at one. All six purchases participate in the same native audit, usage and billing reconciliation as the baseline.

The `legacy_invalid_batch_recovery` case uses a separate issuer and a closed native group. It seeds two pre-upgrade orders on disk and advances their fixture retry timers between worker runs. For one order the issuer rejects the old fields with HTTP 400. The worker must preserve the original key and request digest, check the exact token name again, and submit the supported fields under a fresh key. The issuer and gateway must then report one token, one verified pin and one native account. The other order receives HTTP 409, 503 and 409 across three runs. Every attempt must retain its original key and request body. This group sends no inference traffic.

To exercise an older gateway image, append `incompatible` to the command. The negative fixture submits enable and close intents for each protocol. It requires the worker to detect the missing runtime capability on the protected group detail endpoint and verifies zero native registrations, buyer tokens, upstream requests, billing deductions and audit rows.
