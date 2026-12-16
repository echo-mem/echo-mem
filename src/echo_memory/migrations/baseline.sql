--
-- Echo Memory: the whole schema, for a database that has none.
--
-- This is the FRESH INSTALL path and the only one that does not need Apache
-- AGE. Migration 0001 opens with `CREATE EXTENSION age`, so a chain that
-- starts at 0001 cannot run on a server without it - which is every managed
-- Postgres but Azure Flexible Server and Alibaba ApsaraDB. The chain is kept
-- for the deployments already part way along it; a database with no
-- `alembic_version` and no tables of ours gets this file instead and is then
-- stamped at the chain's head.
--
-- GENERATED, not hand written: `pg_dump --schema-only` of a database built by
-- running the chain to head, with the empty `ag_catalog` schema removed.
-- `tests/integration/test_the_two_install_paths_agree.py` builds a database
-- each way and compares every table, column, index, constraint, sequence and
-- default. Edit a migration and that test tells you this file is stale; edit
-- this file by hand and it tells you the same thing.
--
-- Regenerate with `python -m echo_memory.migrations.regenerate_baseline`.
--

--
-- PostgreSQL database dump
--


SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: vector; Type: EXTENSION; Schema: -; Owner: -
--

CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;


--
-- Name: audit_mutation_type; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.audit_mutation_type AS ENUM (
    'created',
    'invalidated',
    'fact_superseded',
    'entity_resolved',
    'causal_hint_set',
    'causal_hint_cleared',
    'relation_declared',
    'relation_revoked',
    'relation_aliased',
    'relation_unaliased'
);


--
-- Name: trial_observation_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.trial_observation_kind AS ENUM (
    'recall_save',
    'duplicate_node',
    'not_duplicate',
    'bad_merge',
    'merge_ok'
);


SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: alembic_version; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.alembic_version (
    version_num character varying(32) NOT NULL
);


--
-- Name: audit_entry; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.audit_entry (
    id bigint NOT NULL,
    "timestamp" timestamp with time zone DEFAULT now() NOT NULL,
    mutation_type public.audit_mutation_type NOT NULL,
    affected_edge_ids bigint[],
    affected_node_id bigint,
    before_fact text,
    after_fact text,
    session_id text NOT NULL,
    summary text NOT NULL,
    resolution_detail text,
    group_id text NOT NULL,
    writer_version text
);


--
-- Name: audit_entry_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.audit_entry_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: audit_entry_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.audit_entry_id_seq OWNED BY public.audit_entry.id;


--
-- Name: bootstrap_state; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bootstrap_state (
    id boolean DEFAULT true NOT NULL,
    discovered_at timestamp with time zone DEFAULT now() NOT NULL,
    n_found integer DEFAULT 0 NOT NULL,
    CONSTRAINT bootstrap_state_id_check CHECK (id)
);


--
-- Name: bundle_registry; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bundle_registry (
    bundle_id text NOT NULL,
    direction text NOT NULL,
    group_id text NOT NULL,
    peer_deployment text,
    peer_account text,
    format_version integer NOT NULL,
    content_digest text NOT NULL,
    signature_alg text,
    signature_key_id text,
    fact_count integer DEFAULT 0 NOT NULL,
    redaction_policy_id text,
    state text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    promoted_at timestamp with time zone,
    revoked_at timestamp with time zone,
    source_chain_head jsonb,
    detail jsonb,
    CONSTRAINT bundle_registry_direction_check CHECK ((direction = ANY (ARRAY['export'::text, 'import'::text]))),
    CONSTRAINT bundle_registry_state_check CHECK ((state = ANY (ARRAY['created'::text, 'quarantined'::text, 'promoted'::text, 'revoked'::text, 'rejected'::text])))
);


--
-- Name: causal_hint_scan; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.causal_hint_scan (
    edge_id bigint NOT NULL,
    group_id text NOT NULL,
    verdict text NOT NULL,
    hint text,
    quote text,
    model text,
    scanned_at timestamp with time zone DEFAULT now() NOT NULL,
    applied_at timestamp with time zone
);


--
-- Name: embedding_model; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.embedding_model (
    singleton boolean DEFAULT true NOT NULL,
    model text NOT NULL,
    set_at timestamp with time zone DEFAULT now() NOT NULL,
    reembedded_at timestamp with time zone,
    CONSTRAINT embedding_model_singleton_check CHECK (singleton)
);


