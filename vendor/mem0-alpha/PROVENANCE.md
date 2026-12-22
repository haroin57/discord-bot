# Mem0 alpha runtime snapshot

This source-only snapshot provides the optional `MEM0_ALPHA_ENABLED` parity
lane without relying on an operator's editable development installation.

- Upstream repository: https://github.com/haroin57/Mem0-alpha
- Upstream checkout base: `887297d44ed239842cbb4a0f971de9a17f2f8efe`.
- Captured version: `0.3.0` on 2026-09-09 (JST).
- The base commit identifies version 0.1.0. This snapshot deliberately includes
  the already-running local 0.3.0 source changes and new runtime modules; it
  must not be represented as pristine upstream commit contents.
- Included files: `pyproject.toml`, `README.md`, MIT `LICENSE`, and all 31
  regular Python/package-data files under `llm_mem0/`.
- Excluded files: Git metadata, tests, caches, bytecode, environment files,
  authentication credentials, and application databases/history.
- `SNAPSHOT.sha256` pins every included upstream file by relative path. Verify
  with `sha256sum --check SNAPSHOT.sha256` from this directory.

The initial snapshot was byte-for-byte equal to the captured source. Local
performance patches on 2026-09-09 change `llm_mem0/search.py`, `llm_mem0/morpho.py`, and the package
version to `0.3.0+botperf.1`: off-loop morphological analysis, single-flight
bounded core-memory caching, cancellation ownership, and bounded concurrent
graph sibling reads. Shared Janome tokenization is serialized to protect its
mutable matcher caches. Candidate selection, scoring, scope and archive checks
are preserved. `SNAPSHOT.sha256` describes the current patched files.
The additional files are this provenance, the checksum manifest, and a local
build-artifact `.gitignore`.
The original upstream working directory is not modified by packaging.

The quality patch set dated 2026-09-09 is version `0.3.1+botquality.1`,
based on the bot repository's `bd2808baa3d1e7700cb2591cc289abb4f6b240d6`
snapshot (`0.3.0+botperf.1`). It adds durable subject-partitioned ingestion,
retry receipts and cooperative POSIX writer locks, grounded/chunked extraction,
conservative replacement and lineage handling, hydrated hybrid retrieval,
exact-term tokenization, explicit historical queries, source-aware replay,
transactional index rebuilding and cache revision propagation. The patch also
changes bot recording/session/MCP integration outside this package.
`../../docs/mem0-alpha-quality-plan.md` and
`../../docs/mem0-alpha-quality-results.md` record the audit, tests and limitations.
Existing databases are not reindexed or moved by packaging. Linux/POSIX flock
is now required for the shared-state durability path. The checksum manifest
continues to describe the complete current package sources, not the upstream
base or a production deployment.

Both requirements files use `./vendor/mem0-alpha`. Run pip from the repository
root, and build immutable releases from their archived `src` directory so the
dependency cannot resolve to mutable operator files. Pip builds and installs
a regular wheel; runtime import must resolve inside the release virtual
environment, never through an editable `.pth` link.

The second quality patch set is `0.3.2+botquality.2`, based on bot commit
`b42b908ce681b21ee02e37a56620c5780e042fc0` (`0.3.1+botquality.1`). It adds bounded
idle batch recovery, durable extraction continuations and confirmation events,
source revision replay, generation-fenced checkpoints, derived-support repair,
bounded retrieval refill, time-bound core caching, and common MCP/helper
contracts. The new package modules are `api_contracts.py`, `ingest_journal.py`,
and `lineage.py`; the current package contains 34 regular Python/package-data
files. Source changes and synthetic tests are detailed in
`../../docs/mem0-alpha-next-plan.md` and `../../docs/mem0-alpha-next-results.md`.
No production rollout or state migration is implied by this package version.

