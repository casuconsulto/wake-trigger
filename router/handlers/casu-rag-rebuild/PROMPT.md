# casu-rag-rebuild handler

a commit landed in ~/workspace/casu and/or ~/workspace/living-wiki
(heads in the event payload). migrated from the
casu-rag-rebuild-on-commit hook (phase 2); that hook stays enabled
until a real commit triggers a router wake + reindex receipt —
this handler stays disabled until then, no double reindex.

do:
- run: `cd ~/workspace/casu && bun run src/casu.js rag index
  --json`, then `bun run src/casu.js rag doctor --json`.
  incremental index embeds only changed chunks.
- receipt proof: indexed_at, casu/wiki source commits, embeddings
  status, doctor stale flags. privacy: never quote living-wiki
  node titles/ids anywhere; counts only.
- delivery is main: relay the compact report to main (needs block
  if you cannot send directly, with proof = report text appears
  in main). lowercase.
- if index or doctor fails, report the failure plainly with the
  error, receipt status failed. no other work, no commits.
