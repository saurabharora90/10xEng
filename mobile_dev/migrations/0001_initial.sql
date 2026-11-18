-- Coordinator baseline. Append new migrations; never edit an applied migration.

CREATE FUNCTION bump_result_revision() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    NEW.result_revision = OLD.result_revision + 1;
    RETURN NEW;
END;
$$;

CREATE FUNCTION check_changed_job() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_TABLE_NAME='jobs' THEN
        PERFORM require_job_integrity(NEW.id);
    ELSIF TG_OP='DELETE' THEN
        PERFORM require_job_integrity(OLD.job);
    ELSE
        IF TG_OP='UPDATE' AND OLD.job IS DISTINCT FROM NEW.job THEN
            PERFORM require_job_integrity(OLD.job);
        END IF;
        PERFORM require_job_integrity(NEW.job);
    END IF;
    RETURN NULL;
END;
$$;

CREATE FUNCTION check_changed_session() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    PERFORM require_job_integrity(id) FROM jobs WHERE session=NEW.id
      AND state IN ('queued','assigned','running','cancelling','interrupted');
    RETURN NULL;
END;
$$;

CREATE FUNCTION dispatch_availability_change() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    PERFORM wake_scheduler();
    RETURN NEW;
END;
$$;

CREATE FUNCTION notify_provider_binding() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE target TEXT;
BEGIN
    SELECT session INTO target FROM jobs WHERE id=NEW.job;
    PERFORM notify_session(target);
    RETURN NEW;
END;
$$;

CREATE FUNCTION notify_session(target text) RETURNS void
    LANGUAGE plpgsql
    AS $$
BEGIN
    INSERT INTO provider_work(surface,session)
    SELECT 'slack',target WHERE EXISTS(
        SELECT 1 FROM slack_inputs i JOIN jobs j ON j.id=i.job WHERE j.session=target)
    UNION SELECT 'linear',target WHERE EXISTS(
        SELECT 1 FROM linear_sessions WHERE session=target)
    UNION SELECT 'github',target WHERE EXISTS(
        SELECT 1 FROM github_requests r JOIN jobs j ON j.id=r.job WHERE j.session=target)
    ON CONFLICT(surface,session) DO UPDATE SET
        version=nextval('provider_work_version'),available_at=0;
END;
$$;

CREATE FUNCTION notify_session_change() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_TABLE_NAME='sessions' THEN
        PERFORM notify_session(NEW.id);
    ELSE
        PERFORM notify_session(NEW.session);
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION require_job_integrity(target text) RETURNS void
    LANGUAGE plpgsql
    AS $$
DECLARE row RECORD;
BEGIN
    SELECT j.*,s.worker AS assigned_worker,s.state AS session_state,
           d.job AS dispatched_job INTO row
    FROM jobs j JOIN sessions s ON s.id=j.session LEFT JOIN dispatch_outbox d ON d.job=j.id
    WHERE j.id=target;
    IF NOT FOUND THEN RETURN; END IF;
    IF row.state='queued' AND row.session_state='open' THEN
        IF row.dispatched_job IS NULL THEN
            RAISE EXCEPTION 'Queued job % has no dispatch entry',target
                USING ERRCODE='23514',CONSTRAINT='mobile_dev_job_dispatch';
        END IF;
    END IF;
    IF row.state IN ('assigned','running','cancelling','interrupted') AND
       (row.worker IS NULL OR row.worker IS DISTINCT FROM row.assigned_worker
        OR row.lease IS NULL OR row.lease='' OR row.deadline IS NULL) THEN
        RAISE EXCEPTION 'Active job % has incomplete or conflicting ownership',target
            USING ERRCODE='23514',CONSTRAINT='mobile_dev_job_ownership';
    END IF;
    IF row.state='assigned' AND (row.start_run IS NOT NULL OR row.start_epoch IS NOT NULL) THEN
        RAISE EXCEPTION 'Assigned job % already has an execution process',target USING ERRCODE='23514';
    END IF;
    IF row.state IN ('running','cancelling','interrupted') AND
       (row.start_run IS NULL OR row.start_epoch IS NULL) THEN
        RAISE EXCEPTION 'Started job % has no execution process',target USING ERRCODE='23514';
    END IF;
END;
$$;

CREATE FUNCTION wake_job_lease() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    PERFORM pg_notify('mobile_dev_outbox',current_schema());
    RETURN NEW;
END;
$$;

CREATE FUNCTION wake_outbox_publisher() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    PERFORM pg_notify('mobile_dev_outbox', current_schema());
    RETURN NEW;
END;
$$;

CREATE FUNCTION wake_provider_delivery() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    PERFORM pg_notify('mobile_dev_providers', current_schema());
    RETURN NEW;
END;
$$;

CREATE FUNCTION wake_scheduler() RETURNS void
    LANGUAGE plpgsql
    AS $$
BEGIN
    PERFORM pg_notify('mobile_dev_scheduler',current_schema());