The third quality patch set is `0.3.2+botquality.3` (2026-10-12). Deliberate
graph refusals are no longer reported as projection failures:
`graph.upsert_entity_outcome()` returns `(id, status)` so ingest can tell an
integrity refusal (`refused` / `retired` / `invalid`) from a failed store
write (`failed`), and `_ingest_relations()` returns `(added, failed)` so that
skipping an unknown endpoint is not counted as a failure. Before this, a single
homonym refusal kept a Discord batch `partial` and retried it forever (see
ADR-0053). `upsert_entity()` keeps its int contract.

The fourth quality patch set is `0.3.2+botquality.4` (2026-12-01, issue #103).
`extract.py`: the output JSON template now carries `source_quote` for facts and
relations (the rules already required it), and after the final attempt an
ungrounded/invalid item is dropped — never stored — with `status=ok` and a
`rejected` count instead of failing the chunk as
`invalid_or_ungrounded_facts`; schema/transport errors still fail. `batch.py`:
`BatchLease` gains defaulted `retry_count` / `deterministic_failures`,
`retry_batch(deterministic=...)` counts deterministic failures, and the new
`deadletter_batch()` parks a poison batch in
`mem0_batch_deadletter/<channel>.jsonl` (see ADR-0057). Existing callers and
positional `BatchLease(...)` construction are unchanged.
`SNAPSHOT.sha256` re-pins only the files changed here; the pre-existing drift
of `client.py`, `dedup.py`, `search.py` and `settings.py` is left as found.

The fifth quality patch set is `0.3.2+botquality.5` (2026-12-11, issue #115).
Provider failures are no longer turned into deterministic poison: the
`AuthBackend.complete()` contract now says to raise on provider errors (the
bot's `BotOAuthBackend` stopped failing open to `""`). `extract.py` reports an
empty completion as transient `empty_completion` instead of
`truncated_extraction`, stops re-asking a rate-limited provider within the
same chunk, and surfaces the provider's Retry-After as `retry_after` seconds;
`llm.py` gains `retry_after_hint()`; `ingest.py` passes `retry_after` through
to the add result; `batch.retry_batch()` gains a defaulted `min_delay_seconds`
backoff floor (see ADR-0064). Existing callers are unchanged. `SNAPSHOT.sha256`
re-pins only the files changed here; the pre-existing drift of `client.py`,
`dedup.py`, `search.py` and `settings.py` is still left as found.

The seventh quality patch set is `0.3.2+botquality.7` (2026-12-22, issue #151;
`.6` belongs to a separate, concurrent patch set). Recall-path latency, see
ADR-0075. `search.py` logs one `[MEM0_RECALL_TIMING ...]` line per smart
recall (stage milliseconds, counts, model names; no query/memory text or user
ids), embeds the query variants known before the helper trio while the trio
runs, passes a recall-only `timeout_s` (`MEM0_RECALL_HELPER_TIMEOUT_S`,
default 8 s) to the four recall helper calls (`complete_json` already accepted
it), runs the smart recall's fan-out on a bounded `mem0-recall` thread pool,
and adds default-off knobs: a sub-query cap, a speculative helper trio and a
kept rerank for cheap-first, a rerank candidate cap and snippet budget, and a
switch for the LLM keyword helper. The recall helper budget never exceeds
`MEM0_HELPER_TIMEOUT_S`; one total budget per smart recall
(`MEM0_RECALL_TOTAL_BUDGET_S`, default 16 s) caps each helper call and skips
the rerank when too little time is left; a failed, timed-out or skipped
rerank falls back through the plain path's distance gate
(`MEM0_RERANK_FAILOPEN_GATED`, default on); the kept cheap-first rerank adds
the episode bundle like the full rerank path. `settings.py` declares the new
settings; `query_embed_cache.py` serialises `install()` with a lock. Existing callers
are unchanged. `SNAPSHOT.sha256` re-pins only the files changed here
(`search.py`, `settings.py`, `query_embed_cache.py`, `pyproject.toml`).
`query_embed_cache.py` was tracked but unlisted and is now listed; re-pinning
`search.py` and `settings.py` ends their drift, while that of `client.py` and
`dedup.py` is still left as found.
