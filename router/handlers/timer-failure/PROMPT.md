# timer-failure handler

a systemd timer job failed. producers: `~/workspace/systemd-timers/
run.sh` drops an event here on nonzero exit (same signal it emits
to polybius as infra/timer.failure; failures.log is the local
fallback). payload: timer name, exit code, command, log tail.

do:
- check whether it is still failing or was transient: failures.log
  tail for this timer, `casu logs problems` if casu is reachable,
  the unit's recent output if available.
- diagnose in one compact lowercase block in the handler chat:
  timer, exit, when, transient vs persistent, likely cause from
  the log tail. quote the failing line, not the whole log.
- relay to main only if persistent (repeated failures), the job
  matters to oz today, or a fix needs his call. a single transient
  failure is handler-chat noise, not main-chat news.
- do not restart units, edit timers, or fix code on this wake
  unless the failure is a verified defect with an obvious fix —
  then fix, verify, and say so in the receipt. otherwise the
  receipt carries the diagnosis and the named next step.
- dedupe window is 1h per timer+exit+cmd: repeats inside the hour
  were dropped at claim; say so if failures.log shows more.
