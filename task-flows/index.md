# task flows

dependency graph over the task runner: declared dependencies,
settlement-triggered downstream units, ec2 scheduler with durable
ack queue, vm subscriber. spec: specs repo `task-flows.md`.

- `graph.mjs` — shared graph semantics
- `scheduler.mjs` — scheduler/queue state machine
- `server.mjs` — resident scheduler service
- `subscriber.mjs` — vm subscriber
- `tests/` — bun test battery
