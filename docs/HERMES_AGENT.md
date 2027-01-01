# Hermes Agent integration

MemKraft (4.1.0 and later; current 4.3.0) exposes one default-on auxiliary-feature bundle through the
`hermes_agent.memory_providers` entry point. Install it into the same Python
environment that runs Hermes, select `memory.provider: memkraft`, and restart the
Hermes process. No copied plugin bridge or per-feature toggle is required on
current Hermes releases.

```bash
python -m pip install "memkraft==4.3.0"
hermes config set memory.provider memkraft
hermes gateway restart   # when a gateway is running
```

## Verified release matrix

The MemKraft release gates (unchanged since 4.1.0, re-run for 4.3.0) test Hermes Agent 0.19.0 at commit
`3ef6bbd201263d354fd83ec55b3c306ded2eb72a` and Hermes Agent 0.20.1 source at
commit `45af7a71fcd420b4422d2c074b1ce58b9ce0d048`, each on Python 3.11 and 3.12.
This pinned matrix is not a claim of compatibility with every Hermes release.

A generated directory bridge remains available only for the verified legacy
0.19.0 target. From a source checkout, install it with
`scripts/install_hermes_plugin.py`:

```bash
python scripts/install_hermes_plugin.py \
  --hermes-version 0.19.0 \
  --hermes-home "$HERMES_HOME"
```

## Automatic feature bundle

When the provider is active, `feature_capabilities()` advertises:

- persistent recall and completed-turn retention;
- adaptive ETA from completed runs;
- remaining-time updates after meaningful progress;
- active, provider-wait, and rework phase learning;
- conservative development-detour learning;
- installation-integrity diagnostics.

Hermes owns lifecycle observation, task classification, clocks, status delivery,
and execution. MemKraft records only private aggregate evidence and never starts,
schedules, retries, or deploys work itself.

ETA becomes available after five successful samples for the exact
`platform.task-class` cohort. Failed, interrupted, incomplete, and aborted runs
remain audit evidence but never train ETA. Hermes continues normally when timing
or any other optional provider hook fails.

Development-experience learning inspects only completed current-turn messages. It
requires a failed tool route followed by a final successful verifier and stores
only coarse routes and normalized error classes. Raw arguments and outputs are
not retained. Set `MEMKRAFT_HERMES_DEV_EXPERIENCE=off` before starting Hermes for
an emergency opt-out.

## Prefetch recall

Each turn, prefetch returns up to five recalled items. Entity pages that only
record detections are dropped, and chat-derived template entity pages (whose
every timeline row came from chat auto-extraction) are used only when nothing
else matches. Since 4.2.1, when those pages fill the first 12 search results,
prefetch widens the candidate window to 80 and then 240 results until five real
documents surface. Up to two matching owner sayings are added verbatim.

A note already sent in the same conversation is skipped while it is still in
context. Since 4.5.6 this also holds after Hermes drops an idle agent and builds
a new one: recall reads the session's own sent texts from Hermes' `state.db`
(read-only). After a compaction the note can be recalled again.

Since 4.2.2 the provider keeps a disposable token cache in
`$HERMES_HOME/memkraft/.memkraft/index/`, so the first recall after a gateway
restart re-reads only changed files. Between turns it reuses a verified store
scan for 15 seconds (`MEMKRAFT_HERMES_STAT_TTL`, `0` disables); writes made by
the provider invalidate immediately, and edits from other processes appear
within that window.

One gateway often serves several stores. After a turn is written, the next
recall re-reads only the changed files even if another profile searched in
between; the token cache on disk is rewritten once 500 documents have changed.
Long questions skip notes whose best possible score, computed from the index in
memory, cannot reach the result window. Results are the same as a full scan
(`MEMKRAFT_DISABLE_TOPK_PRUNE=1` turns the skipping off).

Each completed turn is stored twice: as an artifact with provenance and inside
a `live-notes/hermes-session-*` chunk. Recall ranks the artifact only; a chunk
holding a turn that has no artifact stays searchable. No file is deleted. Set
`MEMKRAFT_HERMES_SEARCH_CHUNKS=1` before starting Hermes to rank both copies
again. The bookkeeping file `.memkraft/index/turn-chunks-without-artifact.json`
is disposable: delete it and the next start rescans.

