-- Private authorization only. The protected read and transactional owner
-- edit below use the same claim-family, evidence and derivation checks.
-- Neither the scope list nor provenance details are a caller-facing result.
CREATE FUNCTION memoriesql.owner_claim_root_scopes_v1(
    t uuid, w uuid, bead uuid, known timestamptz, cutoff timestamptz
) RETURNS uuid[]
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, memoriesql SET row_security = off AS $$
DECLARE
    records jsonb;
    scopes uuid[];
BEGIN
    records := memoriesql.qualified_bead_roots_v1(t,bead,known)->'dependencies';
    -- A past cutoff must never bypass a subsequently established source
    -- dependency. Only the authorization check looks ahead, not claim state.
    IF known<cutoff THEN
        records := records || (memoriesql.qualified_bead_roots_v1(t,bead,cutoff)->'dependencies');
    END IF;
    -- M0039 emits a source_event for every visited bead and evidence unit,
    -- even across a derivation gap where no root IDs can be disclosed.
    -- Scope is part of the unit/event/source foreign keys. Resolve each
    -- event from the protected ledger and refuse any missing dependency.
    SELECT array_agg(DISTINCT e.access_scope_id) INTO scopes
    FROM (
        SELECT DISTINCT (d->>'id')::uuid AS event_id
        FROM jsonb_array_elements(records) d WHERE d->>'kind'='source_event'
    ) pins
    LEFT JOIN memoriesql.source_events e ON e.tenant_id=t AND e.workspace_id=w
      AND e.event_id=pins.event_id;
    IF scopes IS NULL OR array_position(scopes,NULL) IS NOT NULL THEN
        RAISE EXCEPTION 'claim_history_unavailable' USING ERRCODE='42501';
    END IF;
    RETURN scopes;
END $$;
REVOKE ALL ON FUNCTION memoriesql.owner_claim_root_scopes_v1(uuid,uuid,uuid,timestamptz,timestamptz)
    FROM PUBLIC;

CREATE FUNCTION memoriesql.owner_claim_family_scopes_v1(
    bead uuid, known timestamptz, cutoff timestamptz
) RETURNS uuid[]
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, memoriesql SET row_security = off AS $$
DECLARE
    c memoriesql.authorization_contexts%ROWTYPE;
    dep record;
    scope_ids uuid[];
