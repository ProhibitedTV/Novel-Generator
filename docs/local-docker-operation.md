# Local Docker operation

For an existing workstation checkout with `data/novel_generator.db` and `artifacts/`, use:

```powershell
docker desktop start
docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.local.yml ps
```

The local override preserves those directories with bind mounts and restarts exited services unless deliberately stopped. Docker Desktop must itself be running. Do not run the native worker against the same database at the same time.

In Provider Settings, the saved Ollama URL must be `http://host.docker.internal:11434`. An existing database retains its saved provider URL; changing an environment variable does not overwrite it. `127.0.0.1` inside a container refers to that container.

`/api/health/live` checks web-process liveness without waiting for external model providers. `/api/health` retains detailed database/provider diagnostics. A healthy web process is not proof that a book has completed.

Autonomous repair limits apply to strategies. Exhausted targeted, coordinated, or prose repairs automatically escalate to a complete chapter rewrite using the drafting model. Invalid passage edits, unchanged local edits, and local edits that repeat a rejected version also escalate without replacing the saved text. The activity log records the strategy change. Every rewrite must pass the same editorial and length checks before the chapter advances.

Attempt history survives restarts. Escalation uses the remaining chapter rewrite allowance (`AUTONOMOUS_CHAPTER_REPAIR_ATTEMPTS` during drafting and `AUTONOMOUS_MANUSCRIPT_REPAIR_ROUNDS` during final editing); it does not reset counters. If that allowance is also exhausted, or a full rewrite cannot produce usable new prose, the run preserves its checkpoints and stops rather than exporting an unresolved manuscript. The current defaults are 12 attempts per drafting strategy and 24 manuscript repair rounds.

For an isolated, real-model pipeline qualification inside the same image:

```powershell
docker compose -f docker-compose.yml -f docker-compose.local.yml exec -T worker python -m novel_generator.services.local_verification --model gemma4:latest --review-model gemma4:latest --revision-model qwen2.5:7b --base-url http://host.docker.internal:11434 --chapters 2 --words-per-chapter 500 --output-dir /app/artifacts/container-qualification
```

Use a fresh output directory each time. Inspect `report.json`: both `pipeline_complete` and `autonomous_checks_passed` must be true. A short successful qualification proves execution through export for that sample, not novel-scale quality.

## Check storage before changing Compose layouts

The base Compose file uses Docker named volumes. The local override uses this
checkout's `data/` and `artifacts/` directories instead. Switching between them
can show an empty dashboard even while the other location still contains books.
An empty dashboard is not evidence that those books were deleted.

Inspect the selected database before queueing another book:

```powershell
docker compose -f docker-compose.yml -f docker-compose.local.yml exec -T web python -m novel_generator.services.storage_inspection --database /app/data/novel_generator.db --expect-runs
```

For a fresh installation, omit `--expect-runs`. When comparing accessible SQLite
files, repeat `--database` with the active store first:

```powershell
python -m novel_generator.services.storage_inspection --database ./data/novel_generator.db --database ./backup/novel_generator.db
```

The command reads a consistent snapshot of table counts without migrations,
model calls, or changes to runs. It does not print titles or manuscript prose.
Exit code 0 means inspection succeeded with no storage warning, 1 means a file
is missing, unreadable or not an application database, and 2 means the active
store is empty when runs were expected or another supplied store contains runs.
This checks storage selection, not manuscript quality or export integrity.

Use `docker inspect novel-generator-web-1` to check its actual mounts and
`docker volume inspect novel-generator_app_data novel-generator_app_artifacts`
to identify the named stores. Do not prune volumes while investigating missing
history. Stop the web and worker before transferring data, preserve both source
and destination, take a SQLite backup, and copy the matching artifacts with
content verification. Do not overwrite a populated destination or merge two
independently used databases. The inspection command never transfers data or
chooses a store for you.
