# spool-router

one generic hook, handlers as directories. spec:
`docs/spool-router.md` + provenance twin. layered shape: router
routes general events, bidipoqo is a destination through its
signed front door, spools do not merge.

- `spool-router.mjs` — core pass (bun): reconcile watchers, run
  due poll detectors, stuck-processing check, claim oldest event
  across enabled handlers (dedupe + `max_wakes_per_day` circuit
  breaker at claim), heartbeat to
  `~/hooks/state/spool-router/heartbeat.json` (per-handler spool
  ages = dead-man signal). prints one json decision.
- `spool-router.sh` — hook script: blocking loop like wake-spool
  (240s block, 0.25s spool-change break), translates decision to
  wake/silent. one event per wake.
- `PROMPT.md` — dispatcher prompt registered with the hook.
- `handlers/<name>/` — handler.json + PROMPT.md (+ detect.sh for
  poll detectors). start `enabled: false`, dry-run, then enable
  in the installed manifest. installed to `~/hooks/handlers/`,
  spools at `~/hooks/spool/<name>/{in,processing,out,rejected}`.
- `producers/` — spool-drop producers (timer-failure: wired into
  `~/workspace/systemd-timers/run.sh` beside polybius emit).
- `install.sh` — installs handlers; never flips enabled state,
  never touches hook definitions.
- tests: `bun tests/test-spool-router.mjs` (tmp roots).

hook registration (parent/main agent, needs the dedicated
"spool router" side chat first — wakes never land in main):
hooks.add id `spool-router`, script = `spool-router.sh`,
prompt = `PROMPT.md`, poll 5s, timeout 600s,
delivery side_chat to that chat. starts disabled; dry_run;
enable. then replace `PLACEHOLDER-spool-router-chat` in handler
manifests' delivery.to with the real chat id.

budget: script polls free; wakes = real events, bounded per
handler by max_wakes_per_day (timer-failure 20,
casu-rag-rebuild 50). whether hook wakes count against the
200/day scheduled-run cap is unverified; caps keep worst case
honest either way.

phases (spec migration): 1 timer-failure (done dec 29 2026,
synthetic e2e + dedupe + heartbeat proven; hook registration
pending handler chat). 2 casu-rag-rebuild handler built
disabled; old casu-rag-rebuild-on-commit hook stays until a
real commit triggers a router wake + reindex receipt, then
disable/remove old hook. 3 outage + circuit breaker fixture
(proven in tests dec 29; live fixture still owed). 4 irc hooks /
bownser-mention decision with measured relay latency, oz's call.