BEGIN
    SELECT * INTO STRICT c FROM memoriesql.current_authorization_context();
    -- Follow derivation in the direction of support only. A disputed or
    -- withdrawn link is a gap, never proof of independence. Its protected
    -- dependencies are still required. An unrelated assessment candidate or
    -- an incoming copy cannot block the original's own claim history.
    SELECT ARRAY[b.access_scope_id] INTO STRICT scope_ids FROM memoriesql.beads b
      WHERE b.tenant_id=c.tenant_id AND b.workspace_id=c.workspace_id AND b.bead_id=bead;
    scope_ids := scope_ids || memoriesql.owner_claim_root_scopes_v1(
        c.tenant_id,c.workspace_id,bead,known,cutoff);
    -- Authorize related statements and their evidence, correction versions,
    -- and authors of disclosed changes. Do not just check the target claim.
    FOR dep IN
        WITH own AS (
            SELECT clm.claim_id FROM memoriesql.bead_claims clm
            WHERE clm.tenant_id=c.tenant_id AND clm.workspace_id=c.workspace_id
              AND clm.bead_id=bead AND clm.recorded_at<=known
        ), related_events AS (
            SELECT e.* FROM memoriesql.bead_claim_events e
            WHERE e.tenant_id=c.tenant_id AND e.workspace_id=c.workspace_id AND e.recorded_at<=known
              AND (e.claim_id IN (SELECT claim_id FROM own)
                   OR (e.related_claim_id IN (SELECT claim_id FROM own)
                       AND e.action IN ('dispute','resolve_dispute'))
                   OR e.authoring_bead_id=bead)
        )
        SELECT k.bead_id,k.bead_version_id,k.access_scope_id FROM memoriesql.bead_claims k
        WHERE k.tenant_id=c.tenant_id AND k.workspace_id=c.workspace_id AND k.recorded_at<=known
          AND (k.claim_id IN (SELECT claim_id FROM related_events)
               OR k.claim_id IN (SELECT related_claim_id FROM related_events))
        UNION
        SELECT v.bead_id,v.bead_version_id,v.access_scope_id FROM related_events e
        JOIN memoriesql.bead_versions v ON v.tenant_id=e.tenant_id AND v.bead_version_id=e.authoring_bead_version_id
        UNION
        SELECT v.bead_id,v.bead_version_id,v.access_scope_id FROM memoriesql.bead_supersessions s
        JOIN memoriesql.bead_versions v ON v.tenant_id=s.tenant_id AND v.bead_version_id=s.bead_version_id
        WHERE s.tenant_id=c.tenant_id AND s.superseded_bead_id=bead AND v.authored_at<=known
        UNION
        SELECT v.bead_id,v.bead_version_id,v.access_scope_id FROM memoriesql.bead_supersessions s
        JOIN memoriesql.bead_versions v ON v.tenant_id=s.tenant_id AND v.bead_version_id=s.superseded_bead_version_id
        JOIN memoriesql.bead_versions x ON x.tenant_id=s.tenant_id AND x.bead_version_id=s.bead_version_id
        WHERE s.tenant_id=c.tenant_id AND s.bead_id=bead AND x.authored_at<=known
    LOOP
        IF NOT EXISTS (
            SELECT 1 FROM memoriesql.accepted_bead_semantics a JOIN memoriesql.bead_versions v
              ON v.tenant_id=a.tenant_id AND v.bead_version_id=a.bead_version_id
            WHERE a.tenant_id=c.tenant_id AND a.workspace_id=c.workspace_id AND a.bead_id=dep.bead_id
              AND a.bead_version_id=dep.bead_version_id AND v.authored_at<=known
        ) THEN
            RAISE EXCEPTION 'claim_history_unavailable' USING ERRCODE='42501';
        END IF;
        IF dep.bead_id<>bead THEN
            scope_ids := scope_ids || memoriesql.owner_claim_root_scopes_v1(
                c.tenant_id,c.workspace_id,dep.bead_id,known,cutoff);
        END IF;
        scope_ids := array_append(scope_ids,dep.access_scope_id);
    END LOOP;

    -- Include a separate target of an authored decision and all withdrawals
    -- that affect displayed history. A supplemental notice can have its own
    -- derivation without authoring a claim. Follow its roots, not its family.
    FOR dep IN
        WITH targets AS (
            SELECT bead AS bead_id
            UNION
            SELECT k.bead_id FROM memoriesql.bead_claim_events e
            JOIN memoriesql.bead_claims k ON k.tenant_id=e.tenant_id AND k.claim_id=e.claim_id
            WHERE e.tenant_id=c.tenant_id AND e.workspace_id=c.workspace_id AND e.authoring_bead_id=bead
              AND e.origin='authored' AND e.recorded_at<=known
        )
        SELECT DISTINCT proof.* FROM targets x
        CROSS JOIN LATERAL memoriesql.claim_withdrawal_dependencies_v1(
            c.tenant_id,c.workspace_id,x.bead_id,known) proof
    LOOP
        scope_ids := scope_ids || ARRAY[dep.statement_scope,dep.evidence_scope];
        IF dep.evidence_bead<>bead THEN
            scope_ids := scope_ids || memoriesql.owner_claim_root_scopes_v1(
                c.tenant_id,c.workspace_id,dep.evidence_bead,known,cutoff);
        END IF;
    END LOOP;
    RETURN ARRAY(SELECT DISTINCT unnest(scope_ids));
END $$;
REVOKE ALL ON FUNCTION memoriesql.owner_claim_family_scopes_v1(uuid,timestamptz,timestamptz)
    FROM PUBLIC;

-- The legacy v1 *mixed* reader cannot represent assessed edges or a gap
-- in derivation roots. Keep its refusal. This separate owner read projects
-- only the claim family, with the same owner frame and root authority.
-- It never serializes relationship evidence, roots or independence counts.
CREATE FUNCTION memoriesql.inspect_owner_claims_v1(request jsonb) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, memoriesql SET row_security = off SET lock_timeout = '500ms' AS $$
DECLARE
    c memoriesql.authorization_contexts%ROWTYPE;
    cl memoriesql.bead_claims%ROWTYPE;
    dep record;
    cutoff timestamptz := statement_timestamp();
    scope_ids uuid[] := ARRAY[]::uuid[];
    known timestamptz;
    bead uuid;
    claims jsonb := '[]';
    statements jsonb;
    events jsonb;
    judgments jsonb := '[]';
    state jsonb;
    result jsonb;
    started timestamptz := clock_timestamp();
    unavailable CONSTANT jsonb := '{"contract_version":1,"outcome":"unavailable"}';
    budget CONSTANT jsonb := '{"contract_version":1,"outcome":"budget_exhausted"}';