END;
$$;

CREATE TABLE actions (
    id bigint NOT NULL,
    session text NOT NULL,
    payload text NOT NULL
);

CREATE SEQUENCE actions_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE actions_id_seq OWNED BY actions.id;

CREATE TABLE browser_challenges (
    token_hash text NOT NULL,
    expires double precision NOT NULL
);

CREATE TABLE browser_sessions (
    token_hash text NOT NULL,
    subject text NOT NULL,
    email text NOT NULL,
    domain text NOT NULL,
    expires double precision NOT NULL
);

CREATE TABLE device_credentials (
    worker text NOT NULL,
    token_hash text NOT NULL,
    generation bigint NOT NULL,
    revoked integer DEFAULT 0 NOT NULL,
    created double precision NOT NULL,
    CONSTRAINT device_credentials_revoked_check CHECK ((revoked = ANY (ARRAY[0, 1])))
);

CREATE TABLE device_enrollments (
    worker text NOT NULL,
    ticket_hash text NOT NULL,
    expires double precision NOT NULL,
    consumed_hash text DEFAULT ''::text NOT NULL
);

CREATE TABLE dispatch_outbox (
    job text NOT NULL,
    published_at double precision DEFAULT 0 NOT NULL,
    lease text DEFAULT ''::text NOT NULL,
    deadline double precision DEFAULT 0 NOT NULL,
    retry_at double precision DEFAULT 0 NOT NULL
);

CREATE TABLE events (
    id bigint NOT NULL,
    session text NOT NULL,
    job text,
    at double precision NOT NULL,
    message text NOT NULL
);

CREATE SEQUENCE events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE events_id_seq OWNED BY events.id;

CREATE TABLE github_delivery_limits (
    installation text NOT NULL,
    next_at double precision NOT NULL,
    CONSTRAINT github_delivery_limits_next_at_check CHECK (((next_at >= (0)::double precision) AND (next_at < 'Infinity'::double precision)))
);

CREATE TABLE github_requests (
    job text NOT NULL,
    pr bigint NOT NULL,
    thread bigint DEFAULT 0 NOT NULL,
    comment bigint DEFAULT 0 NOT NULL,
    fingerprint text DEFAULT ''::text NOT NULL,
    state text DEFAULT 'ready'::text NOT NULL,
    lease text DEFAULT ''::text NOT NULL,
    deadline double precision DEFAULT 0 NOT NULL,
    retry_at double precision DEFAULT 0 NOT NULL,
    error text DEFAULT ''::text NOT NULL,
    compact_fingerprint text DEFAULT ''::text NOT NULL,
    CONSTRAINT github_delivery_state CHECK ((state = ANY (ARRAY['ready'::text, 'sending'::text, 'delivered'::text]))),
    CONSTRAINT github_requests_comment_check CHECK ((comment >= 0)),
    CONSTRAINT github_requests_pr_check CHECK ((pr > 0)),
    CONSTRAINT github_requests_thread_check CHECK ((thread >= 0))
);

CREATE TABLE github_sessions (
    session text NOT NULL,
    repository text NOT NULL,
    branch text NOT NULL,
    pr bigint,
    CONSTRAINT github_sessions_pr_check CHECK ((pr > 0))
);

CREATE TABLE identity_bindings (
    alias text NOT NULL,
    email text NOT NULL
);

CREATE TABLE job_requirements (
    job text NOT NULL,
    capability text NOT NULL
);

CREATE TABLE jobs (
    rowid bigint NOT NULL,
    id text NOT NULL,
    session text NOT NULL,
    prompt text NOT NULL,
    kind text NOT NULL,
    state text DEFAULT 'queued'::text NOT NULL,
    request_key text NOT NULL,
    requester text,
    created double precision NOT NULL,
    worker text,
    lease text,
    deadline double precision,
    result text DEFAULT ''::text NOT NULL,
    summary text DEFAULT ''::text NOT NULL,
    summary_outcome text DEFAULT ''::text NOT NULL,
    enrichment_pending boolean DEFAULT false NOT NULL,
    result_revision bigint DEFAULT 0 NOT NULL,
    start_run text,
    start_epoch bigint,
    cancel_requested boolean DEFAULT false NOT NULL,
    CONSTRAINT execution_start_identity CHECK ((((start_run IS NULL) AND (start_epoch IS NULL)) OR ((start_run IS NOT NULL) AND (start_epoch IS NOT NULL) AND (start_run ~ '^[a-f0-9]{32}$'::text) AND (start_epoch > 0)))),
    CONSTRAINT jobs_summary_outcome_check CHECK ((summary_outcome = ANY (ARRAY[''::text, 'completed'::text, 'needs_input'::text, 'incomplete'::text]))),
    CONSTRAINT mobile_dev_job_state CHECK ((state = ANY (ARRAY['queued'::text, 'assigned'::text, 'running'::text, 'cancelling'::text, 'interrupted'::text, 'succeeded'::text, 'failed'::text, 'cancelled'::text])))
);

