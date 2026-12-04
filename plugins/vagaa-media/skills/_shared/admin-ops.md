# Admin Operations, Recovery, Offline Embeddings & Cloud-Gated Tools

Load ONLY when the session exposes (or user asks about) `ops_*`, `prompt_asset_*`, `asset_rate`, `job_recover`, `embed_batch_*`, `compliance_*`, `voice_enroll`, or `lipsync`. Never fabricate addresses, raw key values, or private metadata.

## 1. Manual recovery (`job_recover`, admin)
- Check `jobs_list` / `ops_jobs_live()` first; never resubmit blindly.
- Allowed actions by state: `submission_unknown` → `job_recover(job_id, action="attach"|"resubmit"|"abandon", backend_id)`; `cancel_pending` / `cancel_unconfirmed` → **only `action="abandon"`** after confirming with a human that backend execution stopped.
- Admin MCP key calls create a pending proposal (`proposed: true`, `op_id`) rather than mutating immediately — hand `op_id` to the user for approval and confirm the job state changed before resuming (`attach` with an unregistered/mismatched `backend_id` returns `forbidden: needs_human` — hand off to a human admin).

## 2. Admin read-only tools (scope `admin`)
- Live state: `ops_status()`, `ops_infra(service)`, `ops_lanes()`, `ops_jobs_live()`, `ops_job_get(job_id)`, `ops_jobs_history(state, key, cursor, limit)`, `ops_attention()`, `ops_runs(run_id, key)`, `ops_dispatch_holds(hold_id, active)`, `ops_howto(client)`, `ops_probe(service)`, `ops_cluster_tick()`.
- Config & masked keys: `ops_presets(file, version_id)`, `ops_preset_validate(file, content)`, `ops_registry_file()`, `ops_registry_get()`, `ops_upstream_keys(name)` (masked only).
- Usage & audit: `ops_tokens()`, `ops_token_get(token_id, section)`, `ops_accounts(account_id)`, `ops_usage(token_id, account_id, days)`, `ops_cost(token_id, account_id, days)`, `ops_audit(since, action, token_name, account_name, via, limit, before_id)`, `ops_feedback_export(since, history, after_id, upto_id)`.
- Prompt assets: `prompt_asset_list(group, state, risk, q)`, `prompt_asset_get(id)`, `prompt_asset_revs(id, before)`, `prompt_asset_preview(id, candidate, context)`. Private runs appear as closed rows; report observed fields only.

## 3. Admin writes & proposals (audited; human gate preserved)
- Proposals (no write until human approval): `ops_preset_propose(file, expected_digest, content, version_id, note)`, `ops_registry_propose(content, expected_digest, note)` → check `ops_proposals(op_id)`.
- Reversible writes: `ops_dispatch_hold(services, reason, until, allow_gap, op_id)` / `ops_dispatch_release(hold_ids, reason, force, op_id)`, `ops_asset_hide(asset_id)`, `ops_token_patch(token_id, note)`, `ops_run_cancel(run_id, reason)`.
- Lane scaling: `ops_lane_set(lane, preset, reason, supersede)` (`conflict` if home speech is active; `state` = done or pending; undo by switching back to the prior preset).
- Ratings: `asset_rate(asset_id, rating="good"|"ok"|"bad", tags, note)` (admin; note ≤ 280 chars; only on explicit user verdict).

## 4. Offline embedding batches & cloud-only gated tools
- `embed_batch_submit(items, model, tag)` runs when shared GPU is idle (pauses by design). Do not `job_wait` large batches: hand over `job_id`, poll `embed_batch_status(job_id)` / `jobs_list(service="embed")`, fetch JSONL via `embed_batch_fetch(job_id)`. Single query embedding: `/v1/embeddings`.
- Cloud-only (hidden unless keyed): `compliance_review(source)` / `compliance_status(job_id)`, `voice_enroll`, `lipsync`.