--
-- Name: erasure_event; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.erasure_event (
    id bigint NOT NULL,
    requested_at timestamp with time zone DEFAULT now() NOT NULL,
    completed_at timestamp with time zone,
    status text NOT NULL,
    group_id text NOT NULL,
    verb text NOT NULL,
    subject_digest text,
    n_edges integer DEFAULT 0 NOT NULL,
    n_nodes integer DEFAULT 0 NOT NULL,
    n_audit_rows integer DEFAULT 0 NOT NULL,
    reason text,
    requested_by text NOT NULL,
    request_ref text
);


--
-- Name: erasure_event_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.erasure_event_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: erasure_event_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.erasure_event_id_seq OWNED BY public.erasure_event.id;


--
-- Name: eval_judgement; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.eval_judgement (
    question_id integer NOT NULL,
    edge_id text NOT NULL,
    relevant boolean NOT NULL,
    note text,
    judged_by text NOT NULL,
    judged_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: eval_question; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.eval_question (
    id integer NOT NULL,
    group_id text NOT NULL,
    text text NOT NULL,
    subject text,
    retriever_sha text,
    author text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    opened_at timestamp with time zone
);


--
-- Name: eval_question_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.eval_question_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: eval_question_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.eval_question_id_seq OWNED BY public.eval_question.id;


--
-- Name: eval_run; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.eval_run (
    question_id integer NOT NULL,
    configuration text NOT NULL,
    returned text[] NOT NULL,
    retriever_sha text,
    ran_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: event_inbox; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.event_inbox (
    event_id text NOT NULL,
    group_id text NOT NULL,
    event_type text NOT NULL,
    schema_version integer NOT NULL,
    envelope jsonb NOT NULL,
    occurred_at timestamp with time zone NOT NULL,
    received_at timestamp with time zone DEFAULT now() NOT NULL,
    state text DEFAULT 'pending'::text NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    processed_at timestamp with time zone,
    error text,
    applied_edge_ids text[],
    CONSTRAINT event_inbox_state_check CHECK ((state = ANY (ARRAY['pending'::text, 'applied'::text, 'rejected'::text, 'quarantined'::text])))
);


--
-- Name: evidence; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evidence (
    id text NOT NULL,
    group_id text NOT NULL,
    kind text NOT NULL,
    uri text,
    content_digest text,
    detail jsonb,
    reporter_agent text NOT NULL,
    reporter_run text,
    occurred_at timestamp with time zone,
    received_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT evidence_kind_check CHECK ((kind = ANY (ARRAY['deployment'::text, 'test_run'::text, 'human_correction'::text, 'metric'::text, 'external_doc'::text, 'attestation'::text])))
);


--
-- Name: fact_attestation; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.fact_attestation (
    id bigint NOT NULL,
    edge_id bigint NOT NULL,
    group_id text NOT NULL,
    seq bigint NOT NULL,
    prev_digest text NOT NULL,
    digest text NOT NULL,
    keyed boolean NOT NULL,
    attested_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: fact_attestation_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.fact_attestation_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: fact_attestation_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.fact_attestation_id_seq OWNED BY public.fact_attestation.id;


--
-- Name: fact_embedding; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.fact_embedding (
    edge_id bigint NOT NULL,
    group_id text NOT NULL,
    embedding public.vector(384) NOT NULL
);


--
-- Name: fact_evidence; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.fact_evidence (
    edge_id bigint NOT NULL,
    evidence_id text NOT NULL,
    group_id text NOT NULL,
    linked_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: fact_verification; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.fact_verification (
    id bigint NOT NULL,
    edge_id bigint NOT NULL,
    group_id text NOT NULL,
    state text NOT NULL,
    verifier_kind text NOT NULL,
    verifier_id text NOT NULL,
    method text NOT NULL,
    policy_id text,
    evidence_ids text[] DEFAULT '{}'::text[] NOT NULL,
    scope jsonb,
    verified_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone,
    detail text,
    CONSTRAINT fact_verification_state_check CHECK ((state = ANY (ARRAY['unverified'::text, 'evidence_backed'::text, 'verified'::text, 'disputed'::text, 'stale'::text, 'rejected'::text]))),
    CONSTRAINT fact_verification_verifier_kind_check CHECK ((verifier_kind = ANY (ARRAY['human'::text, 'service'::text, 'rule'::text])))
);


--
-- Name: fact_verification_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.fact_verification_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: fact_verification_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.fact_verification_id_seq OWNED BY public.fact_verification.id;


--
-- Name: graph_edge; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.graph_edge (
    edge_id bigint NOT NULL,
    group_id text NOT NULL,
    start_id bigint NOT NULL,
    end_id bigint NOT NULL,
    relation_type text NOT NULL,
    fact text NOT NULL,
    confidence text NOT NULL,
    causal_hint text,
    causal_hint_origin text,
    t_valid bigint NOT NULL,
    t_invalid bigint,
    project text,
    agent_id text,
    provenance jsonb DEFAULT '{}'::jsonb NOT NULL,
    extra jsonb DEFAULT '{}'::jsonb NOT NULL,
    t_created bigint NOT NULL,
    t_expired bigint
);


--
-- Name: graph_edge_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.graph_edge_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: graph_node; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.graph_node (
    node_id bigint NOT NULL,
    group_id text NOT NULL,
    name text NOT NULL,
    type text NOT NULL,
    aliases text[] DEFAULT '{}'::text[] NOT NULL,
    extra jsonb DEFAULT '{}'::jsonb NOT NULL
);


--
-- Name: graph_node_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.graph_node_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: group_state; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.group_state (
    group_id text NOT NULL,
    write_episode_count integer DEFAULT 0 NOT NULL,
    graph_epoch bigint DEFAULT 0 NOT NULL
);


--
-- Name: lexical_scope; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.lexical_scope (
    group_id text NOT NULL,
    doc_count bigint NOT NULL,
    avg_doc_length double precision NOT NULL,
    refreshed_at timestamp with time zone DEFAULT now() NOT NULL,
    refreshed_docs bigint NOT NULL,
    refreshed_write_count bigint
);


--
-- Name: lexical_term; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.lexical_term (
    group_id text NOT NULL,
    lexeme text NOT NULL,
    doc_count bigint NOT NULL
);


--
-- Name: node_embedding; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.node_embedding (
    node_id bigint NOT NULL,
    group_id text NOT NULL,
    embedding public.vector(384) NOT NULL
);


--
-- Name: pending_ingest; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.pending_ingest (
    path text NOT NULL,
    project text NOT NULL,
    digest text NOT NULL,
    noticed_at timestamp with time zone DEFAULT now() NOT NULL,
    ingested_at timestamp with time zone,
    source text DEFAULT 'file'::text NOT NULL,
    ingested_by_session text
);


--
-- Name: project_analysis; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.project_analysis (
    project text NOT NULL,
    analysed_at timestamp with time zone DEFAULT now() NOT NULL,
    n_facts integer DEFAULT 0 NOT NULL,
    sources text[] DEFAULT '{}'::text[] NOT NULL
);


--
-- Name: read_event; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.read_event (
    id bigint NOT NULL,
    group_id text NOT NULL,
    kind text NOT NULL,
    n_facts integer DEFAULT 0 NOT NULL,
    injected_chars integer DEFAULT 0 NOT NULL,
    at timestamp with time zone DEFAULT now() NOT NULL,
    project text,
    session_id text,
    agent_id text,
    returned_fact_ids text[]
);


--
-- Name: read_event_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.read_event_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: read_event_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.read_event_id_seq OWNED BY public.read_event.id;


--
-- Name: relation_alias; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.relation_alias (
    group_id text NOT NULL,
    alias text NOT NULL,
    canonical text NOT NULL,
    declared_by text NOT NULL,
    declared_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT relation_alias_not_itself CHECK ((alias <> canonical))
);


--
-- Name: relation_cardinality; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.relation_cardinality (
    group_id text NOT NULL,
    relation_type text NOT NULL,
    cardinality text NOT NULL,
    declared_by text NOT NULL,
    declared_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT relation_cardinality_cardinality_check CHECK ((cardinality = ANY (ARRAY['single'::text, 'multi'::text])))
);


--
-- Name: retention_policy; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.retention_policy (
    id bigint NOT NULL,
    group_id text NOT NULL,
    max_age_days integer NOT NULL,
    reason text NOT NULL,
    decided_by text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    retired_at timestamp with time zone,
    CONSTRAINT retention_policy_max_age_days_check CHECK ((max_age_days > 0))
);


--
-- Name: retention_policy_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.retention_policy_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: retention_policy_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.retention_policy_id_seq OWNED BY public.retention_policy.id;


--
-- Name: schema_moment; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.schema_moment (
    name text NOT NULL,
    occurred_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: session_activity; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.session_activity (
    session_id text NOT NULL,
    project text NOT NULL,
    n_edits integer DEFAULT 0 NOT NULL,
    first_at timestamp with time zone DEFAULT now() NOT NULL,
    last_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: stop_gate_fired; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.stop_gate_fired (
    session_id text NOT NULL,
    project text NOT NULL,
    n_files integer DEFAULT 0 NOT NULL,
    at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: trial_observation; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.trial_observation (
    id bigint NOT NULL,
    "timestamp" timestamp with time zone DEFAULT now() NOT NULL,
    kind public.trial_observation_kind NOT NULL,
    group_id text NOT NULL,
    note text NOT NULL,
    written_by text,
    recalled_by text,
    node_ids text[],
    audit_entry_id bigint,
    retracted_at timestamp with time zone,
    retracted_reason text,
    delivery text,
    CONSTRAINT trial_observation_retraction_has_a_reason CHECK (((retracted_at IS NULL) OR (retracted_reason IS NOT NULL)))
);


--
-- Name: trial_observation_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.trial_observation_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: trial_observation_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.trial_observation_id_seq OWNED BY public.trial_observation.id;


--
-- Name: trial_run; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.trial_run (
    started_on date NOT NULL,
    cap_days integer DEFAULT 21 NOT NULL,
    id bigint NOT NULL,
    ended_on date,
    ended_reason text,
    CONSTRAINT trial_run_close_has_a_reason CHECK (((ended_on IS NULL) OR (ended_reason IS NOT NULL)))
);


--
-- Name: trial_run_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.trial_run ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.trial_run_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: verification_attestation; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.verification_attestation (
    id bigint NOT NULL,
    verification_id bigint NOT NULL,
    group_id text NOT NULL,
    chain_version integer DEFAULT 1 NOT NULL,
    seq bigint NOT NULL,
    prev_digest text NOT NULL,
    digest text NOT NULL,
    alg text NOT NULL,
    key_id text NOT NULL,
    attested_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: verification_attestation_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.verification_attestation_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: verification_attestation_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.verification_attestation_id_seq OWNED BY public.verification_attestation.id;


--
-- Name: audit_entry id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_entry ALTER COLUMN id SET DEFAULT nextval('public.audit_entry_id_seq'::regclass);


--
-- Name: erasure_event id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.erasure_event ALTER COLUMN id SET DEFAULT nextval('public.erasure_event_id_seq'::regclass);


--
-- Name: eval_question id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.eval_question ALTER COLUMN id SET DEFAULT nextval('public.eval_question_id_seq'::regclass);


--
-- Name: fact_attestation id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fact_attestation ALTER COLUMN id SET DEFAULT nextval('public.fact_attestation_id_seq'::regclass);


--
-- Name: fact_verification id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fact_verification ALTER COLUMN id SET DEFAULT nextval('public.fact_verification_id_seq'::regclass);


--
-- Name: read_event id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.read_event ALTER COLUMN id SET DEFAULT nextval('public.read_event_id_seq'::regclass);


--
-- Name: retention_policy id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.retention_policy ALTER COLUMN id SET DEFAULT nextval('public.retention_policy_id_seq'::regclass);


--
-- Name: trial_observation id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.trial_observation ALTER COLUMN id SET DEFAULT nextval('public.trial_observation_id_seq'::regclass);


--
-- Name: verification_attestation id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.verification_attestation ALTER COLUMN id SET DEFAULT nextval('public.verification_attestation_id_seq'::regclass);


--
-- Name: alembic_version alembic_version_pkc; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.alembic_version
    ADD CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num);


--
-- Name: audit_entry audit_entry_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_entry
    ADD CONSTRAINT audit_entry_pkey PRIMARY KEY (id);


--
-- Name: bootstrap_state bootstrap_state_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bootstrap_state
    ADD CONSTRAINT bootstrap_state_pkey PRIMARY KEY (id);


--
-- Name: bundle_registry bundle_registry_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bundle_registry
    ADD CONSTRAINT bundle_registry_pkey PRIMARY KEY (group_id, bundle_id);


--
-- Name: causal_hint_scan causal_hint_scan_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.causal_hint_scan
    ADD CONSTRAINT causal_hint_scan_pkey PRIMARY KEY (edge_id);


--
-- Name: embedding_model embedding_model_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.embedding_model
    ADD CONSTRAINT embedding_model_pkey PRIMARY KEY (singleton);


--
-- Name: erasure_event erasure_event_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.erasure_event
    ADD CONSTRAINT erasure_event_pkey PRIMARY KEY (id);


--
-- Name: eval_judgement eval_judgement_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.eval_judgement
    ADD CONSTRAINT eval_judgement_pkey PRIMARY KEY (question_id, edge_id, judged_by);


--
-- Name: eval_question eval_question_group_id_text_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.eval_question
    ADD CONSTRAINT eval_question_group_id_text_key UNIQUE (group_id, text);


--
-- Name: eval_question eval_question_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.eval_question
    ADD CONSTRAINT eval_question_pkey PRIMARY KEY (id);


--
-- Name: eval_run eval_run_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.eval_run
    ADD CONSTRAINT eval_run_pkey PRIMARY KEY (question_id, configuration);


--
-- Name: event_inbox event_inbox_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.event_inbox
    ADD CONSTRAINT event_inbox_pkey PRIMARY KEY (group_id, event_id);


--
-- Name: evidence evidence_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence
    ADD CONSTRAINT evidence_pkey PRIMARY KEY (id);


--
-- Name: fact_attestation fact_attestation_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fact_attestation
    ADD CONSTRAINT fact_attestation_pkey PRIMARY KEY (id);


--
-- Name: fact_embedding fact_embedding_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fact_embedding
    ADD CONSTRAINT fact_embedding_pkey PRIMARY KEY (edge_id);


--
-- Name: fact_evidence fact_evidence_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fact_evidence
    ADD CONSTRAINT fact_evidence_pkey PRIMARY KEY (edge_id, evidence_id);


--
-- Name: fact_verification fact_verification_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fact_verification
    ADD CONSTRAINT fact_verification_pkey PRIMARY KEY (id);


--
-- Name: graph_edge graph_edge_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.graph_edge
    ADD CONSTRAINT graph_edge_pkey PRIMARY KEY (edge_id);


--
-- Name: graph_node graph_node_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.graph_node
    ADD CONSTRAINT graph_node_pkey PRIMARY KEY (node_id);


--
-- Name: group_state group_state_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.group_state
    ADD CONSTRAINT group_state_pkey PRIMARY KEY (group_id);


--
-- Name: lexical_scope lexical_scope_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.lexical_scope
    ADD CONSTRAINT lexical_scope_pkey PRIMARY KEY (group_id);


--
-- Name: lexical_term lexical_term_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.lexical_term
    ADD CONSTRAINT lexical_term_pkey PRIMARY KEY (group_id, lexeme);


--
-- Name: node_embedding node_embedding_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.node_embedding
    ADD CONSTRAINT node_embedding_pkey PRIMARY KEY (node_id);


--
-- Name: pending_ingest pending_ingest_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pending_ingest
    ADD CONSTRAINT pending_ingest_pkey PRIMARY KEY (path);


--
-- Name: project_analysis project_analysis_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.project_analysis
    ADD CONSTRAINT project_analysis_pkey PRIMARY KEY (project);


--
-- Name: read_event read_event_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.read_event
    ADD CONSTRAINT read_event_pkey PRIMARY KEY (id);


--
-- Name: relation_alias relation_alias_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.relation_alias
    ADD CONSTRAINT relation_alias_pkey PRIMARY KEY (group_id, alias);


--
-- Name: relation_cardinality relation_cardinality_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.relation_cardinality
    ADD CONSTRAINT relation_cardinality_pkey PRIMARY KEY (group_id, relation_type);


--
-- Name: retention_policy retention_policy_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.retention_policy
    ADD CONSTRAINT retention_policy_pkey PRIMARY KEY (id);


--
-- Name: schema_moment schema_moment_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.schema_moment
    ADD CONSTRAINT schema_moment_pkey PRIMARY KEY (name);


--
-- Name: session_activity session_activity_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.session_activity
    ADD CONSTRAINT session_activity_pkey PRIMARY KEY (session_id);


--
-- Name: stop_gate_fired stop_gate_fired_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.stop_gate_fired
    ADD CONSTRAINT stop_gate_fired_pkey PRIMARY KEY (session_id);


--
-- Name: trial_observation trial_observation_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.trial_observation
    ADD CONSTRAINT trial_observation_pkey PRIMARY KEY (id);


--
-- Name: trial_run trial_run_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.trial_run
    ADD CONSTRAINT trial_run_pkey PRIMARY KEY (id);


--
-- Name: verification_attestation verification_attestation_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.verification_attestation
    ADD CONSTRAINT verification_attestation_pkey PRIMARY KEY (id);


--
-- Name: audit_entry_group_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX audit_entry_group_idx ON public.audit_entry USING btree (group_id, "timestamp");


--
-- Name: bundle_registry_state_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX bundle_registry_state_idx ON public.bundle_registry USING btree (state, created_at);


--
-- Name: causal_hint_scan_group_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX causal_hint_scan_group_idx ON public.causal_hint_scan USING btree (group_id, verdict);


--
-- Name: erasure_event_scope_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX erasure_event_scope_idx ON public.erasure_event USING btree (group_id, completed_at) WHERE (status = 'completed'::text);


--
-- Name: event_inbox_group_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX event_inbox_group_idx ON public.event_inbox USING btree (group_id, received_at);


--
-- Name: event_inbox_pending_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX event_inbox_pending_idx ON public.event_inbox USING btree (state, received_at) WHERE (state = 'pending'::text);


--
-- Name: evidence_group_kind_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evidence_group_kind_idx ON public.evidence USING btree (group_id, kind);


--
-- Name: evidence_group_received_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evidence_group_received_idx ON public.evidence USING btree (group_id, received_at);


--
-- Name: fact_attestation_edge_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX fact_attestation_edge_idx ON public.fact_attestation USING btree (edge_id);


--
-- Name: fact_attestation_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX fact_attestation_seq_idx ON public.fact_attestation USING btree (group_id, seq);


--
-- Name: fact_embedding_group_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX fact_embedding_group_idx ON public.fact_embedding USING btree (group_id);


--
-- Name: fact_embedding_hnsw_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX fact_embedding_hnsw_idx ON public.fact_embedding USING hnsw (embedding public.vector_ip_ops);


--
-- Name: fact_evidence_evidence_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX fact_evidence_evidence_idx ON public.fact_evidence USING btree (evidence_id);


--
-- Name: fact_verification_edge_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX fact_verification_edge_idx ON public.fact_verification USING btree (edge_id, id DESC);


--
-- Name: fact_verification_group_state_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX fact_verification_group_state_idx ON public.fact_verification USING btree (group_id, state) WHERE (state = ANY (ARRAY['verified'::text, 'disputed'::text, 'rejected'::text]));


--
-- Name: graph_edge_active_uniq; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX graph_edge_active_uniq ON public.graph_edge USING btree (group_id, start_id, end_id, relation_type) WHERE (t_invalid IS NULL);


--
-- Name: graph_edge_agent_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_edge_agent_idx ON public.graph_edge USING btree (group_id, agent_id);


--
-- Name: graph_edge_end_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_edge_end_idx ON public.graph_edge USING btree (group_id, end_id);


--
-- Name: graph_edge_fact_fts_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_edge_fact_fts_idx ON public.graph_edge USING gin (to_tsvector('english'::regconfig, fact));


--
-- Name: graph_edge_hint_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_edge_hint_idx ON public.graph_edge USING btree (group_id, causal_hint) WHERE ((causal_hint IS NOT NULL) AND (t_invalid IS NULL));


--
-- Name: graph_edge_live_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_edge_live_idx ON public.graph_edge USING btree (group_id, t_valid DESC) WHERE (t_invalid IS NULL);


--
-- Name: graph_edge_project_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_edge_project_idx ON public.graph_edge USING btree (group_id, project);


--
-- Name: graph_edge_session_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_edge_session_idx ON public.graph_edge USING btree (((provenance ->> 'session_id'::text)));


--
-- Name: graph_edge_start_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_edge_start_idx ON public.graph_edge USING btree (group_id, start_id);


--
-- Name: graph_edge_tcreated_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_edge_tcreated_idx ON public.graph_edge USING btree (group_id, t_created);


--
-- Name: graph_edge_texpired_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_edge_texpired_idx ON public.graph_edge USING btree (group_id, t_expired) WHERE (t_expired IS NOT NULL);


--
-- Name: graph_edge_tinvalid_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_edge_tinvalid_idx ON public.graph_edge USING btree (group_id, t_invalid);


--
-- Name: graph_edge_tvalid_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_edge_tvalid_idx ON public.graph_edge USING btree (group_id, t_valid);


--
-- Name: graph_node_action_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_node_action_idx ON public.graph_node USING btree (group_id) WHERE (type = 'action'::text);


--
-- Name: graph_node_aliases_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_node_aliases_idx ON public.graph_node USING gin (aliases);


--
-- Name: graph_node_decision_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_node_decision_idx ON public.graph_node USING btree (group_id) WHERE (type = 'decision'::text);


--
-- Name: graph_node_name_uniq; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX graph_node_name_uniq ON public.graph_node USING btree (group_id, lower(name));


--
-- Name: graph_node_outcome_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_node_outcome_idx ON public.graph_node USING btree (group_id) WHERE (type = 'outcome'::text);


--
-- Name: node_embedding_group_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX node_embedding_group_idx ON public.node_embedding USING btree (group_id);


--
-- Name: node_embedding_hnsw_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX node_embedding_hnsw_idx ON public.node_embedding USING hnsw (embedding public.vector_ip_ops);


--
-- Name: pending_ingest_open_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX pending_ingest_open_idx ON public.pending_ingest USING btree (project) WHERE (ingested_at IS NULL);


--
-- Name: read_event_at_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX read_event_at_idx ON public.read_event USING btree (at DESC);


--
-- Name: read_event_group_agent_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX read_event_group_agent_idx ON public.read_event USING btree (group_id, agent_id, at DESC);


--
-- Name: read_event_project_at_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX read_event_project_at_idx ON public.read_event USING btree (project, at DESC);


--
-- Name: read_event_returned_facts_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX read_event_returned_facts_idx ON public.read_event USING gin (returned_fact_ids);


--
-- Name: retention_policy_live_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX retention_policy_live_idx ON public.retention_policy USING btree (group_id) WHERE (retired_at IS NULL);


--
-- Name: retention_policy_one_live_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX retention_policy_one_live_idx ON public.retention_policy USING btree (group_id) WHERE (retired_at IS NULL);


--
-- Name: session_activity_project_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX session_activity_project_idx ON public.session_activity USING btree (project, last_at);


--
-- Name: trial_observation_audit_entry_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX trial_observation_audit_entry_idx ON public.trial_observation USING btree (audit_entry_id) WHERE (audit_entry_id IS NOT NULL);


--
-- Name: trial_observation_group_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX trial_observation_group_idx ON public.trial_observation USING btree (group_id, "timestamp");


--
-- Name: trial_observation_pair_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX trial_observation_pair_idx ON public.trial_observation USING btree (group_id, node_ids) WHERE (node_ids IS NOT NULL);


--
-- Name: trial_observation_recall_save_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX trial_observation_recall_save_idx ON public.trial_observation USING btree (group_id, written_by, note) WHERE (kind = 'recall_save'::public.trial_observation_kind);


--
-- Name: trial_run_one_open_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX trial_run_one_open_idx ON public.trial_run USING btree ((true)) WHERE (ended_on IS NULL);


--
-- Name: verification_attestation_row_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX verification_attestation_row_idx ON public.verification_attestation USING btree (verification_id);


--
-- Name: verification_attestation_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX verification_attestation_seq_idx ON public.verification_attestation USING btree (group_id, chain_version, seq);


--
-- Name: eval_judgement eval_judgement_question_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.eval_judgement
    ADD CONSTRAINT eval_judgement_question_id_fkey FOREIGN KEY (question_id) REFERENCES public.eval_question(id) ON DELETE CASCADE;


--
-- Name: eval_run eval_run_question_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.eval_run
    ADD CONSTRAINT eval_run_question_id_fkey FOREIGN KEY (question_id) REFERENCES public.eval_question(id) ON DELETE CASCADE;


--
-- Name: fact_evidence fact_evidence_evidence_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fact_evidence
    ADD CONSTRAINT fact_evidence_evidence_id_fkey FOREIGN KEY (evidence_id) REFERENCES public.evidence(id) ON DELETE CASCADE;


--
-- Name: trial_observation trial_observation_audit_entry_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.trial_observation
    ADD CONSTRAINT trial_observation_audit_entry_id_fkey FOREIGN KEY (audit_entry_id) REFERENCES public.audit_entry(id);


--
-- PostgreSQL database dump complete
--