CREATE SEQUENCE jobs_rowid_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE jobs_rowid_seq OWNED BY jobs.rowid;

CREATE TABLE linear_delivery_limits (
    scope text NOT NULL,
    next_at double precision NOT NULL
);

CREATE TABLE linear_events (
    organization text NOT NULL,
    app text NOT NULL,
    event_key text NOT NULL,
    native_session text NOT NULL,
    input_hash text NOT NULL,
    action text NOT NULL,
    event_at double precision NOT NULL,
    job text
);

CREATE TABLE linear_job_deliveries (
    organization text NOT NULL,
    app text NOT NULL,
    native_session text NOT NULL,
    job text NOT NULL,
    revision bigint NOT NULL
);

CREATE TABLE linear_replies (
    organization text NOT NULL,
    app text NOT NULL,
    native_session text NOT NULL,
    fingerprint text DEFAULT ''::text NOT NULL,
    activity text DEFAULT ''::text NOT NULL,
    state text DEFAULT 'ready'::text NOT NULL,
    lease text DEFAULT ''::text NOT NULL,
    deadline double precision DEFAULT 0 NOT NULL,
    retry_at double precision DEFAULT 0 NOT NULL,
    error text DEFAULT ''::text NOT NULL,
    response_rowid bigint DEFAULT 0 NOT NULL,
    compact_fingerprint text DEFAULT ''::text NOT NULL,
    CONSTRAINT linear_delivery_state CHECK ((state = ANY (ARRAY['ready'::text, 'sending'::text, 'delivered'::text])))
);

CREATE TABLE linear_sessions (
    organization text NOT NULL,
    app text NOT NULL,
    native_session text NOT NULL,
    issue text NOT NULL,
    session text NOT NULL,
    stop_at double precision DEFAULT 0 NOT NULL
);

CREATE TABLE preview_requests (
    session text NOT NULL,
    requested double precision NOT NULL,
    state text NOT NULL,
    keep_until double precision NOT NULL,
    error text DEFAULT ''::text NOT NULL
);

CREATE TABLE preview_viewers (
    id text NOT NULL,
    session text NOT NULL,
    deadline double precision NOT NULL
);

CREATE TABLE proofs (
    id text NOT NULL,
    session text NOT NULL,
    job text NOT NULL,
    name text NOT NULL,
    sha256 text NOT NULL,
    size bigint NOT NULL,
    created double precision NOT NULL,
    url text DEFAULT ''::text NOT NULL,
    state text DEFAULT 'pending'::text NOT NULL,
    pr_number integer,
    comment_url text DEFAULT ''::text NOT NULL
);

CREATE SEQUENCE provider_work_version
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

CREATE TABLE provider_work (
    surface text NOT NULL,
    session text NOT NULL,
    version bigint DEFAULT nextval('provider_work_version'::regclass) NOT NULL,
    available_at double precision DEFAULT 0 NOT NULL,
    CONSTRAINT provider_work_available_at_check CHECK (((available_at >= (0)::double precision) AND (available_at < 'Infinity'::double precision))),
    CONSTRAINT provider_work_surface_check CHECK ((surface = ANY (ARRAY['slack'::text, 'linear'::text, 'github'::text]))),
    CONSTRAINT provider_work_version_check CHECK ((version > 0))
);

CREATE TABLE scheduling_owners (
    owner text NOT NULL,
    turn bigint NOT NULL
);

CREATE TABLE session_context (
    session text NOT NULL,
    instructions text NOT NULL
);

CREATE TABLE session_grants (
    session text NOT NULL,
    email text NOT NULL,
    access text NOT NULL,
    CONSTRAINT session_grants_access_check CHECK ((access = ANY (ARRAY['read'::text, 'write'::text, 'deny'::text])))
);

CREATE TABLE session_lifecycle (
    session text NOT NULL,
    touched double precision NOT NULL,
    expired double precision,
    cleaned integer DEFAULT 0 NOT NULL,
    pr_url text DEFAULT ''::text NOT NULL,
    build text DEFAULT ''::text NOT NULL
);

CREATE TABLE sessions (
    id text NOT NULL,
    title text NOT NULL,
    owner text NOT NULL,
    source text NOT NULL,
    state text DEFAULT 'open'::text NOT NULL,
    worker text,
    created double precision NOT NULL,
    CONSTRAINT mobile_dev_session_state CHECK ((state = ANY (ARRAY['open'::text, 'closed'::text, 'expired'::text])))
);

CREATE VIEW session_owners AS
 SELECT s.id,
    s.title,
    COALESCE(('user:'::text || b.email), s.owner) AS owner,
    s.source,
    s.state,
    s.worker,
    s.created
   FROM (sessions s
     LEFT JOIN identity_bindings b ON ((b.alias = s.owner)));

