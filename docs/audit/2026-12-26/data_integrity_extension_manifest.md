# Protected Legacy Data-Integrity Extension Manifest

**Captured:** 2026-12-26  
**Source Evidence:** Read-only WAL-inclusive disposable snapshot of a local populated Academiq SQLite database (path redacted; no production database modified; zero personal records included).  
**Provenance:** Migration record `('data-integrity-hardening', '2026-12-23 01:59:29', 1)`. Repository search (`git log --all -S` and `git grep`) returned **zero hits** for `data-integrity-hardening`, `opportunity_claims`, `quality_findings`, or `record_workflow`, confirming this extension originated from an external/unmerged local hardening script applied outside the current Git history.  
**Protection Status:** **PROTECTED — DO NOT DELETE, DROP, TRUNCATE, OR CONSOLIDATE INTO `funding_history`.**

---

## 1. Protected Tables (7 Tables, 2,286 Total Rows)

| Table | Snapshot Rows | Primary Key | Declared Foreign Keys | Relationship / Dependency on Canonical Tables |
|---|---:|---|---|---|
| `change_log` | `1,532` | `id INTEGER PRIMARY KEY AUTOINCREMENT` | None | Polymorphic audit log populated by 24 `trg_cl_*` triggers on 6 canonical tables (`internships`, `program_deadlines`, `scholarship_documents`, `scholarship_funding`, `scholarship_professors`, `scholarships`) and 2 extension tables (`opportunity_claims`, `record_workflow`), plus legacy opportunistic writes from `academiq/dashboard/scholarships_db.py`. Event distribution: `claim=750`, `workflow=528`, `program_deadline=208`, `internship=26`, `scholarship=18`, `source_check=2` (operations: `update=774`, `insert=610`, `verify=73`, `evidence=73`, `freshness_check=2`). Not interchangeable with `funding_history` (`186` import-only rows). |
| `opportunity_claims` | `517` | `id INTEGER PRIMARY KEY AUTOINCREMENT` | None | Unique `(entity_type, entity_id, claim_key)`; `entity_type IN ('scholarship','internship','discovery_candidate')`; `verification_status IN ('VERIFIED','CONDITIONAL','UNVERIFIED','DISPUTED','EXPIRED','REJECTED')`. Audited by `trg_cl_opportunity_claims_{ai,au,ad}`. |
| `quality_findings` | `130` | `id INTEGER PRIMARY KEY AUTOINCREMENT` | `run_id -> quality_runs(id) ON DELETE CASCADE` | `severity IN ('BLOCKER','ERROR','WARNING','INFO')`; references extension `quality_runs` and polymorphic `(entity_type, entity_id)` / `claim_id`. |
| `record_workflow` | `88` | `PRIMARY KEY (record_type, record_id)` | None | Polymorphic review/approval state (`status`, `approval_status`, etc.). Audited by `trg_cl_record_workflow_{ai,au,ad}`. |
| `source_checks` | `12` | `id INTEGER PRIMARY KEY AUTOINCREMENT` | None | Polymorphic URL reachability/hash check history. |
| `operational_checks` | `5` | `id INTEGER PRIMARY KEY AUTOINCREMENT` | None | Check type/status/artifact path log. |
| `quality_runs` | `2` | `id INTEGER PRIMARY KEY AUTOINCREMENT` | None | Parent run summary table referenced by `quality_findings.run_id`. |

### Verbatim Table Definitions

