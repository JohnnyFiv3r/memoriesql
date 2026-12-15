-- Broker-only input to the canonical investigation query. An opened Rust
-- citation supplies a complete ordered event witness. The immutable M0061
-- binding supplies the canonical unit; the two content digests can differ.
CREATE FUNCTION memoriesql.resolve_enrolled_engine_claim_source_v1(request jsonb, delivered jsonb DEFAULT NULL)
RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path=pg_catalog,memoriesql SET row_security=off SET lock_timeout='500ms' AS $$
DECLARE
    c memoriesql.authorization_contexts%ROWTYPE;
    src memoriesql.source_objects%ROWTYPE;
    run memoriesql.query_runs%ROWTYPE;
    run_id uuid := memoriesql.engine_json_uuid(request->'run_ref');
    source_id uuid := memoriesql.engine_json_uuid(request->'source_object_id');
    native_event uuid := memoriesql.engine_json_uuid(request->'engine_event_id');
    native_workspace text := memoriesql.engine_json_text(request->'engine_workspace',128);
    native_scope text := memoriesql.engine_json_text(request->'engine_scope',4096);
    native_hash text := memoriesql.engine_json_hex64(request->'event_sha256');
    access_key bigint;
    opted_in boolean;
    pin jsonb;
    result_id_value uuid := memoriesql.engine_json_uuid(delivered->'result_id');
    step_id uuid := memoriesql.engine_json_uuid(delivered->'step_key');
    result_hash text := memoriesql.engine_json_hex64(delivered->'content_digest');
    result_ends timestamptz;
    manifest jsonb;
    scopes uuid[];
    checked_at timestamptz;