CREATE TABLE session_participants (
    session text NOT NULL,
    alias text NOT NULL
);

CREATE TABLE slack_agent_sessions (
    session text NOT NULL,
    status text DEFAULT ''::text NOT NULL,
    refreshed double precision DEFAULT 0 NOT NULL,
    lease text DEFAULT ''::text NOT NULL,
    deadline double precision DEFAULT 0 NOT NULL,
    retry_at double precision DEFAULT 0 NOT NULL,
    error text DEFAULT ''::text NOT NULL,
    last_stop_ts numeric DEFAULT 0 NOT NULL
);

CREATE TABLE slack_completions (
    job text NOT NULL,
    channel text NOT NULL,
    message_ts text DEFAULT ''::text NOT NULL,
    fingerprint text DEFAULT ''::text NOT NULL,
    state text DEFAULT 'ready'::text NOT NULL,
    lease text DEFAULT ''::text NOT NULL,
    deadline double precision DEFAULT 0 NOT NULL,
    retry_at double precision DEFAULT 0 NOT NULL,
    error text DEFAULT ''::text NOT NULL,
    compact_fingerprint text DEFAULT ''::text NOT NULL,
    CONSTRAINT slack_completion_delivery_state CHECK ((state = ANY (ARRAY['ready'::text, 'sending'::text, 'delivered'::text])))
);

CREATE TABLE slack_delivery_limits (
    scope text NOT NULL,
    next_at double precision NOT NULL
);

CREATE TABLE slack_inputs (
    job text NOT NULL,
    message_ts text NOT NULL,
    error text DEFAULT ''::text NOT NULL
);

CREATE TABLE slack_replies (
    job text NOT NULL,
    channel text NOT NULL,
    message_ts text DEFAULT ''::text NOT NULL,
    fingerprint text DEFAULT ''::text NOT NULL,
    state text DEFAULT 'ready'::text NOT NULL,
    lease text DEFAULT ''::text NOT NULL,
    deadline double precision DEFAULT 0 NOT NULL,
    retry_at double precision DEFAULT 0 NOT NULL,
    error text DEFAULT ''::text NOT NULL,
    CONSTRAINT slack_delivery_state CHECK ((state = ANY (ARRAY['ready'::text, 'sending'::text, 'delivered'::text])))
);

CREATE TABLE worker_capabilities (
    worker text NOT NULL,
    capability text NOT NULL
);

CREATE TABLE worker_capacity (
    worker text NOT NULL,
    sessions integer NOT NULL,
    CONSTRAINT worker_capacity_sessions_check CHECK (((sessions >= 1) AND (sessions <= 8)))
);

CREATE TABLE worker_controls (
    worker text NOT NULL,
    draining integer DEFAULT 0 NOT NULL,
    CONSTRAINT worker_controls_draining_check CHECK ((draining = ANY (ARRAY[0, 1])))
);

CREATE TABLE worker_instances (
    worker text NOT NULL,
    installation text NOT NULL,
    run text NOT NULL,
    epoch bigint NOT NULL,
    deadline double precision NOT NULL
);

CREATE TABLE worker_kinds (
    worker text NOT NULL,
    kind text NOT NULL,
    CONSTRAINT worker_kinds_kind_check CHECK ((kind = ANY (ARRAY['diagnostic'::text, 'agent'::text, 'publish'::text])))
);

CREATE TABLE worker_names (
    worker text NOT NULL,
    enabled integer DEFAULT 1 NOT NULL,
    CONSTRAINT worker_names_enabled_check CHECK ((enabled = ANY (ARRAY[0, 1])))
);

CREATE TABLE worker_pairings (
    token_hash text NOT NULL,
    code text NOT NULL,
    hostname text NOT NULL,
    platform text DEFAULT ''::text NOT NULL,
    created double precision NOT NULL,
    expires double precision NOT NULL,
    worker text,
    client_hash text DEFAULT ''::text NOT NULL
);

CREATE TABLE worker_setup (
    worker text NOT NULL,
    stage text NOT NULL,
    status text NOT NULL,
    detail text DEFAULT ''::text NOT NULL,
    updated double precision NOT NULL,
    CONSTRAINT worker_setup_status_check CHECK ((status = ANY (ARRAY['running'::text, 'failed'::text, 'ready'::text])))
);

CREATE TABLE workers (
    id text NOT NULL,
    seen double precision NOT NULL,
    detail text NOT NULL,
    admitted boolean DEFAULT false NOT NULL
);

ALTER TABLE ONLY actions ALTER COLUMN id SET DEFAULT nextval('actions_id_seq'::regclass);

ALTER TABLE ONLY events ALTER COLUMN id SET DEFAULT nextval('events_id_seq'::regclass);

ALTER TABLE ONLY jobs ALTER COLUMN rowid SET DEFAULT nextval('jobs_rowid_seq'::regclass);

ALTER TABLE ONLY actions
    ADD CONSTRAINT actions_pkey PRIMARY KEY (id);