```sql
CREATE TABLE change_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT,
    entity_id TEXT,
    field_name TEXT,
    old_value TEXT,
    new_value TEXT,
    operation TEXT,
    changed_by TEXT,
    change_reason TEXT,
    evidence_ref TEXT,
    changed_at TEXT
);

CREATE TABLE opportunity_claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT NOT NULL CHECK(entity_type IN ('scholarship','internship','discovery_candidate')),
    entity_id TEXT NOT NULL,
    claim_key TEXT NOT NULL,
    category TEXT NOT NULL,
    assertion TEXT,
    source_id TEXT,
    source_organization TEXT,
    source_url TEXT,
    source_section TEXT,
    excerpt TEXT,
    access_date TEXT,
    application_cycle TEXT,
    verification_status TEXT NOT NULL DEFAULT 'UNVERIFIED'
        CHECK(verification_status IN ('VERIFIED','CONDITIONAL','UNVERIFIED','DISPUTED','EXPIRED','REJECTED')),
    reviewer TEXT,
    verified_at TEXT,
    review_notes TEXT,
    recheck_after_days INTEGER,
    expires_at TEXT,
    created_at TEXT,
    updated_at TEXT,
    UNIQUE(entity_type, entity_id, claim_key)
);

CREATE TABLE quality_findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER REFERENCES quality_runs(id) ON DELETE CASCADE,
    entity_type TEXT,
    entity_id TEXT,
    claim_id INTEGER,
    rule_id TEXT,
    severity TEXT NOT NULL CHECK(severity IN ('BLOCKER','ERROR','WARNING','INFO')),
    message TEXT,
    evidence TEXT,
    recommended_action TEXT,
    blocks_approval INTEGER DEFAULT 0,
    resolution_status TEXT DEFAULT 'open',
    created_at TEXT
);

CREATE TABLE record_workflow (
    record_type TEXT NOT NULL,
    record_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'UNVERIFIED',
    research_status TEXT DEFAULT 'imported',
    verification_status TEXT DEFAULT 'UNVERIFIED',
    approval_status TEXT DEFAULT 'not_approved',
    approval_reviewer TEXT,
    approval_note TEXT,
    approved_at TEXT,
    approval_evidence TEXT,
    last_checked_at TEXT,
    next_recheck_at TEXT,
    updated_at TEXT,
    PRIMARY KEY(record_type, record_id)
);

CREATE TABLE source_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT,
    entity_id TEXT,
    url TEXT,
    checked_at TEXT,
    status_code INTEGER,
    reachable INTEGER,
    content_hash TEXT,
    previous_hash TEXT,
    changed INTEGER DEFAULT 0,
    redirect_url TEXT,
    note TEXT
);

CREATE TABLE operational_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    check_type TEXT,
    status TEXT,
    details TEXT,
    artifact_path TEXT,
    checked_at TEXT
);

CREATE TABLE quality_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at TEXT,
    run_by TEXT,
    summary_json TEXT,
    findings_total INTEGER,
    blockers INTEGER,
    errors INTEGER,
    warnings INTEGER
);
```

---

## 2. Protected Indexes (7 Indexes)

```sql
CREATE INDEX idx_change_log_entity ON change_log(entity_type, entity_id);
CREATE INDEX idx_claims_entity ON opportunity_claims(entity_type, entity_id);
CREATE INDEX idx_claims_status ON opportunity_claims(verification_status);
CREATE INDEX idx_operational_checks_type ON operational_checks(check_type, checked_at);
CREATE INDEX idx_quality_findings_entity ON quality_findings(entity_type, entity_id);
CREATE INDEX idx_quality_findings_run ON quality_findings(run_id);
CREATE INDEX idx_source_checks_entity ON source_checks(entity_type, entity_id);
```

---

## 3. Protected Triggers (24 `trg_cl_*` Triggers)

All 24 triggers execute `AFTER INSERT` (`_ai`), `AFTER UPDATE` (`_au`), or `AFTER DELETE` (`_ad`) and write JSON row snapshots into `change_log` with `changed_by='db_trigger'`.

