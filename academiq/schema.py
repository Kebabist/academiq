"""Canonical SQLite schema for academiq.

Single source of truth — `academiq init` runs create_all(). All subsequent
schema changes are additive via idempotent migrations (see migrations.py).

Conventions:
  * timestamps are ISO-8601 TEXT in UTC
  * professors.id is a TEXT slug derived from name + university
  * never drop or repurpose columns; add new ones in migrations
"""
from __future__ import annotations

import sqlite3

DDL: list[str] = [
    # --- core entity -----------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS professors (
        id                          TEXT PRIMARY KEY,
        created_at                  TEXT,
        updated_at                  TEXT,
        professor                   TEXT NOT NULL,
        university                  TEXT,
        location_city               TEXT,
        location_country            TEXT,
        homepage                    TEXT,
        dblp_url                    TEXT,
        orcid                       TEXT,
        scholar                     TEXT,
        email                       TEXT,
        csrankings_rank             INTEGER,
        prestige_band               TEXT,

        -- outreach tracker
        status                      TEXT DEFAULT 'not_contacted',
        last_contacted_at           TEXT,
        next_action_at              TEXT,
        notes                       TEXT,

        -- pipeline progress
        stage                       TEXT DEFAULT 'triaged',
        fit_tier                    TEXT,
        reviewed_at                 TEXT,

        -- Master's track scoring
        masters_hard_exclude        INTEGER DEFAULT 0,
        masters_exclusion_reason    TEXT,
        masters_funding_confidence  TEXT,
        masters_springboard_signal  TEXT,
        masters_recommendation      TEXT,
        masters_why                 TEXT,
        final_score_masters         INTEGER,

        -- PhD track scoring
        phd_hard_exclude            INTEGER DEFAULT 0,
        phd_exclusion_reason        TEXT,
        phd_funding_confidence      TEXT,
        phd_recommendation          TEXT,
        phd_why                     TEXT,
        final_score_phd             INTEGER,

        last_csv_sync_at            TEXT,
        exclusion_reason            TEXT,
        funding_confidence          TEXT
    )
    """,
    # --- outreach history --------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS status_history (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        professor_id      TEXT NOT NULL,
        at                TEXT,
        status            TEXT,
        note              TEXT,
        confirmed         INTEGER DEFAULT 1,
        rejected          INTEGER DEFAULT 0,
        gmail_message_id  TEXT DEFAULT NULL
    )
    """,
    # --- evidence / sources (scoring audit trail) --------------------------
    """
    CREATE TABLE IF NOT EXISTS evidence (
        id                   INTEGER PRIMARY KEY AUTOINCREMENT,
        professor_id         TEXT NOT NULL,
        stage                TEXT NOT NULL,
        field_name           TEXT,
        claim                TEXT,
        source_type          TEXT,
        source_url           TEXT,
        quote_or_paraphrase  TEXT,
        fetched_at           TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sources (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        professor_id    TEXT NOT NULL,
        source_type     TEXT NOT NULL,
        url             TEXT,
        fetched_at      TEXT,
        raw_text_path   TEXT,
        sha256          TEXT,
        fetch_method    TEXT
    )
    """,
    # --- university / program intel ----------------------------------------
    """
    CREATE TABLE IF NOT EXISTS university_programs (
        id                     TEXT PRIMARY KEY,
        created_at             TEXT,
        updated_at             TEXT,

        university             TEXT NOT NULL,
        location_country       TEXT,
        department_url         TEXT,

        track                  TEXT,
        program_name           TEXT,

        admission_requirements TEXT,
        english_requirements   TEXT,
        tuition_info           TEXT,
        funding_info           TEXT,
        funding_confidence     TEXT,
        application_components TEXT,
        visa_notes             TEXT,
        notable_faculty        TEXT,

        source_urls            TEXT,
        raw_research_text      TEXT,
        research_date          TEXT,
        uncited_claims         TEXT,

        notes                  TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS program_deadlines (
        id                       INTEGER PRIMARY KEY AUTOINCREMENT,
        university_program_id    TEXT REFERENCES university_programs(id) ON DELETE SET NULL,

        deadline_type            TEXT,
        deadline_date            TEXT,
        deadline_date_confidence TEXT,
        cycle_label              TEXT,
        description              TEXT,
        source_url               TEXT,

        calendar_event_created   INTEGER DEFAULT 0,
        calendar_event_id        TEXT,
        reminder_event_id        TEXT,

        -- scholarship deadline extensions (additive migration)
        deadline_time            TEXT,
        deadline_timezone        TEXT,
        scholarship_id           TEXT REFERENCES scholarships(id) ON DELETE CASCADE
    )
    """,
    # --- agent task queue ----------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS agent_tasks (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        professor_id    TEXT NOT NULL,
        task_type       TEXT NOT NULL,
        status          TEXT NOT NULL DEFAULT 'pending',
        requested_at    TEXT,
        started_at      TEXT,
        completed_at    TEXT,
        result_summary  TEXT,
        result_payload  TEXT,
        error_message   TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS paper_recommendations (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        professor_id    TEXT NOT NULL,
        title           TEXT,
        venue           TEXT,
        year            INTEGER,
        relevance_note  TEXT,
        source_url      TEXT,
        fetched_at      TEXT,
        rank            INTEGER
    )
    """,
    # --- positions board -------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS positions (
        id                   TEXT PRIMARY KEY,
        created_at           TEXT,
        updated_at           TEXT,

        source_type          TEXT,
        source_url           TEXT,
        source_email_id      TEXT,
        mailing_list         TEXT,

        title                TEXT,
        institution          TEXT,
        location_country     TEXT,
        professor_name       TEXT,
        professor_id         TEXT,

        track                TEXT,
        deadline             TEXT,
        funding_stated       TEXT,
        raw_text_path        TEXT,

        fit_tier             TEXT,
        hard_exclude         INTEGER DEFAULT 0,
        exclusion_reason     TEXT,
        recommendation       TEXT,
        score                INTEGER,
        why                  TEXT,

        status               TEXT DEFAULT 'new',
        digest_date          TEXT,
        application_status   TEXT DEFAULT 'not_applied',
        application_notes    TEXT DEFAULT ''
    )
    """,
    # --- key/value runtime config ----------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS config (
        key    TEXT PRIMARY KEY,
        value  TEXT
    )
    """,
    # Applications tracker (application pipeline: status, related professors, events)
    """CREATE TABLE IF NOT EXISTS applications (
        id           TEXT PRIMARY KEY,
        created_at   TEXT,
        updated_at   TEXT,
        name         TEXT NOT NULL,
        url          TEXT,
        status       TEXT NOT NULL DEFAULT 'not_applied',
        program_id     TEXT,
        scholarship_id TEXT,
        semester       TEXT,
        notes          TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS application_professors (
        application_id TEXT NOT NULL,
        professor_id   TEXT NOT NULL,
        PRIMARY KEY (application_id, professor_id)
    )""",
    """CREATE TABLE IF NOT EXISTS application_events (
        id             TEXT PRIMARY KEY,
        application_id TEXT NOT NULL,
        event_type     TEXT NOT NULL,
        event_date     TEXT,
        note           TEXT,
        created_at     TEXT
    )""",
    # University tier board (S/A/B application tiers, per normalized university name)
    """CREATE TABLE IF NOT EXISTS university_tiers (
        normalized_name TEXT PRIMARY KEY,
        display_name    TEXT,
        tier            TEXT NOT NULL,
        updated_at      TEXT
    )""",
    # Country research notes (visa / PR / funding landscape per country)
    """CREATE TABLE IF NOT EXISTS country_info (
        country           TEXT PRIMARY KEY,
        visa_summary      TEXT,
        pr_path           TEXT,
        funding_landscape TEXT,
        sources           TEXT,
        updated_at        TEXT,
        notes             TEXT
    )""",
]

# --- scholarship / funding / internship database (additive; SQLite is source of truth)
SCHOLARSHIP_DDL: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS scholarships (
        id                      TEXT PRIMARY KEY,
        created_at              TEXT,
        updated_at              TEXT,
        imported_at             TEXT,
        import_run_id           INTEGER,
        manually_edited         INTEGER DEFAULT 0,
        archived                INTEGER DEFAULT 0,

        name                    TEXT NOT NULL,
        university              TEXT,
        country                 TEXT,
        faculty                 TEXT,
        programme               TEXT,
        degree_level            TEXT DEFAULT 'master',
        administrator           TEXT,
        description             TEXT,

        official_url            TEXT,
        programme_url           TEXT,
        application_portal      TEXT,
        scholarship_url         TEXT,

        funding_category        TEXT,
        funding_level           TEXT,
        funding_summary         TEXT,
        eligibility_status      TEXT,
        eligibility_notes       TEXT,
        verification_status     TEXT,
        application_status      TEXT,
        application_cycle       TEXT,
        opens_date              TEXT,
        next_cycle              TEXT,
        programme_start         TEXT,

        research_fit            TEXT,
        gpa_requirement         TEXT,
        english_requirement     TEXT,
        other_requirements      TEXT,
        application_fee         TEXT,
        costs_candidate_pays    TEXT,

        notes                   TEXT,
        blockers                TEXT,
        supervisor_steps        TEXT,
        supervisor_research_areas TEXT,
        readiness               TEXT,
        transcript_status       TEXT,

        university_program_id   TEXT REFERENCES university_programs(id) ON DELETE SET NULL,
        source_file             TEXT,
        source_id               TEXT,
        source_url              TEXT,
        source_evidence         TEXT,
        access_date             TEXT,
        last_verified_date      TEXT,
        priority_rank           TEXT,
        evidence_confidence     TEXT,

        UNIQUE(source_file, source_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS scholarship_funding (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        scholarship_id  TEXT NOT NULL REFERENCES scholarships(id) ON DELETE CASCADE,
        component_type  TEXT NOT NULL,
        description     TEXT,
        amount_text     TEXT,
        amount_value    REAL,
        currency        TEXT,
        frequency       TEXT,
        conditions      TEXT,
        guaranteed      INTEGER DEFAULT 0,
        source_field    TEXT,
        created_at      TEXT,
        updated_at      TEXT,
        UNIQUE(scholarship_id, component_type, source_field)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS scholarship_documents (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        scholarship_id    TEXT NOT NULL REFERENCES scholarships(id) ON DELETE CASCADE,
        name              TEXT NOT NULL,
        doc_type          TEXT,
        notes             TEXT,
        completed         INTEGER DEFAULT 0,
        completed_at      TEXT,
        submission_status TEXT DEFAULT 'not_submitted',
        sort_order        INTEGER DEFAULT 0,
        created_at        TEXT,
        updated_at        TEXT,
        UNIQUE(scholarship_id, name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS scholarship_professors (
        scholarship_id      TEXT NOT NULL REFERENCES scholarships(id) ON DELETE CASCADE,
        professor_id        TEXT NOT NULL REFERENCES professors(id) ON DELETE CASCADE,
        fit_explanation     TEXT,
        research_areas      TEXT,
        evidence            TEXT,
        match_confidence    TEXT,
        match_status        TEXT DEFAULT 'research_match',
        supervision_status  TEXT DEFAULT 'unconfirmed',
        created_at          TEXT,
        updated_at          TEXT,
        PRIMARY KEY (scholarship_id, professor_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS internships (
        id                      TEXT PRIMARY KEY,
        created_at              TEXT,
        updated_at              TEXT,
        imported_at             TEXT,
        import_run_id           INTEGER,
        manually_edited         INTEGER DEFAULT 0,
        archived                INTEGER DEFAULT 0,

        organization            TEXT,
        position                TEXT NOT NULL,
        field                   TEXT,
        location                TEXT,
        country                 TEXT,
        mode                    TEXT,
        paid                    TEXT,
        pay_text                TEXT,
        currency                TEXT,
        amount_value            REAL,
        frequency               TEXT,
        travel_support          TEXT,
        accommodation           TEXT,
        visa_support            TEXT,
        eligibility             TEXT,
        enrollment_requirements TEXT,
        start_date              TEXT,
        end_date                TEXT,
        duration                TEXT,
        deadline_text           TEXT,
        deadline_date           TEXT,
        deadline_time           TEXT,
        deadline_timezone       TEXT,
        official_url            TEXT,
        status                  TEXT,
        verification_status     TEXT,
        notes                   TEXT,
        source_file             TEXT,
        source_id               TEXT,
        source_url              TEXT,
        access_date             TEXT,
        UNIQUE(source_file, source_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS funding_history (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        entity_type  TEXT NOT NULL,
        entity_id    TEXT NOT NULL,
        action       TEXT NOT NULL,
        field_name   TEXT,
        old_value    TEXT,
        new_value    TEXT,
        summary      TEXT,
        changed_by   TEXT DEFAULT 'dashboard',
        changed_at   TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS funding_imports (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at   TEXT,
        finished_at  TEXT,
        source_dir   TEXT,
        stats_json   TEXT,
        report_text  TEXT
    )
    """,
]