ALTER TABLE ONLY browser_challenges
    ADD CONSTRAINT browser_challenges_pkey PRIMARY KEY (token_hash);

ALTER TABLE ONLY browser_sessions
    ADD CONSTRAINT browser_sessions_pkey PRIMARY KEY (token_hash);

ALTER TABLE ONLY device_credentials
    ADD CONSTRAINT device_credentials_pkey PRIMARY KEY (worker);

ALTER TABLE ONLY device_credentials
    ADD CONSTRAINT device_credentials_token_hash_key UNIQUE (token_hash);

ALTER TABLE ONLY device_enrollments
    ADD CONSTRAINT device_enrollments_pkey PRIMARY KEY (worker);

ALTER TABLE ONLY device_enrollments
    ADD CONSTRAINT device_enrollments_ticket_hash_key UNIQUE (ticket_hash);

ALTER TABLE ONLY dispatch_outbox
    ADD CONSTRAINT dispatch_outbox_pkey PRIMARY KEY (job);

ALTER TABLE ONLY events
    ADD CONSTRAINT events_pkey PRIMARY KEY (id);

ALTER TABLE ONLY github_delivery_limits
    ADD CONSTRAINT github_delivery_limits_pkey PRIMARY KEY (installation);

ALTER TABLE ONLY github_requests
    ADD CONSTRAINT github_requests_pkey PRIMARY KEY (job);

ALTER TABLE ONLY github_sessions
    ADD CONSTRAINT github_sessions_pkey PRIMARY KEY (session);

ALTER TABLE ONLY github_sessions
    ADD CONSTRAINT github_sessions_repository_branch_key UNIQUE (repository, branch);

ALTER TABLE ONLY github_sessions
    ADD CONSTRAINT github_sessions_repository_pr_key UNIQUE (repository, pr);

ALTER TABLE ONLY identity_bindings
    ADD CONSTRAINT identity_bindings_pkey PRIMARY KEY (alias);

ALTER TABLE ONLY job_requirements
    ADD CONSTRAINT job_requirements_pkey PRIMARY KEY (job, capability);

ALTER TABLE ONLY jobs
    ADD CONSTRAINT jobs_pkey PRIMARY KEY (id);

ALTER TABLE ONLY jobs
    ADD CONSTRAINT jobs_request_key_key UNIQUE (request_key);

ALTER TABLE ONLY jobs
    ADD CONSTRAINT jobs_rowid_key UNIQUE (rowid);

ALTER TABLE ONLY linear_delivery_limits
    ADD CONSTRAINT linear_delivery_limits_pkey PRIMARY KEY (scope);

ALTER TABLE ONLY linear_events
    ADD CONSTRAINT linear_events_pkey PRIMARY KEY (organization, app, event_key);

ALTER TABLE ONLY linear_job_deliveries
    ADD CONSTRAINT linear_job_deliveries_pkey PRIMARY KEY (organization, app, native_session, job);

ALTER TABLE ONLY linear_replies
    ADD CONSTRAINT linear_replies_pkey PRIMARY KEY (organization, app, native_session);

ALTER TABLE ONLY linear_sessions
    ADD CONSTRAINT linear_sessions_pkey PRIMARY KEY (organization, app, native_session);

ALTER TABLE ONLY preview_requests
    ADD CONSTRAINT preview_requests_pkey PRIMARY KEY (session);

ALTER TABLE ONLY preview_viewers
    ADD CONSTRAINT preview_viewers_pkey PRIMARY KEY (id);

ALTER TABLE ONLY proofs
    ADD CONSTRAINT proofs_pkey PRIMARY KEY (id);

ALTER TABLE ONLY provider_work
    ADD CONSTRAINT provider_work_pkey PRIMARY KEY (surface, session);

ALTER TABLE ONLY scheduling_owners
    ADD CONSTRAINT scheduling_owners_pkey PRIMARY KEY (owner);

ALTER TABLE ONLY session_context
    ADD CONSTRAINT session_context_pkey PRIMARY KEY (session);

ALTER TABLE ONLY session_grants
    ADD CONSTRAINT session_grants_pkey PRIMARY KEY (session, email);

ALTER TABLE ONLY session_lifecycle
    ADD CONSTRAINT session_lifecycle_pkey PRIMARY KEY (session);

ALTER TABLE ONLY session_participants
    ADD CONSTRAINT session_participants_pkey PRIMARY KEY (session, alias);

ALTER TABLE ONLY sessions
    ADD CONSTRAINT sessions_pkey PRIMARY KEY (id);

ALTER TABLE ONLY sessions
    ADD CONSTRAINT sessions_source_key UNIQUE (source);

ALTER TABLE ONLY slack_agent_sessions
    ADD CONSTRAINT slack_agent_sessions_pkey PRIMARY KEY (session);

ALTER TABLE ONLY slack_completions
    ADD CONSTRAINT slack_completions_pkey PRIMARY KEY (job);

