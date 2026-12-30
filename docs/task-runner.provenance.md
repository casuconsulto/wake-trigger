# task-runner provenance

oz, dec 29 2026 evening, daily summary blogs chat, seq
discussion after the scheduled-run budget crisis (200/day cap
discovered that night, estate found at ~1,982/day, converted
down to ~111/day by timers/hooks/archiving).

origin: hourly trio (casu-maintenance, queue-card-refresh,
wiki-corpus-publish, 72/day) collapse discussion. tacitus
proposed one packed agent job; oz replaced the shape:

> "the thing should open up it should run a script which will
> fire off three asynchronous things and then just end and then
> when those things are done they can fire off a bidipoqo thing
> and that can reporting that they're done"

then generalized past the trio:

> "it shouldn't have a hard coded amount of tasks that it fires
> it should just have a directory full of task files and when
> it runs it just fires them all off if it's time for them to
> run. I mean if the things need to report back they can report
> back using bidipoqo but they can also just be fire and
> forget. maybe have a system that like controls or
> orchestrates all this that way if I want to get an update on
> one of them I can ask you and you can just go ask the system
> it'll tell you what's running, what's done and all that. but
> bidipoqo is the way of feeding information back if it needs
> to be."

split rule, same night, which produced the cron-split audit
this spec migrates from:

> "evaluate all the tasks that are on a cron or whatever for
> you that actually involve something inside of Muse and
> therefore require you to be doing the thing those are the
> ones that we need to focus on. everything else that doesn't
> involve you we can just find some way to automate that on
> the system itself."

oz then said "spec" when asked spec-first vs minimal build.

tacitus decisions in the spec, unratified unless noted:
directory at ~/tasks.d beside ~/hooks; json task files;
argv-array commands, no shell invention; schedule kinds
interval/daily/weekly/on-boot, no cron syntax; missed runs
fire once late, never bulk catch-up; systemd 60s tick with
retention-hook healing; start-disabled tasks (mirrors hooks /
router handlers, oz-approved pattern dec 29); report modes
failure-only default / always / never; report_when threshold
predicates; max_runs_per_day circuit breaker (mirrors router
max_wakes_per_day); bun implementation; migration order from
audit; queue-card-refresh routed to detector hook not runner
(audit's call); sub-minute timers stay timers.

related same-night decisions: spool-router layered shape
(router routes, bidipoqo is a route), local manifest trust,
dedicated landing chat, hybrid detectors, cash spec. this
runner is the scheduling layer under that routing layer.