In a group chat (Hermes passes `chat_id` and `chat_type`), recall puts notes
written in that same chat first and notes from a private DM last, so a short
group message does not pull up the owner's private conversation. The ranking
reuses the candidates of the normal search. New artifacts store `chat_id` and
`chat_type`; older ones are mapped through Hermes' `state.db` (read-only). Notes
whose chat type cannot be determined are ranked last with the DM notes. This is
an ordering, not a filter: a DM note can still fill a slot nothing else fills.

Stores written before 4.5.1 also hold whole scheduled-job prompts whose run
answered only `[SILENT]` (newer versions do not store these). Recall never
returns them, but they filled the first ranking window and forced the slower
wider windows. Recall leaves those artifacts out of ranking too; the list is
kept in `.memkraft/index/silent-cron-artifacts.json` (disposable, rebuilt on
the next start). Nothing is deleted, and `MEMKRAFT_HERMES_SEARCH_CHUNKS=1`
ranks them again.

### Optional rerank (off by default)

Word overlap picks the candidates, so short messages can pull in unrelated past
turns. With the `embedding` extra installed, a local cross-encoder can rescore
the top candidates and drop the unrelated ones. Expect about 3 GB of memory for
`BAAI/bge-reranker-v2-m3` and roughly a second more per recall on Apple Silicon.

`MEMKRAFT_HERMES_RECALL_RERANK=<model id>` turns it on for the whole process. A
gateway that serves several profiles can turn it on for one of them with
`<that profile's HERMES_HOME>/memkraft-recall.json`, which wins over the
environment and is read on every turn:

```json
{"rerank": "BAAI/bge-reranker-v2-m3", "rerank_min": 0.1,
 "platforms": ["telegram"], "stats": true}
```

- `"rerank": "off"` opts the profile out. An unreadable file also means off.
- `platforms` limits it to those Hermes platforms, so one-shot CLI runs do not
  load the model. Leave it out to cover all of them.
- `stats` appends time, line count and outcome per recall to
  `state/memkraft-recall-stats.jsonl` in the profile home. It never stores text.

The model loads in the background. Until it is ready, and whenever it fails or has
not answered 5 seconds after the recall started (an overloaded machine, or another
turn being scored), recall keeps the lexical order.

## Privacy and storage

The timing ledger stores closed-domain platform, task class, phase, outcome,
elapsed milliseconds, and opaque identifiers. It must not contain raw prompts,
credentials, tool arguments, full output, or absolute paths. Data stays under
`$HERMES_HOME/memkraft` unless `MEMKRAFT_DIR` is set to another absolute local
path. Protect that directory as private agent data.

## Exact search tool

`memory_exact_search` is a model tool next to the owner-ledger tools. It finds a
literal phrase (case-insensitive) in the stored text files and returns matching
lines with file path, line number, and file date, newest file first. Ranked
recall returns the best-matching snippets; this returns the exact past wording,
so an agent does not have to grep the memory directory through a shell.

It reads `.md`, `.jsonl`, `.json`, and `.txt` files, skips dot-directories, and
writes nothing. A call stops at `limit` results (default 10, maximum 50) or
after 4 seconds; `complete: false` means it stopped early. Lines that quote a
forgotten value and lines from a stored agent or scheduled-job prompt are left
out, the same as in recall.

## Integrity and smoke verification

The provider exposes `integration_report(run_smoke=True)`. It checks package
installation consistency, reports the complete capability bundle, and performs
an aborted append-only timing round trip that cannot enter ETA cohorts.

The installed-wheel compatibility workflow verifies entry-point discovery,
capabilities, recall/retain, lifecycle timing, session rotation, shutdown, and
restart recall against pinned Hermes targets. A stale
`$HERMES_HOME/plugins/memkraft` directory can mask the package entry point and
must be removed only after verifying that it is the old generated 0.19 bridge.