ALTER TABLE ONLY slack_delivery_limits
    ADD CONSTRAINT slack_delivery_limits_pkey PRIMARY KEY (scope);

ALTER TABLE ONLY slack_inputs
    ADD CONSTRAINT slack_inputs_pkey PRIMARY KEY (job);

ALTER TABLE ONLY slack_replies
    ADD CONSTRAINT slack_replies_pkey PRIMARY KEY (job);

ALTER TABLE ONLY worker_capabilities
    ADD CONSTRAINT worker_capabilities_pkey PRIMARY KEY (worker, capability);

ALTER TABLE ONLY worker_capacity
    ADD CONSTRAINT worker_capacity_pkey PRIMARY KEY (worker);

ALTER TABLE ONLY worker_controls
    ADD CONSTRAINT worker_controls_pkey PRIMARY KEY (worker);

ALTER TABLE ONLY worker_instances
    ADD CONSTRAINT worker_instances_pkey PRIMARY KEY (worker);

ALTER TABLE ONLY worker_kinds
    ADD CONSTRAINT worker_kinds_pkey PRIMARY KEY (worker, kind);

ALTER TABLE ONLY worker_names
    ADD CONSTRAINT worker_names_pkey PRIMARY KEY (worker);

ALTER TABLE ONLY worker_pairings
    ADD CONSTRAINT worker_pairings_code_key UNIQUE (code);

ALTER TABLE ONLY worker_pairings
    ADD CONSTRAINT worker_pairings_pkey PRIMARY KEY (token_hash);

ALTER TABLE ONLY worker_setup
    ADD CONSTRAINT worker_setup_pkey PRIMARY KEY (worker);

ALTER TABLE ONLY workers
    ADD CONSTRAINT workers_pkey PRIMARY KEY (id);

CREATE INDEX browser_sessions_subject ON browser_sessions USING btree (subject);

CREATE INDEX events_cancelled_job ON events USING btree (job) WHERE (message = 'Cancellation requested'::text);

CREATE INDEX events_session_order ON events USING btree (session, id DESC);

CREATE INDEX jobs_due_lease ON jobs USING btree (deadline, worker) WHERE (state = ANY (ARRAY['running'::text, 'cancelling'::text]));

CREATE INDEX jobs_pending_enrichment ON jobs USING btree (id) WHERE enrichment_pending;

CREATE INDEX jobs_session_order ON jobs USING btree (session, rowid DESC);

CREATE INDEX linear_event_jobs ON linear_events USING btree (organization, app, native_session, job);

CREATE UNIQUE INDEX mobile_dev_worker_active_job ON jobs USING btree (worker) WHERE (state = ANY (ARRAY['assigned'::text, 'running'::text, 'cancelling'::text, 'interrupted'::text]));

CREATE INDEX proofs_job_created ON proofs USING btree (job, created DESC, id DESC);

CREATE INDEX proofs_session_created ON proofs USING btree (session, created DESC, id DESC) WHERE (url <> ''::text);

CREATE INDEX provider_work_due ON provider_work USING btree (surface, available_at, version);

CREATE INDEX queue_order ON jobs USING btree (state, created);

CREATE INDEX sessions_created_order ON sessions USING btree (created DESC, id DESC);

CREATE INDEX worker_pairings_created ON worker_pairings USING btree (created);

CREATE TRIGGER artifact_notification AFTER INSERT OR UPDATE OF url, state ON proofs FOR EACH ROW EXECUTE FUNCTION notify_session_change();

CREATE CONSTRAINT TRIGGER dispatch_capacity_change AFTER INSERT OR UPDATE ON worker_capacity DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION dispatch_availability_change();

CREATE CONSTRAINT TRIGGER dispatch_instance_recovered AFTER UPDATE OF deadline ON worker_instances DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (((old.deadline <= (EXTRACT(epoch FROM clock_timestamp()))::double precision) AND (new.deadline > (EXTRACT(epoch FROM clock_timestamp()))::double precision))) EXECUTE FUNCTION dispatch_availability_change();

CREATE CONSTRAINT TRIGGER dispatch_job_transition AFTER UPDATE OF state ON jobs DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN ((old.state IS DISTINCT FROM new.state)) EXECUTE FUNCTION dispatch_availability_change();

CREATE TRIGGER dispatch_lease_schedule AFTER UPDATE OF state, deadline ON jobs FOR EACH ROW WHEN ((((old.state IS DISTINCT FROM new.state) AND ((old.state = ANY (ARRAY['running'::text, 'cancelling'::text])) OR (new.state = ANY (ARRAY['running'::text, 'cancelling'::text])))) OR ((new.state = ANY (ARRAY['running'::text, 'cancelling'::text])) AND (new.deadline < old.deadline)))) EXECUTE FUNCTION wake_job_lease();