SCHOLARSHIP_INDEXES: list[str] = [
    "CREATE INDEX IF NOT EXISTS idx_scholarships_status ON scholarships(application_status)",
    "CREATE INDEX IF NOT EXISTS idx_scholarships_verification ON scholarships(verification_status)",
    "CREATE INDEX IF NOT EXISTS idx_scholarships_country ON scholarships(country)",
    "CREATE INDEX IF NOT EXISTS idx_scholarship_funding_scholarship ON scholarship_funding(scholarship_id)",
    "CREATE INDEX IF NOT EXISTS idx_scholarship_documents_scholarship ON scholarship_documents(scholarship_id)",
    "CREATE INDEX IF NOT EXISTS idx_scholarship_professors_professor ON scholarship_professors(professor_id)",
    "CREATE INDEX IF NOT EXISTS idx_internships_status ON internships(status)",
    "CREATE INDEX IF NOT EXISTS idx_funding_history_entity ON funding_history(entity_type, entity_id)",
    """CREATE INDEX IF NOT EXISTS idx_program_deadlines_scholarship
       ON program_deadlines(scholarship_id)""",
]

# --- academic intelligence / discovery staging (additive) -------------------
DISCOVERY_DDL: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS discovery_sources (
        id TEXT PRIMARY KEY,
        organization TEXT,
        website TEXT,
        source_type TEXT,
        supported_entities TEXT,
        coverage TEXT,
        official INTEGER DEFAULT 1,
        connector TEXT NOT NULL,
        access_requirements TEXT,
        rate_limit TEXT,
        schedule_days REAL DEFAULT 7,
        enabled INTEGER DEFAULT 1,
        reliability TEXT,
        api_key_env TEXT,
        config_json TEXT,
        allowed_hosts TEXT NOT NULL DEFAULT '',
        is_custom INTEGER NOT NULL DEFAULT 0,
        last_success_at TEXT,
        last_failure_at TEXT,
        last_error TEXT,
        created_at TEXT,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS discovery_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_id TEXT NOT NULL,
        connector TEXT,
        query TEXT,
        trigger TEXT,
        started_at TEXT,
        finished_at TEXT,
        status TEXT DEFAULT 'running',
        track_filter TEXT DEFAULT 'both',
        stats_json TEXT,
        error TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS discovery_candidates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_id TEXT NOT NULL,
        run_id INTEGER,
        entity_type TEXT NOT NULL,
        external_id TEXT,
        name TEXT,
        organization TEXT,
        university TEXT,
        country TEXT,
        url TEXT,
        summary TEXT,
        payload_json TEXT,
        claims_json TEXT,
        evidence_json TEXT,
        confidence REAL,
        relevance_json TEXT,
        dedup_key TEXT,
        degree_track TEXT NOT NULL DEFAULT 'unknown',
        application_url TEXT,
        deadline_date TEXT,
        opportunity_status TEXT NOT NULL DEFAULT 'undated',
        first_seen_at TEXT,
        last_seen_at TEXT,
        matched_entity_type TEXT,
        matched_entity_id TEXT,
        match_confidence TEXT DEFAULT 'new',
        match_reason TEXT,
        review_status TEXT DEFAULT 'pending',
        duplicate_of INTEGER,
        discovered_at TEXT,
        updated_at TEXT,
        reviewed_at TEXT,
        reviewer TEXT,
        notes TEXT,
        promoted_entity_id TEXT,
        UNIQUE(source_id, entity_type, external_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS discovery_claims (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        candidate_id INTEGER NOT NULL REFERENCES discovery_candidates(id) ON DELETE CASCADE,
        field_name TEXT,
        claim_text TEXT,
        source_url TEXT,
        excerpt TEXT,
        access_date TEXT,
        verification_status TEXT DEFAULT 'unverified',
        reviewer TEXT,
        last_verified_date TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS discovery_source_documents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_id TEXT,
        url TEXT,
        fetched_at TEXT,
        etag TEXT,
        last_modified TEXT,
        content_hash TEXT,
        status_code INTEGER,
        content_type TEXT,
        excerpt TEXT,
        changed INTEGER DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS discovery_review_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        candidate_id INTEGER,
        action TEXT,
        old_status TEXT,
        new_status TEXT,
        note TEXT,
        reviewer TEXT,
        at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        name TEXT PRIMARY KEY,
        applied_at TEXT,
        version INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS discovery_settings (
        key TEXT PRIMARY KEY,
        value TEXT,
        updated_at TEXT
    )
    """
]
DISCOVERY_INDEXES: list[str] = [
    "CREATE INDEX IF NOT EXISTS idx_disc_candidates_status ON discovery_candidates(review_status)",
    "CREATE INDEX IF NOT EXISTS idx_disc_candidates_entity ON discovery_candidates(entity_type)",
    "CREATE INDEX IF NOT EXISTS idx_disc_candidates_source ON discovery_candidates(source_id)",
    "CREATE INDEX IF NOT EXISTS idx_disc_candidates_dedup ON discovery_candidates(dedup_key)",
    "CREATE INDEX IF NOT EXISTS idx_disc_candidates_track ON discovery_candidates(degree_track)",
    "CREATE INDEX IF NOT EXISTS idx_disc_candidates_opp_status ON discovery_candidates(opportunity_status)",
    "CREATE INDEX IF NOT EXISTS idx_disc_candidates_deadline ON discovery_candidates(deadline_date)",
    "CREATE INDEX IF NOT EXISTS idx_disc_candidates_matched ON discovery_candidates(matched_entity_type, matched_entity_id)",
    "CREATE INDEX IF NOT EXISTS idx_disc_claims_candidate ON discovery_claims(candidate_id)",
    "CREATE INDEX IF NOT EXISTS idx_disc_runs_source ON discovery_runs(source_id, started_at)",
    "CREATE INDEX IF NOT EXISTS idx_disc_docs_source_url ON discovery_source_documents(source_id, url)",
    "CREATE INDEX IF NOT EXISTS idx_disc_history_candidate ON discovery_review_history(candidate_id)",
]

_PROFESSOR_STATUSES = ('not_contacted','contacted','replied_template','replied_no_funding','replied_interested',
                        'replied_rejected','no_response','needs_follow_up','conditional_accept','withdrawn','new')
_PROFESSOR_STATUS_SQL = ",".join("'" + s + "'" for s in _PROFESSOR_STATUSES)

# Database-boundary validation for discovery enums/ranges and professor status/stage.
CONSTRAINTS: list[str] = [
    """CREATE TRIGGER IF NOT EXISTS trg_disc_cand_status_ins
        BEFORE INSERT ON discovery_candidates
        WHEN NEW.review_status IS NULL OR NEW.review_status NOT IN ('pending','needs_review','needs_evidence','approved','rejected','deferred','duplicate')
        BEGIN SELECT RAISE(ABORT, 'invalid discovery_candidates.review_status'); END""",
    """CREATE TRIGGER IF NOT EXISTS trg_disc_cand_status_upd
        BEFORE UPDATE OF review_status ON discovery_candidates
        WHEN NEW.review_status IS NULL OR NEW.review_status NOT IN ('pending','needs_review','needs_evidence','approved','rejected','deferred','duplicate')
        BEGIN SELECT RAISE(ABORT, 'invalid discovery_candidates.review_status'); END""",
    """CREATE TRIGGER IF NOT EXISTS trg_disc_cand_conf_ins
        BEFORE INSERT ON discovery_candidates
        WHEN NEW.match_confidence IS NULL OR NEW.match_confidence NOT IN ('new','possible','confident')
        BEGIN SELECT RAISE(ABORT, 'invalid discovery_candidates.match_confidence'); END""",
    """CREATE TRIGGER IF NOT EXISTS trg_disc_cand_conf_upd
        BEFORE UPDATE OF match_confidence ON discovery_candidates
        WHEN NEW.match_confidence IS NULL OR NEW.match_confidence NOT IN ('new','possible','confident')
        BEGIN SELECT RAISE(ABORT, 'invalid discovery_candidates.match_confidence'); END""",
    """CREATE TRIGGER IF NOT EXISTS trg_disc_cand_score_ins
        BEFORE INSERT ON discovery_candidates
        WHEN NEW.confidence IS NOT NULL AND (NEW.confidence < 0 OR NEW.confidence > 1)
        BEGIN SELECT RAISE(ABORT, 'confidence must be between 0 and 1'); END""",
    """CREATE TRIGGER IF NOT EXISTS trg_disc_cand_score_upd
        BEFORE UPDATE OF confidence ON discovery_candidates
        WHEN NEW.confidence IS NOT NULL AND (NEW.confidence < 0 OR NEW.confidence > 1)
        BEGIN SELECT RAISE(ABORT, 'confidence must be between 0 and 1'); END""",
    """CREATE TRIGGER IF NOT EXISTS trg_disc_run_status_ins
        BEFORE INSERT ON discovery_runs
        WHEN NEW.status IS NULL OR NEW.status NOT IN ('running','completed','completed_with_errors','failed')
        BEGIN SELECT RAISE(ABORT, 'invalid discovery_runs.status'); END""",
    """CREATE TRIGGER IF NOT EXISTS trg_disc_run_status_upd
        BEFORE UPDATE OF status ON discovery_runs
        WHEN NEW.status IS NULL OR NEW.status NOT IN ('running','completed','completed_with_errors','failed')
        BEGIN SELECT RAISE(ABORT, 'invalid discovery_runs.status'); END""",
    """CREATE TRIGGER IF NOT EXISTS trg_disc_cand_track_ins
        BEFORE INSERT ON discovery_candidates
        WHEN NEW.degree_track IS NULL OR NEW.degree_track NOT IN ('masters','phd','both','postdoc','undergrad','unknown')
        BEGIN SELECT RAISE(ABORT, 'invalid discovery_candidates.degree_track'); END""",
    """CREATE TRIGGER IF NOT EXISTS trg_disc_cand_track_upd
        BEFORE UPDATE OF degree_track ON discovery_candidates
        WHEN NEW.degree_track IS NULL OR NEW.degree_track NOT IN ('masters','phd','both','postdoc','undergrad','unknown')
        BEGIN SELECT RAISE(ABORT, 'invalid discovery_candidates.degree_track'); END""",
    """CREATE TRIGGER IF NOT EXISTS trg_disc_run_track_ins
        BEFORE INSERT ON discovery_runs
        WHEN NEW.track_filter IS NOT NULL AND NEW.track_filter NOT IN ('masters','phd','both')
        BEGIN SELECT RAISE(ABORT, 'invalid discovery_runs.track_filter'); END""",
    """CREATE TRIGGER IF NOT EXISTS trg_disc_run_track_upd
        BEFORE UPDATE OF track_filter ON discovery_runs
        WHEN NEW.track_filter IS NOT NULL AND NEW.track_filter NOT IN ('masters','phd','both')
        BEGIN SELECT RAISE(ABORT, 'invalid discovery_runs.track_filter'); END""",
    f"""CREATE TRIGGER IF NOT EXISTS trg_prof_status_ins
        BEFORE INSERT ON professors
        WHEN NEW.status IS NOT NULL AND NEW.status NOT IN ({_PROFESSOR_STATUS_SQL})
        BEGIN SELECT RAISE(ABORT, 'invalid professors.status'); END""",
    f"""CREATE TRIGGER IF NOT EXISTS trg_prof_status_upd
        BEFORE UPDATE OF status ON professors
        WHEN NEW.status IS NOT NULL AND NEW.status NOT IN ({_PROFESSOR_STATUS_SQL})
        BEGIN SELECT RAISE(ABORT, 'invalid professors.status'); END""",
    """CREATE TRIGGER IF NOT EXISTS trg_prof_stage_ins
        BEFORE INSERT ON professors
        WHEN NEW.stage IS NOT NULL AND NEW.stage NOT IN ('triaged','deep_reviewed')
        BEGIN SELECT RAISE(ABORT, 'invalid professors.stage'); END""",
    """CREATE TRIGGER IF NOT EXISTS trg_prof_stage_upd
        BEFORE UPDATE OF stage ON professors
        WHEN NEW.stage IS NOT NULL AND NEW.stage NOT IN ('triaged','deep_reviewed')
        BEGIN SELECT RAISE(ABORT, 'invalid professors.stage'); END""",
]

DDL = DDL + SCHOLARSHIP_DDL + DISCOVERY_DDL

INDEXES: list[str] = [
    "CREATE INDEX IF NOT EXISTS idx_professors_status ON professors(status)",
    "CREATE INDEX IF NOT EXISTS idx_professors_stage ON professors(stage)",
    "CREATE INDEX IF NOT EXISTS idx_professors_country ON professors(location_country)",
    "CREATE INDEX IF NOT EXISTS idx_status_history_prof ON status_history(professor_id)",
    """CREATE INDEX IF NOT EXISTS idx_status_history_gmail_msg_id
       ON status_history(gmail_message_id) WHERE gmail_message_id IS NOT NULL""",
    "CREATE INDEX IF NOT EXISTS idx_evidence_professor ON evidence(professor_id)",
    "CREATE INDEX IF NOT EXISTS idx_sources_professor ON sources(professor_id)",
    "CREATE INDEX IF NOT EXISTS idx_university_programs_university ON university_programs(university)",
    """CREATE INDEX IF NOT EXISTS idx_program_deadlines_program
       ON program_deadlines(university_program_id)""",
    "CREATE INDEX IF NOT EXISTS idx_program_deadlines_date ON program_deadlines(deadline_date)",
    "CREATE INDEX IF NOT EXISTS idx_scholarships_archived_prog ON scholarships(archived, university_program_id)",
    "CREATE INDEX IF NOT EXISTS idx_applications_prog_sch ON applications(program_id, scholarship_id)",
    "CREATE INDEX IF NOT EXISTS idx_disc_candidates_country ON discovery_candidates(country)",
    "CREATE INDEX IF NOT EXISTS idx_disc_candidates_dup_of ON discovery_candidates(duplicate_of)",
    "CREATE INDEX IF NOT EXISTS idx_disc_candidates_run_id ON discovery_candidates(run_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_tasks_status ON agent_tasks(status)",
    "CREATE INDEX IF NOT EXISTS idx_agent_tasks_professor_type ON agent_tasks(professor_id, task_type)",
    "CREATE INDEX IF NOT EXISTS idx_paper_recs_professor ON paper_recommendations(professor_id)",
    """CREATE INDEX IF NOT EXISTS idx_paper_recs_professor_year
       ON paper_recommendations(professor_id, year DESC)""",
    "CREATE INDEX IF NOT EXISTS idx_positions_status ON positions(status)",
    "CREATE INDEX IF NOT EXISTS idx_positions_source_email ON positions(source_email_id)",
    "CREATE INDEX IF NOT EXISTS idx_app_events_app ON application_events(application_id)",
] + SCHOLARSHIP_INDEXES + DISCOVERY_INDEXES


def create_all(conn: sqlite3.Connection) -> None:
    """Idempotent schema creation. Safe to run repeatedly."""
    conn.execute("PRAGMA journal_mode=WAL")
    for stmt in DDL:
        conn.execute(stmt)
    for stmt in INDEXES:
        conn.execute(stmt)
    for stmt in CONSTRAINTS:
        conn.execute(stmt)
    conn.commit()