BEGIN
    SELECT * INTO c FROM memoriesql.current_authorization_context();
    IF NOT FOUND OR c.principal_kind IS DISTINCT FROM 'human'
       OR memoriesql.current_context_has_capability('source.raw.read') IS NOT TRUE
       OR memoriesql.current_context_has_capability('memory.maintain') IS NOT TRUE
       OR memoriesql.relation_read_frame_authorized_v1(c.tenant_id) IS NOT TRUE
       OR jsonb_typeof(request) IS DISTINCT FROM 'object'
       OR request->'contract_version' IS DISTINCT FROM '1'::jsonb
       OR NOT (request ?& ARRAY['contract_version','bead_id','known_at'])
       OR request-ARRAY['contract_version','bead_id','known_at']<>'{}'
       OR octet_length(request::text)>1024
       OR COALESCE(request->>'bead_id','')!~'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
       OR jsonb_typeof(request->'known_at') NOT IN ('string','null')
       OR (request->>'known_at' IS NOT NULL AND request->>'known_at' !~
           '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?(Z|[+-][0-9]{2}:[0-9]{2})$')
    THEN RETURN unavailable; END IF;
    -- Same recorded-time rule as 0043. A later record cannot change the
    -- selected history. Evidence authorization, however, is always current.
    bead := (request->>'bead_id')::uuid;
    known := CASE WHEN request->>'known_at' IS NULL THEN cutoff
                  ELSE memoriesql.lifecycle_parse_time_v1(request->>'known_at') END;
    IF NOT isfinite(known) OR extract(year FROM known AT TIME ZONE 'UTC') NOT BETWEEN 1 AND 9999
       OR known>cutoff THEN RETURN unavailable; END IF;

    scope_ids:=memoriesql.owner_claim_family_scopes_v1(bead,known,cutoff);

    -- Same state interpreter and event selection as the mixed v1 reader.
    -- The full, authorized bead records above already checked the evidence
    -- for every statement in the accepted version. Never drop a hidden event.
    FOR cl IN
        SELECT k.* FROM memoriesql.bead_claims k
        WHERE k.tenant_id=c.tenant_id AND k.workspace_id=c.workspace_id
          AND k.bead_id=bead AND k.recorded_at<=known ORDER BY k.claim_id LIMIT 17
    LOOP
        IF jsonb_array_length(claims)>=16 THEN
            RAISE EXCEPTION 'claim_history_budget' USING ERRCODE='54000';
        END IF;
        SELECT jsonb_agg(jsonb_build_object('statement_id',s.statement_id,'text',s.statement_text)
                         ORDER BY s.statement_sequence)
        INTO statements FROM memoriesql.bead_claim_statements cs
        JOIN memoriesql.bead_semantic_statements s ON s.tenant_id=cs.tenant_id AND s.statement_id=cs.statement_id
        WHERE cs.tenant_id=cl.tenant_id AND cs.claim_id=cl.claim_id;
        IF statements IS NULL OR memoriesql.current_context_bead_version_authorized(
                cl.tenant_id,cl.workspace_id,cl.access_scope_id,cl.bead_version_id) IS NOT TRUE
           OR EXISTS (
                SELECT 1 FROM memoriesql.bead_claim_statements cs
                WHERE cs.tenant_id=cl.tenant_id AND cs.claim_id=cl.claim_id
                  AND memoriesql.current_context_semantic_statement_authorized(
                    cl.tenant_id,cl.workspace_id,cl.access_scope_id,cs.statement_id) IS NOT TRUE
           ) THEN
            RAISE EXCEPTION 'claim_history_unavailable' USING ERRCODE='42501';
        END IF;
        SELECT COALESCE(jsonb_agg(jsonb_build_object(
            'event_id',e.claim_event_id,'target_id',e.claim_id,'action',e.action,
            'related_id',e.related_claim_id,'reason',e.reason,'origin',e.origin,
            'authoring_bead_id',e.authoring_bead_id,'effective_at',memoriesql.relation_packet_time(e.effective_at),
            'recorded_at',memoriesql.relation_packet_time(e.recorded_at))
            ORDER BY e.recorded_at,e.claim_event_id),'[]') INTO events
        FROM (
            SELECT * FROM memoriesql.bead_claim_events x
            WHERE x.tenant_id=cl.tenant_id AND x.workspace_id=cl.workspace_id AND x.recorded_at<=known
              AND (x.claim_id=cl.claim_id OR (x.related_claim_id=cl.claim_id AND x.action IN ('dispute','resolve_dispute')))
            ORDER BY x.recorded_at,x.claim_event_id LIMIT 65
        ) e;
        IF jsonb_array_length(events)>64 THEN
            RAISE EXCEPTION 'claim_history_budget' USING ERRCODE='54000';
        END IF;
        state := memoriesql.bead_claim_state_v1(cl.tenant_id,cl.claim_id,known);
        claims := claims || jsonb_build_array(jsonb_build_object(
            'claim_id',cl.claim_id,'bead_id',cl.bead_id,'bead_version_id',cl.bead_version_id,
            'subject',cl.subject_text,'subject_mention_id',cl.subject_entity_mention_id,
            'slot',cl.slot_text,'value',cl.value_text,'applicability',cl.applicability_text,
            'statements',statements,'source_time',memoriesql.bead_source_clock_v1(cl.tenant_id,cl.bead_id),
            'recorded_at',memoriesql.relation_packet_time(cl.recorded_at),
            'state',state->'state','superseded_by',state->'superseded_by',
            'disputed_with',state->'disputed_with','origin_corrected_by',state->'origin_corrected_by',
            'events',events));
    END LOOP;
    FOR dep IN
        SELECT e.*, k.bead_id AS target_bead_id FROM memoriesql.bead_claim_events e
        JOIN memoriesql.bead_claims k ON k.tenant_id=e.tenant_id AND k.claim_id=e.claim_id
        WHERE e.tenant_id=c.tenant_id AND e.workspace_id=c.workspace_id AND e.authoring_bead_id=bead
          AND e.origin='authored' AND e.recorded_at<=known ORDER BY e.claim_id,e.action,e.claim_event_id
    LOOP
        judgments := judgments || jsonb_build_array(jsonb_build_object(
            'event_id',dep.claim_event_id,'target_claim_id',dep.claim_id,
            'target_bead_id',dep.target_bead_id,'action',dep.action,
            'related_claim_id',dep.related_claim_id,'reason',dep.reason));
    END LOOP;
    result := jsonb_build_object('contract_version',1,'outcome','available','bead_id',bead,
        'known_at',memoriesql.relation_packet_time(known),'claims',claims,'authored_claim_events',judgments);
    IF octet_length(memoriesql.lifecycle_canonical_json_v1(result))>262144
       OR clock_timestamp()-started>interval '2 seconds' THEN
        RAISE EXCEPTION 'claim_history_budget' USING ERRCODE='54000';
    END IF;
    IF memoriesql.relation_current_authority_v1(c.tenant_id) IS NOT TRUE
       OR memoriesql.current_context_has_capability('source.raw.read') IS NOT TRUE
       OR memoriesql.current_context_has_capability('memory.maintain') IS NOT TRUE
       OR EXISTS (SELECT 1 FROM unnest(scope_ids) x(id)
                  WHERE memoriesql.current_context_scope_time_authorized(id,'read',clock_timestamp()) IS NOT TRUE)
    THEN
        RAISE EXCEPTION 'claim_history_unavailable' USING ERRCODE='42501';
    END IF;
    RETURN result;