| Host Table | Canonical or Extension | Triggers | Rebuild Impact |
|---|---|---|---|
| `internships` | Canonical | `trg_cl_internships_{ai,au,ad}` | Dropped/restored if `internships` is rebuilt; references `position`, `organization`, `pay_text`, `travel_support`, `deadline_date`, `status`, `verification_status`, `archived`. |
| `program_deadlines` | Canonical | `trg_cl_program_deadlines_{ai,au,ad}` | Dropped/restored if `program_deadlines` is rebuilt; references `id`, `scholarship_id`, `deadline_type`, `deadline_date`, `deadline_time`, `deadline_timezone`. |
| `scholarship_documents` | Canonical | `trg_cl_scholarship_documents_{ai,au,ad}` | Dropped/restored if `scholarship_documents` is rebuilt; references `id`, `scholarship_id`, `name`, `completed`, `completed_at`, `submission_status`. |
| `scholarship_funding` | Canonical | `trg_cl_scholarship_funding_{ai,au,ad}` | Dropped/restored if `scholarship_funding` is rebuilt; references `id`, `scholarship_id`, `component_type`, `amount_text`, `amount_value`, `currency`, `guaranteed`. |
| `scholarship_professors` | Canonical | `trg_cl_scholarship_professors_{ai,au,ad}` | Dropped/restored if `scholarship_professors` is rebuilt; references `scholarship_id`, `professor_id`, `match_confidence`, `supervision_status`. |
| `scholarships` | Canonical | `trg_cl_scholarships_{ai,au,ad}` | Dropped/restored if `scholarships` is rebuilt; references `id`, `name`, `verification_status`, `eligibility_status`, `funding_level`, `application_status`, `official_url`, `archived`. |
| `opportunity_claims` | Extension | `trg_cl_opportunity_claims_{ai,au,ad}` | Never rebuilt by canonical migrations; must remain untouched. |
| `record_workflow` | Extension | `trg_cl_record_workflow_{ai,au,ad}` | Never rebuilt by canonical migrations; must remain untouched. |

### Key Trigger Fire Hazard During Table Rebuilds
- When `_rebuild_table()` executes `INSERT INTO <new> SELECT ... FROM <old>`, triggers on `<new>` do not exist yet (safe — no duplicate audit rows created during copy).
- **However**, `DROP TABLE <old>` permanently deletes all triggers attached to `<old>` unless captured before drop and replayed after rename.
- If `PRAGMA foreign_keys=ON` were active when dropping a parent table, `ON DELETE CASCADE` would fire `AFTER DELETE` triggers on child tables and silently pollute `change_log` while wiping child rows. `_rebuild_table()` must therefore abort when `PRAGMA foreign_keys=ON`.
- All 24 triggers reference `change_log`, which is unaffected as long as `change_log` is preserved.

---

## 4. Known Writers and Readers

- **Writers:** 24 `trg_cl_*` SQLite triggers (`changed_by='db_trigger'`); opportunistic `INSERT INTO change_log` in `academiq/dashboard/scholarships_db.py` (when `field_name` is set; swallowed on DBs lacking `change_log`).
- **Readers:** Zero active readers inside `academiq/` or `scripts/` (aside from `scripts/db_preflight.py`, updated in Phase 3.2 to inventory and classify all 7 tables + 7 indexes + 24 triggers as protected legacy extension objects).

---

## 5. Mandatory Preservation Requirements for Future Migrations

1. Never drop, truncate, or rebuild any of the 7 extension tables without explicit owner authorization.
2. Never remove the `data-integrity-hardening` row from `schema_migrations`.
3. Never drop or omit restoring any of the 24 `trg_cl_*` triggers when rebuilding `internships`, `program_deadlines`, `scholarship_documents`, `scholarship_funding`, `scholarship_professors`, or `scholarships`.
4. Never remove or weaken the opportunistic `change_log` writer in `academiq/dashboard/scholarships_db.py` until an explicit consolidation/archival plan is approved.
5. Before running any future schema migration on a populated database, verify with `scripts/db_preflight.py` that all 7 extension tables, row counts, 7 indexes, and 24 triggers match pre-migration counts (allowing only expected legitimate trigger-logged changes if data writes occur).
6. Do not formally adopt these 7 tables into `academiq/schema.py` until their original implementation contract and ownership are established.