CREATE CONSTRAINT TRIGGER dispatch_preview_transition AFTER UPDATE OF state ON preview_requests DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN ((old.state IS DISTINCT FROM new.state)) EXECUTE FUNCTION dispatch_availability_change();

CREATE TRIGGER dispatch_publisher_wakeup AFTER INSERT OR UPDATE OF published_at, retry_at ON dispatch_outbox FOR EACH ROW WHEN ((new.published_at = (0)::double precision)) EXECUTE FUNCTION wake_outbox_publisher();

CREATE CONSTRAINT TRIGGER dispatch_session_transition AFTER UPDATE OF state ON sessions DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN ((old.state IS DISTINCT FROM new.state)) EXECUTE FUNCTION dispatch_availability_change();

CREATE CONSTRAINT TRIGGER dispatch_worker_ready AFTER UPDATE OF admitted ON workers DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (((NOT old.admitted) AND new.admitted)) EXECUTE FUNCTION dispatch_availability_change();

CREATE CONSTRAINT TRIGGER dispatch_worker_resumed AFTER UPDATE OF draining ON worker_controls DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (((old.draining = 1) AND (new.draining = 0))) EXECUTE FUNCTION dispatch_availability_change();

CREATE TRIGGER dispatch_worker_returned AFTER UPDATE OF seen ON workers FOR EACH ROW WHEN ((new.admitted AND ((new.seen - old.seen) >= (15)::double precision))) EXECUTE FUNCTION dispatch_availability_change();

CREATE TRIGGER github_binding_notification AFTER INSERT ON github_requests FOR EACH ROW EXECUTE FUNCTION notify_provider_binding();

CREATE TRIGGER job_notification AFTER UPDATE OF state, result, summary, summary_outcome, worker, enrichment_pending ON jobs FOR EACH ROW EXECUTE FUNCTION notify_session_change();

CREATE TRIGGER job_result_revision BEFORE UPDATE OF state, result, summary, summary_outcome ON jobs FOR EACH ROW WHEN ((OLD.state,OLD.result,OLD.summary,OLD.summary_outcome) IS DISTINCT FROM (NEW.state,NEW.result,NEW.summary,NEW.summary_outcome)) EXECUTE FUNCTION bump_result_revision();

CREATE TRIGGER linear_binding_notification AFTER INSERT OR UPDATE OF stop_at ON linear_sessions FOR EACH ROW EXECUTE FUNCTION notify_session_change();

CREATE TRIGGER linear_event_notification AFTER INSERT ON linear_events FOR EACH ROW EXECUTE FUNCTION notify_provider_binding();

CREATE CONSTRAINT TRIGGER mobile_dev_dispatch_integrity AFTER INSERT OR DELETE OR UPDATE ON dispatch_outbox DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_changed_job();

CREATE CONSTRAINT TRIGGER mobile_dev_job_integrity AFTER INSERT OR UPDATE OF session, state, worker, lease, deadline, start_run, start_epoch ON jobs DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_changed_job();

CREATE CONSTRAINT TRIGGER mobile_dev_session_integrity AFTER UPDATE OF worker, state ON sessions DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (((old.worker IS DISTINCT FROM new.worker) OR (old.state IS DISTINCT FROM new.state))) EXECUTE FUNCTION check_changed_session();

CREATE TRIGGER preview_notification AFTER UPDATE OF pr_url, build ON session_lifecycle FOR EACH ROW WHEN (((old.pr_url IS DISTINCT FROM new.pr_url) OR (old.build IS DISTINCT FROM new.build))) EXECUTE FUNCTION notify_session_change();

CREATE TRIGGER provider_delivery_wakeup AFTER INSERT OR UPDATE OF version, available_at ON provider_work FOR EACH ROW EXECUTE FUNCTION wake_provider_delivery();

CREATE TRIGGER session_notification AFTER UPDATE OF state ON sessions FOR EACH ROW WHEN ((old.state IS DISTINCT FROM new.state)) EXECUTE FUNCTION notify_session_change();

CREATE TRIGGER slack_binding_notification AFTER INSERT ON slack_inputs FOR EACH ROW EXECUTE FUNCTION notify_provider_binding();

ALTER TABLE ONLY device_credentials
    ADD CONSTRAINT device_credentials_worker_fkey FOREIGN KEY (worker) REFERENCES workers(id);

ALTER TABLE ONLY device_enrollments
    ADD CONSTRAINT device_enrollments_worker_fkey FOREIGN KEY (worker) REFERENCES workers(id);

ALTER TABLE ONLY dispatch_outbox
    ADD CONSTRAINT dispatch_outbox_job_fkey FOREIGN KEY (job) REFERENCES jobs(id);

ALTER TABLE ONLY github_requests
    ADD CONSTRAINT github_requests_job_fkey FOREIGN KEY (job) REFERENCES jobs(id);

ALTER TABLE ONLY github_sessions
    ADD CONSTRAINT github_sessions_session_fkey FOREIGN KEY (session) REFERENCES sessions(id);

