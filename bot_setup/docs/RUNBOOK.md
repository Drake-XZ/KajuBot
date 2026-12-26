# KajuBot Operations & Incident Runbook

## 1. Starting & Stopping Local Inference (`infinity-emb`)

The local embedding and reranking service runs `BAAI/bge-m3` and `BAAI/bge-reranker-v2-m3` in FP16 on CUDA (`127.0.0.1:7997`).

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File local_embed\runtime.ps1 -Action Start
powershell -NoProfile -ExecutionPolicy Bypass -File local_embed\runtime.ps1 -Action Status
powershell -NoProfile -ExecutionPolicy Bypass -File local_embed\runtime.ps1 -Action Stop
```

- Logs: `local_embed/logs/server.stderr.log` and `server.stdout.log`.
- To switch `EmbedService` to `infinity-emb`: set `KAJU_EMBED_BACKEND=infinity` and `KAJU_EMBED_URL=http://127.0.0.1:7997`.
- If port `7997` is occupied by another process, `runtime.ps1` refuses to kill foreign processes and reports `foreign-port`.

## 2. Deployment & Backup Verification

```powershell
$py = "AstrBot-Data\instances\<instance-id>\venv\Scripts\python.exe"
& $py -I bot_setup\tools\botctl.py backup-self
& $py -I bot_setup\tools\botctl.py deploy
& $py -I bot_setup\tools\eval\probe_models.py --dry-run
```

- `backup-self` uses SQLite Online Backup + `PRAGMA quick_check` on all `.db` files under `kaju_data/self/` (including `kaju_mem/kaju_mem.db`), and writes `_manifest.json` with SHA-256 digests. It fails loudly if a database is locked or corrupt instead of emitting a broken archive.
- Changes to `kaju_core/body.py`, `kaju_core/slots.py`, `kaju_astr/__init__.py`, or `kaju_core/mem/` require an AstrBot restart after `botctl.py deploy`.

## 3. Common Incident Playbooks

- **401 / Key Disabled flood**: Check `kaju_data/cache/model_health.json` (`accounts.<acc>.status == "disabled"`). Health tracking isolates disabled keys for 24h and skips periodic probes. Remove or rotate dead keys in `kaju_data/accounts/model_router.json`, `model_slots.json`, `text_models.json`, and `cmd_config.json`, then run `probe_models.py --dry-run`.
- **Memory migration or re-indexing**:
  ```powershell
  $env:PYTHONPATH = "d:\JiashuBot\bot_setup"
  & $py -m kaju_core.mem.migrate --db kaju_data\self\kaju_mem\kaju_mem.db --report kaju_data\cache\eval\p2_migration_report.json
  ```
- **Replaying failed inner-voice batches**: Inspect `kaju_data/self/kaju_heart/state.json` (`inner_failed` and `inner_log` entries with `ingest_status == "failed_ingest"`). Call `HeartMind.requeue_failed_inner()` or `HeartMind.retry_failed_ingests()` once the memory backend recovers.
- **Inspecting uncertain side-effect jobs**: Review `kaju_data/self/follow_through/jobs.json` for `status == "uncertain_timeout"`. Verify external state (QQ Zone / group chat) manually before retrying.
- **Compat patch degradation**: If `/佳树健康` or startup logs report a degraded entry in `kaju_astr.compat`, check whether AstrBot upgraded and changed `_select_provider` or `ToolLoopAgentRunner._iter_llm_responses`.
