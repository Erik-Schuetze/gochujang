CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    trigger TEXT,
    mode TEXT,
    config_json TEXT,
    model_meta_json TEXT,
    budget_json TEXT,
    summary TEXT,
    last_step INTEGER NOT NULL DEFAULT 0,
    pid INTEGER,
    prompt_sha256 TEXT,
    config_sha256 TEXT,
    server_json TEXT,
    git_commit TEXT,
    overrides_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_status ON sessions(status, started_at);

CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    n INTEGER NOT NULL,
    phase TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    detail_json TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(session_id, n)
);

CREATE TABLE IF NOT EXISTS observations (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    world TEXT NOT NULL,
    action TEXT NOT NULL,
    action_json TEXT,
    content TEXT NOT NULL,
    features_json TEXT,
    noise_estimate REAL,
    is_heldout INTEGER NOT NULL DEFAULT 0,
    source TEXT,
    trust TEXT NOT NULL DEFAULT 'harness',
    content_hash TEXT,
    requested_url TEXT,
    final_url TEXT,
    retrieved_at TEXT,
    http_status INTEGER,
    content_type TEXT,
    raw_sha256 TEXT,
    provenance_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_obs_world ON observations(world, created_at);
CREATE INDEX IF NOT EXISTS idx_obs_session ON observations(session_id);

CREATE TABLE IF NOT EXISTS observation_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    observation_id TEXT NOT NULL REFERENCES observations(id) ON DELETE CASCADE,
    rank INTEGER,
    url TEXT,
    title TEXT,
    snippet TEXT,
    engine TEXT,
    retrieved_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_obs_sources_obs
    ON observation_sources(observation_id, rank);

CREATE TABLE IF NOT EXISTS questions (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    text TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'exploratory',
    status TEXT NOT NULL DEFAULT 'open',
    scope TEXT,
    measurable_outcome TEXT,
    falsification TEXT,
    required_evidence TEXT,
    estimated_cost REAL,
    expected_lp_json TEXT,
    origin_json TEXT,
    mission_link TEXT,
    parent_id TEXT,
    predicted_lp REAL,
    realized_lp REAL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_questions_status ON questions(status, created_at);

CREATE TABLE IF NOT EXISTS question_events (
    id TEXT PRIMARY KEY,
    question_id TEXT NOT NULL REFERENCES questions(id),
    event TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT NOT NULL,
    note TEXT,
    evidence_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_qevents_question
    ON question_events(question_id, created_at);

CREATE TABLE IF NOT EXISTS theories (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    question_id TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    kind TEXT NOT NULL DEFAULT 'theory',
    statement TEXT NOT NULL,
    scope TEXT,
    mechanism TEXT,
    assumptions TEXT,
    parameters_json TEXT,
    competing_json TEXT,
    confidence REAL,
    model_kind TEXT,
    model_path TEXT,
    model_hash TEXT,
    created_at TEXT NOT NULL,
    supersedes TEXT
);
CREATE INDEX IF NOT EXISTS idx_theories_question ON theories(question_id);

CREATE TABLE IF NOT EXISTS predictions (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    theory_id TEXT,
    question_id TEXT,
    target_json TEXT NOT NULL,
    expected_json TEXT NOT NULL,
    target_key TEXT,
    context_json TEXT,
    probability REAL,
    tolerance REAL,
    error_kind TEXT,
    error_value REAL,
    brier REAL,
    resolved INTEGER NOT NULL DEFAULT 0,
    resolved_at TEXT,
    resolved_by_kind TEXT,
    resolved_by_id TEXT,
    resolved_session_id TEXT,
    resolution_note TEXT,
    is_heldout INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pred_unresolved ON predictions(resolved, created_at);

CREATE TABLE IF NOT EXISTS revisions (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    theory_id TEXT NOT NULL,
    from_version INTEGER,
    to_version INTEGER,
    reason TEXT NOT NULL,
    prediction_error_ids TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS actions (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    question_id TEXT,
    action_json TEXT NOT NULL,
    cost REAL,
    expected_lp REAL,
    chosen INTEGER NOT NULL DEFAULT 0,
    rationale TEXT,
    realized_gain REAL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS surprises (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    prediction_id TEXT,
    expected_json TEXT,
    observed_json TEXT,
    error_value REAL,
    classification TEXT NOT NULL DEFAULT 'unknown',
    noise_estimate REAL,
    follow_up TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS experiments (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    question_id TEXT,
    theory_id TEXT,
    prediction_id TEXT,
    title TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'exploratory',
    protocol TEXT,
    criteria_json TEXT,
    entrypoint TEXT NOT NULL,
    frozen_dir TEXT NOT NULL,
    code_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'frozen',
    result_json TEXT,
    conclusion TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS experiment_runs (
    id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    exit_code INTEGER,
    stdout_path TEXT,
    stderr_path TEXT,
    stdout_sha TEXT,
    metrics_json TEXT,
    artifacts_json TEXT,
    env_hash TEXT,
    seed INTEGER,
    wall_time REAL,
    status TEXT NOT NULL DEFAULT 'running',
    intent_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_experiment ON experiment_runs(experiment_id, created_at);

CREATE TABLE IF NOT EXISTS episodes (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    outcome TEXT,
    tags TEXT,
    artifacts_json TEXT,
    causal_summary TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_episodes_session ON episodes(session_id, created_at);

CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'file',
    path TEXT NOT NULL,
    hash TEXT,
    size INTEGER,
    manifest_json TEXT,
    content_type TEXT,
    step_id INTEGER,
    source TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS retrieval_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    query TEXT,
    result_ids_json TEXT,
    used INTEGER NOT NULL DEFAULT 0,
    helped INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notes (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    text TEXT NOT NULL,
    observation_ids TEXT,
    created_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS observations_fts USING fts5(
    obs_id UNINDEXED, content, features_json
);
CREATE VIRTUAL TABLE IF NOT EXISTS questions_fts USING fts5(
    q_id UNINDEXED, text, measurable_outcome, falsification
);
CREATE VIRTUAL TABLE IF NOT EXISTS theories_fts USING fts5(
    t_id UNINDEXED, statement, mechanism, scope
);
CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(
    e_id UNINDEXED, title, summary, causal_summary
);
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
    n_id UNINDEXED, text
);