EXCEPTION
    WHEN insufficient_privilege OR no_data_found OR invalid_parameter_value
         OR invalid_datetime_format OR datetime_field_overflow OR invalid_text_representation
      THEN RETURN unavailable;
    WHEN query_canceled OR lock_not_available OR program_limit_exceeded THEN RETURN budget;
END $$;
REVOKE ALL ON FUNCTION memoriesql.inspect_owner_claims_v1(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION memoriesql.inspect_owner_claims_v1(jsonb) TO memoriesql_application;

-- Use M27 exactly, including its authority lock, deterministic claim locks,
-- idempotency and head check. The separate owner preview never authorizes a
-- write. Recheck both sides after M27, before any commit or replay response.
-- There is intentionally no exception handler here. A denial rolls back
-- the provisional claim event, evidence, receipt and outbox together.
CREATE FUNCTION memoriesql.record_owner_claim_event_v1(request jsonb) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, memoriesql SET row_security = off SET lock_timeout = '500ms' AS $$
DECLARE
    c memoriesql.authorization_contexts%ROWTYPE;
    receipt jsonb;
    cutoff timestamptz;
    selected uuid[];
    selected_id uuid;
    write_scopes uuid[] := ARRAY[]::uuid[];
    target memoriesql.bead_claims%ROWTYPE;
    scope_ids uuid[] := ARRAY[]::uuid[];
BEGIN
    SELECT * INTO c FROM memoriesql.current_authorization_context();
    IF NOT FOUND OR c.principal_kind IS DISTINCT FROM 'human'
       OR current_setting('transaction_isolation') IS DISTINCT FROM 'read committed'
       OR memoriesql.current_context_has_capability('source.raw.read') IS NOT TRUE
       OR memoriesql.current_context_has_capability('memory.maintain') IS NOT TRUE
       OR memoriesql.relation_current_authority_v1(c.tenant_id) IS NOT TRUE
       OR NOT (request ? 'expected_last_event_id')
    THEN RAISE EXCEPTION 'claim_review_unavailable' USING ERRCODE='42501'; END IF;

    receipt:=memoriesql.record_claim_event_v1(request);
    cutoff:=clock_timestamp();
    selected:=array_remove(ARRAY[(request->>'claim_id')::uuid,(request->>'related_claim_id')::uuid],NULL);
    -- The generic command allows supplemental evidence. The owner review
    -- requires every selected claim and only their immutable statements.
    IF EXISTS (
        SELECT 1 FROM jsonb_array_elements(request->'evidence') pin
        WHERE NOT EXISTS (
            SELECT 1 FROM memoriesql.bead_claim_statements s
            WHERE s.tenant_id=c.tenant_id AND s.claim_id=ANY(selected)
              AND s.statement_id=(pin->>'statement_id')::uuid
        )
    ) THEN RAISE EXCEPTION 'claim_review_unavailable' USING ERRCODE='42501'; END IF;
    FOREACH selected_id IN ARRAY selected LOOP
        SELECT * INTO STRICT target FROM memoriesql.bead_claims k
        WHERE k.tenant_id=c.tenant_id AND k.workspace_id=c.workspace_id AND k.claim_id=selected_id;
        IF memoriesql.lifecycle_bead_authorized(c.tenant_id,c.workspace_id,
               target.access_scope_id,target.bead_version_id) IS NOT TRUE
           OR NOT EXISTS (
               SELECT 1 FROM memoriesql.bead_claim_statements s
               JOIN jsonb_array_elements(request->'evidence') pin ON s.statement_id=(pin->>'statement_id')::uuid
               WHERE s.tenant_id=c.tenant_id AND s.claim_id=selected_id
           )
        THEN RAISE EXCEPTION 'claim_review_unavailable' USING ERRCODE='42501'; END IF;
        write_scopes:=array_append(write_scopes,target.access_scope_id);
        scope_ids:=scope_ids||memoriesql.owner_claim_family_scopes_v1(target.bead_id,cutoff,cutoff);
    END LOOP;
    IF memoriesql.relation_current_authority_v1(c.tenant_id) IS NOT TRUE
       OR memoriesql.current_context_has_capability('source.raw.read') IS NOT TRUE
       OR memoriesql.current_context_has_capability('memory.maintain') IS NOT TRUE
       OR EXISTS (SELECT 1 FROM unnest(scope_ids) x(id)
                  WHERE memoriesql.current_context_scope_time_authorized(id,'read',clock_timestamp()) IS NOT TRUE)
       OR EXISTS (SELECT 1 FROM unnest(write_scopes) x(id)
                  WHERE memoriesql.current_context_scope_time_authorized(id,'write',clock_timestamp()) IS NOT TRUE)
    THEN
        RAISE EXCEPTION 'claim_review_unavailable' USING ERRCODE='42501';
    END IF;
    RETURN receipt;
END $$;
REVOKE ALL ON FUNCTION memoriesql.record_owner_claim_event_v1(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION memoriesql.record_owner_claim_event_v1(jsonb) TO memoriesql_application;