BEGIN
    IF jsonb_typeof(request) IS DISTINCT FROM 'object' OR octet_length(request::text)>65536
       OR request->'contract_version' IS DISTINCT FROM '1'::jsonb
       OR request-ARRAY['contract_version','run_ref','source_object_id','engine_workspace','engine_scope',
                         'engine_event_id','event_sha256','chunks'] <> '{}'::jsonb
       OR run_id IS NULL OR source_id IS NULL OR native_event IS NULL
       OR native_workspace IS NULL OR native_scope IS NULL OR native_hash IS NULL
       OR jsonb_typeof(request->'chunks') IS DISTINCT FROM 'array'
    THEN RETURN NULL; END IF;
    IF jsonb_array_length(request->'chunks') NOT BETWEEN 1 AND 256 THEN RETURN NULL; END IF;

    -- The host holds both session locks before the RR snapshot. M0031
    -- checks the tenant authority fence; the workspace lock orders run close.
    c := memoriesql.result_preparation_authority_v1();
    IF c.principal_kind IS DISTINCT FROM 'agent' OR c.pairing_grant_id IS NULL OR c.on_behalf_of_user_id IS NULL
    THEN RETURN NULL; END IF;
    access_key := hashtextextended(c.tenant_id::text||':query-access:'||c.workspace_id::text,0);
    IF NOT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory' AND pid=pg_backend_pid()
        AND granted AND mode='ExclusiveLock' AND objsubid=1
        AND classid=((access_key >> 32) & 4294967295)::oid AND objid=(access_key & 4294967295)::oid)
    THEN RETURN NULL; END IF;
    SELECT r.* INTO run FROM memoriesql.query_runs r
        WHERE r.tenant_id=c.tenant_id AND r.run_ref=run_id;
    IF memoriesql.query_run_owner_v1(run,c) IS NOT TRUE OR run.expires_at<=clock_timestamp()
       OR EXISTS (SELECT 1 FROM memoriesql.query_run_closures k WHERE k.tenant_id=c.tenant_id AND k.run_ref=run_id)
    THEN RETURN NULL; END IF;

    src := memoriesql.engine_evidence_source_v1(c,source_id,false);
    IF src.owner_user_id IS DISTINCT FROM c.on_behalf_of_user_id OR src.external_object_id IS DISTINCT FROM native_scope
    THEN RETURN NULL; END IF;
    SELECT revision.enabled INTO opted_in FROM memoriesql.enrollment_claim_read_revisions revision
        WHERE revision.tenant_id=src.tenant_id AND revision.workspace_id=src.workspace_id
          AND revision.access_scope_id=src.access_scope_id AND revision.source_object_id=src.source_object_id
          AND revision.pairing_grant_id=c.pairing_grant_id ORDER BY revision.revision DESC LIMIT 1;
    IF opted_in IS NOT TRUE THEN RETURN NULL; END IF;

    -- Binding already checked normalized UTF-8 byte/character boundaries,
    -- ordinal continuity and each part hash in one transaction. Compare the
    -- entire immutable group, preserving order including repeated contents.
    SELECT jsonb_build_object('source_unit_id',unit.source_unit_id,'content_sha256',unit.content_hash,
        'default_known_at',memoriesql.relation_packet_time(run.default_known_at))
    INTO pin
    FROM memoriesql.engine_event_evidence e
    JOIN memoriesql.source_units unit USING(tenant_id,workspace_id,access_scope_id,event_id,source_unit_id)
    JOIN memoriesql.source_events ev USING(tenant_id,workspace_id,access_scope_id,event_id,source_object_id)
    WHERE e.tenant_id=c.tenant_id AND e.workspace_id=c.workspace_id AND e.access_scope_id=src.access_scope_id
      AND e.source_object_id=source_id AND e.engine_workspace=native_workspace AND e.engine_event_id=native_event
      AND e.event_sha256=native_hash
      AND ev.external_event_id='core-memory.v2:'||native_workspace||':'||native_event::text
      AND memoriesql.current_context_event_authorized(e.access_scope_id,e.event_id,'source.read','read')
      AND memoriesql.current_context_event_authorized(e.access_scope_id,e.event_id,'memory.query','read')
      AND request->'chunks'=(
          SELECT jsonb_agg(jsonb_build_object('chunk_id',ch.chunk_id,'content_sha256',ch.span->>'chunk_sha256') ORDER BY ch.ordinal)
          FROM memoriesql.engine_chunk_evidence ch
          WHERE ch.tenant_id=e.tenant_id AND ch.source_object_id=e.source_object_id
            AND ch.engine_workspace=e.engine_workspace AND ch.engine_event_id=e.engine_event_id
      );
    IF pin IS NULL THEN RETURN NULL; END IF;
    IF delivered IS NOT NULL THEN
        IF result_id_value IS NULL OR step_id IS NULL OR result_hash IS NULL OR delivered IS DISTINCT FROM
            jsonb_build_object('result_id',result_id_value,'content_digest',result_hash,'step_key',step_id)
        THEN RETURN NULL; END IF;
        -- Reauthorize the sealed result's bytes, owner and complete original
        -- population before using any private manifest. Discovery always
        -- delivers a standalone result, including for an empty page.
        PERFORM memoriesql.query_result_access_v1(result_id_value,result_hash,'{"kind":"standalone"}'::jsonb);
        SELECT q.expires_at,
            convert_from(decode(convert_from(a.dependency_bytes,'UTF8')::jsonb->>'manifest_base64','base64'),'UTF8')::jsonb
            INTO result_ends,manifest
        FROM memoriesql.query_result_creations q
        JOIN memoriesql.result_preparation_artifacts a ON a.tenant_id=q.tenant_id AND a.artifact_ref=q.result_id
        JOIN memoriesql.result_preparation_operations o ON o.tenant_id=q.tenant_id AND o.operation_ref=q.operation_ref
        WHERE q.tenant_id=c.tenant_id AND q.result_id=result_id_value AND q.content_digest=result_hash
          AND o.run_ref=run_id AND o.step_key=step_id AND EXISTS (
            SELECT 1 FROM memoriesql.query_disclosures x
            JOIN memoriesql.query_deliveries d USING(tenant_id,delivery_ref)
            JOIN memoriesql.query_steps s USING(tenant_id,run_ref,step_key)
            WHERE x.tenant_id=c.tenant_id AND d.run_ref=run_id AND d.step_key=step_id
              AND d.state='settled' AND d.outcome='available' AND d.response_sha256=x.response_sha256
              AND s.state='complete' AND s.purged_at IS NULL AND x.result_id=result_id_value
              AND x.content_digest=result_hash AND x.access_context='{"kind":"standalone"}'::jsonb);
        IF NOT FOUND OR jsonb_typeof(manifest) IS DISTINCT FROM 'array' THEN RETURN NULL; END IF;
        -- The retained population may depend on scopes beyond this event.
        -- LEFT JOIN keeps a missing event as a denied NULL scope. Scope
        -- membership comes from the manifest even when zero rows were returned.
        SELECT array_agg(DISTINCT ev.access_scope_id) INTO scopes
        FROM jsonb_array_elements(manifest) m(item)
        LEFT JOIN memoriesql.source_events ev ON ev.tenant_id=c.tenant_id AND ev.workspace_id=c.workspace_id
            AND ev.event_id=CASE WHEN item->>'kind'='source_event' THEN (item->>'id')::uuid END
        WHERE item->>'kind'='source_event';
    END IF;
    checked_at := clock_timestamp();
    IF run.expires_at<=checked_at OR (delivered IS NOT NULL AND result_ends<=checked_at)
       OR NOT memoriesql.relation_current_authority_v1(c.tenant_id)
       OR EXISTS (SELECT 1 FROM unnest(scopes) s(scope_id)
            WHERE memoriesql.current_context_scope_time_authorized(s.scope_id,'read',checked_at) IS NOT TRUE)
       OR NOT memoriesql.current_context_scope_time_authorized(src.access_scope_id,'read',checked_at)
       OR NOT EXISTS (SELECT 1 FROM memoriesql.pairing_grant_revisions pr WHERE pr.tenant_id=c.tenant_id
           AND pr.pairing_grant_id=c.pairing_grant_id AND pr.revision=c.pairing_grant_revision AND pr.expires_at>checked_at)
    THEN RETURN NULL; END IF;
    RETURN pin;
EXCEPTION WHEN insufficient_privilege OR data_exception THEN RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION memoriesql.resolve_enrolled_engine_claim_source_v1(jsonb,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION memoriesql.resolve_enrolled_engine_claim_source_v1(jsonb,jsonb) TO memoriesql_application;
