#!/usr/bin/env bun
// timer-failure spool-drop producer: systemd timer failure ->
// router event in ~/hooks/spool/timer-failure/in/ (spec phase 1).
// called by ~/workspace/systemd-timers/run.sh on nonzero exit,
// beside failures.log + polybius emit. never throws, never blocks
// the wrapper: a failed drop leaves failures.log as the surface.
// usage: timer-failure-drop.mjs <timer-name> <exit-code> <cmd...>
import { readFileSync } from "node:fs";
import { createHash, randomBytes } from "node:crypto";
import { join } from "node:path";
import { homedir } from "node:os";
import { dropEvent } from "../spool-router.mjs";

const [name, rc, ...cmdParts] = process.argv.slice(2);
try {
  if (!name) process.exit(0);
  const cmd = cmdParts.join(" ").slice(0, 300);
  const ts = Math.floor(Date.now() / 1000);
  const dedupeKey = "timer-failure:" + createHash("sha256")
    .update(`${name}\0${rc}\0${cmd}`).digest("hex").slice(0, 16);
  let logTail = "";
  try {
    logTail = readFileSync(
      join(homedir(), "workspace/systemd-timers/failures.log"), "utf8")
      .trimEnd().split("\n").slice(-5).join("\n").slice(-1000);
  } catch { /* no log yet */ }
  const spoolDir = process.env.SPOOL_ROUTER_SPOOL
    ? join(process.env.SPOOL_ROUTER_SPOOL, "timer-failure")
    : join(homedir(), "hooks/spool/timer-failure");
  dropEvent(spoolDir, {
    id: `timer-failure-${ts}-${randomBytes(3).toString("hex")}`,
    event_id: dedupeKey,
    kind: "timer_failure", ts, source: "systemd-timers/run.sh",
    payload: { timer: name, exit: Number(rc), cmd, log_tail: logTail },
  });
} catch (e) {
  console.error(`timer-failure-drop: ${e.message}`);
}
