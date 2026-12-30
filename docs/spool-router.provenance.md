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
- tacitus decisions in the spec, unratified: manifest field set,
  migration order, circuit breaker and outage fields. the
  original sibling-over-extension shape was superseded same night
  (below).
- 2026-12-29 ~21:17–21:22 cst: oz decided the spec's five open
  questions in seq. (1) manifest trust: "local fine for now" —
  signing only for external producers, events not manifests.
  (2) landing chat: "dedicated". (3) detectors: "hybridded" —
  deciding things router-scheduled, fixed commands systemd.
  (4) handler addition start-disabled with dry-run: "sounds good
  to me". (5) shape reframed by oz, verbatim: "bidipoqo is for
  agent waking and what not. the router is for general event
  routing, which I feel like routing to bidipoqo is a thing it
  could realistically be expected to do" — layered, router
  above, bidipoqo one of its routes through its signed front
  door; not sibling, not fold-in. oz approved amending the spec
  ("yeah", 21:22 cst).