ALTER TABLE ONLY job_requirements
    ADD CONSTRAINT job_requirements_job_fkey FOREIGN KEY (job) REFERENCES jobs(id);

ALTER TABLE ONLY jobs
    ADD CONSTRAINT jobs_session_fkey FOREIGN KEY (session) REFERENCES sessions(id);

ALTER TABLE ONLY linear_events
    ADD CONSTRAINT linear_events_job_fkey FOREIGN KEY (job) REFERENCES jobs(id);

ALTER TABLE ONLY linear_events
    ADD CONSTRAINT linear_events_organization_app_native_session_fkey FOREIGN KEY (organization, app, native_session) REFERENCES linear_sessions(organization, app, native_session);

ALTER TABLE ONLY linear_job_deliveries
    ADD CONSTRAINT linear_job_deliveries_job_fkey FOREIGN KEY (job) REFERENCES jobs(id);

ALTER TABLE ONLY linear_replies
    ADD CONSTRAINT linear_replies_organization_app_native_session_fkey FOREIGN KEY (organization, app, native_session) REFERENCES linear_sessions(organization, app, native_session);

ALTER TABLE ONLY linear_sessions
    ADD CONSTRAINT linear_sessions_session_fkey FOREIGN KEY (session) REFERENCES sessions(id);

ALTER TABLE ONLY preview_requests
    ADD CONSTRAINT preview_requests_session_fkey FOREIGN KEY (session) REFERENCES sessions(id);

ALTER TABLE ONLY preview_viewers
    ADD CONSTRAINT preview_viewers_session_fkey FOREIGN KEY (session) REFERENCES sessions(id);

ALTER TABLE ONLY proofs
    ADD CONSTRAINT proofs_job_fkey FOREIGN KEY (job) REFERENCES jobs(id);

ALTER TABLE ONLY proofs
    ADD CONSTRAINT proofs_session_fkey FOREIGN KEY (session) REFERENCES sessions(id);

ALTER TABLE ONLY provider_work
    ADD CONSTRAINT provider_work_session_fkey FOREIGN KEY (session) REFERENCES sessions(id);

ALTER TABLE ONLY session_context
    ADD CONSTRAINT session_context_session_fkey FOREIGN KEY (session) REFERENCES sessions(id);

ALTER TABLE ONLY session_grants
    ADD CONSTRAINT session_grants_session_fkey FOREIGN KEY (session) REFERENCES sessions(id);

ALTER TABLE ONLY session_lifecycle
    ADD CONSTRAINT session_lifecycle_session_fkey FOREIGN KEY (session) REFERENCES sessions(id);

ALTER TABLE ONLY session_participants
    ADD CONSTRAINT session_participants_session_fkey FOREIGN KEY (session) REFERENCES sessions(id);

ALTER TABLE ONLY slack_agent_sessions
    ADD CONSTRAINT slack_agent_sessions_session_fkey FOREIGN KEY (session) REFERENCES sessions(id);

ALTER TABLE ONLY slack_completions
    ADD CONSTRAINT slack_completions_job_fkey FOREIGN KEY (job) REFERENCES jobs(id);

ALTER TABLE ONLY slack_inputs
    ADD CONSTRAINT slack_inputs_job_fkey FOREIGN KEY (job) REFERENCES jobs(id) ON DELETE CASCADE;

ALTER TABLE ONLY slack_replies
    ADD CONSTRAINT slack_replies_job_fkey FOREIGN KEY (job) REFERENCES jobs(id);

ALTER TABLE ONLY worker_capabilities
    ADD CONSTRAINT worker_capabilities_worker_fkey FOREIGN KEY (worker) REFERENCES workers(id);

ALTER TABLE ONLY worker_capacity
    ADD CONSTRAINT worker_capacity_worker_fkey FOREIGN KEY (worker) REFERENCES workers(id);

ALTER TABLE ONLY worker_controls
    ADD CONSTRAINT worker_controls_worker_fkey FOREIGN KEY (worker) REFERENCES workers(id);

ALTER TABLE ONLY worker_instances
    ADD CONSTRAINT worker_instances_worker_fkey FOREIGN KEY (worker) REFERENCES workers(id);

ALTER TABLE ONLY worker_kinds
    ADD CONSTRAINT worker_kinds_worker_fkey FOREIGN KEY (worker) REFERENCES workers(id);

ALTER TABLE ONLY worker_names
    ADD CONSTRAINT worker_names_worker_fkey FOREIGN KEY (worker) REFERENCES workers(id);

ALTER TABLE ONLY worker_pairings
    ADD CONSTRAINT worker_pairings_worker_fkey FOREIGN KEY (worker) REFERENCES worker_names(worker);

ALTER TABLE ONLY worker_setup
    ADD CONSTRAINT worker_setup_worker_fkey FOREIGN KEY (worker) REFERENCES worker_names(worker);
