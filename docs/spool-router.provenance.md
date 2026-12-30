# spool-router spec — provenance

- 2026-12-29 ~20:40 cst: scheduled agent runs found capped at
  200/day (new enforcement); estate scheduled ~1,982/day, corner
  wakeup loop first refusal. pollers converted to systemd timers
  and hooks same evening; estate to ~158/day.
- 2026-12-29 ~20:52 cst: oz, on the budget: "the issue isn't
  waking an agent it's the mechanism of how we do it and how we
  ensure the thing that triggers the waking is done".
- 2026-12-29 ~20:58 cst: oz proposed one general hook script
  processing a spool directory, routing to per-handler handling,
  instead of a script per hook.
- 2026-12-29 ~21:03 cst: oz approved spec'ing it, with refinement:
  "idk if it's a bidipoqo extension or a thing they communicates
  with it but whatever is clever" — shape left to the spec.
- evidence base: `~/workspace/wake-surfaces/investigation.md`
  (wake surfaces, budget, hook schema facts verified live),
  bidipoqo connector doc, `hooks/handlers.json` and
  `docs/handler-reconciliation.md` in this repo, hook definitions
  under `~/hooks/definitions/` as of 2026-12-29.
- tacitus decisions in the spec, unratified: sibling shape over
  extension (reasoning in spec), manifest field set, migration
  order, circuit breaker and outage fields. oz's open questions
  are listed at the end of the spec, undecided.
