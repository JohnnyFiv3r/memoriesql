-- Separate owner consent for an existing pairing and an exact canonical source.
-- Revisions are monotonic, including withdrawal. Only the owner command may
-- add a row; the paired read cannot grant access or modify claim history.
CREATE TABLE memoriesql.enrollment_claim_read_revisions (
    tenant_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    access_scope_id uuid NOT NULL,
    source_object_id uuid NOT NULL,
    pairing_grant_id uuid NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    enabled boolean NOT NULL,
    owner_principal_id uuid NOT NULL,
    recorded_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, source_object_id, pairing_grant_id, revision),
    FOREIGN KEY (tenant_id, workspace_id, access_scope_id, source_object_id)
        REFERENCES memoriesql.source_objects (tenant_id, workspace_id, access_scope_id, source_object_id),
    FOREIGN KEY (tenant_id, workspace_id, pairing_grant_id)
        REFERENCES memoriesql.pairing_grants (tenant_id, workspace_id, pairing_grant_id),
    FOREIGN KEY (tenant_id, owner_principal_id) REFERENCES memoriesql.principals (tenant_id, principal_id)
);
ALTER TABLE memoriesql.enrollment_claim_read_revisions ENABLE ROW LEVEL SECURITY;
ALTER TABLE memoriesql.enrollment_claim_read_revisions FORCE ROW LEVEL SECURITY;
REVOKE ALL ON memoriesql.enrollment_claim_read_revisions FROM PUBLIC, memoriesql_application, memoriesql_worker;
CREATE TRIGGER enrollment_claim_read_immutable BEFORE UPDATE OR DELETE ON memoriesql.enrollment_claim_read_revisions
    FOR EACH ROW EXECUTE FUNCTION memoriesql.reject_immutable_change();

CREATE FUNCTION memoriesql.set_enrollment_claim_read_v1(request jsonb) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, memoriesql SET row_security = off SET lock_timeout = '500ms' AS $$
DECLARE
    c memoriesql.authorization_contexts%ROWTYPE;
    src memoriesql.source_objects%ROWTYPE;
    pairing_id uuid;
    prior integer;
    active boolean;
    configure boolean;
    denied CONSTANT jsonb := '{"contract_version":1,"outcome":"unavailable"}';
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed'
       OR jsonb_typeof(request) IS DISTINCT FROM 'object'
       OR request->'contract_version' IS DISTINCT FROM '1'::jsonb
       OR request - ARRAY['contract_version','source_object_id','pairing_grant_id','enabled','expected_revision'] <> '{}'
       OR NOT (request ?& ARRAY['source_object_id','pairing_grant_id'])
       OR (request ? 'enabled') <> (request ? 'expected_revision')
    THEN RETURN denied; END IF;
    configure := request ? 'enabled';
    IF configure AND (jsonb_typeof(request->'enabled') IS DISTINCT FROM 'boolean'
        OR jsonb_typeof(request->'expected_revision') IS DISTINCT FROM 'number'
        OR request->>'expected_revision' !~ '^(0|[1-9][0-9]{0,9})$') THEN RETURN denied; END IF;
    SELECT * INTO c FROM memoriesql.current_authorization_context();
    IF c.principal_kind IS DISTINCT FROM 'human' OR c.user_id IS NULL OR c.pairing_grant_id IS NOT NULL
    THEN RETURN denied; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(c.tenant_id::text || ':semantic_outcome_authority:',0));
    pairing_id := (request->>'pairing_grant_id')::uuid;
    active := (request->>'enabled')::boolean;
    SELECT s.* INTO src FROM memoriesql.source_objects s
    JOIN memoriesql.access_scopes a USING (tenant_id, workspace_id, access_scope_id)
    WHERE s.tenant_id=c.tenant_id AND s.workspace_id=c.workspace_id AND s.owner_user_id=c.user_id
      AND s.source_object_id=(request->>'source_object_id')::uuid AND a.mode='explicit'
      AND NOT EXISTS (SELECT 1 FROM memoriesql.source_objects other WHERE other.tenant_id=s.tenant_id
          AND other.access_scope_id=s.access_scope_id AND other.source_object_id<>s.source_object_id);
    IF NOT FOUND OR NOT memoriesql.current_context_has_capability('source.share')
       OR NOT memoriesql.current_context_source_authorized(src.access_scope_id,src.source_object_id,'source.share','share')
       OR NOT memoriesql.current_context_scope_time_authorized(src.access_scope_id,'share',clock_timestamp())
       OR NOT EXISTS (SELECT 1 FROM memoriesql.authentication_credentials cr
           WHERE cr.tenant_id=c.tenant_id AND cr.credential_id=c.credential_id
             AND cr.principal_id=c.principal_id AND cr.status='active' AND cr.expires_at>clock_timestamp())
       OR NOT EXISTS (SELECT 1 FROM memoriesql.pairing_grants p WHERE p.tenant_id=c.tenant_id
           AND p.workspace_id=c.workspace_id AND p.pairing_grant_id=pairing_id AND p.on_behalf_of_user_id=c.user_id)
    THEN RETURN denied; END IF;
    SELECT r.revision INTO prior FROM memoriesql.enrollment_claim_read_revisions r
    WHERE r.tenant_id=c.tenant_id AND r.source_object_id=src.source_object_id AND r.pairing_grant_id=pairing_id
    ORDER BY r.revision DESC LIMIT 1;
    prior := COALESCE(prior,0);
    IF NOT configure THEN
        SELECT r.enabled INTO active FROM memoriesql.enrollment_claim_read_revisions r WHERE r.tenant_id=c.tenant_id
            AND r.source_object_id=src.source_object_id AND r.pairing_grant_id=pairing_id AND r.revision=prior;
        RETURN jsonb_build_object('contract_version',1,'outcome','configured','enabled',COALESCE(active,false),'revision',prior);
    END IF;
    -- Disable remains possible after a pairing revision removes the scope.
    IF active AND NOT EXISTS (
        SELECT 1 FROM (SELECT r.* FROM memoriesql.pairing_grant_revisions r
            WHERE r.tenant_id=c.tenant_id AND r.workspace_id=c.workspace_id AND r.pairing_grant_id=pairing_id
            ORDER BY r.revision DESC LIMIT 1) latest
        WHERE latest.status='active' AND latest.issued_at<=clock_timestamp() AND latest.expires_at>clock_timestamp()
          AND src.access_scope_id=ANY(latest.allowed_access_scope_ids)
          AND latest.allowed_capabilities @> ARRAY['memory.query','source.read']::text[])
    THEN RETURN denied; END IF;
    IF prior<>(request->>'expected_revision')::integer OR (prior=0 AND NOT active) THEN RETURN denied; END IF;
    INSERT INTO memoriesql.enrollment_claim_read_revisions
      (tenant_id,workspace_id,access_scope_id,source_object_id,pairing_grant_id,revision,enabled,owner_principal_id,recorded_at)
    VALUES (c.tenant_id,c.workspace_id,src.access_scope_id,src.source_object_id,pairing_id,prior+1,active,c.principal_id,clock_timestamp());
    RETURN jsonb_build_object('contract_version',1,'outcome','configured','enabled',active,'revision',prior+1);
EXCEPTION WHEN data_exception OR insufficient_privilege THEN RETURN denied;
END $$;
REVOKE ALL ON FUNCTION memoriesql.set_enrollment_claim_read_v1(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION memoriesql.set_enrollment_claim_read_v1(jsonb) TO memoriesql_application;

-- Reuse PR-05's authorization for each known accepted version, statement and
-- evidence unit. Even another currently readable source cannot contribute
-- through this enrollment. Internal source/statement records never leave SQL.
CREATE FUNCTION memoriesql.enrolled_claim_bead_records_v1(src memoriesql.source_objects,
    bead uuid, version_id uuid, known timestamptz) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,memoriesql SET row_security=off AS $$
DECLARE records jsonb; cutoff timestamptz; dependencies jsonb;
BEGIN
    records := memoriesql.query_bead_records_v1(src.tenant_id,bead,known);
    IF NOT EXISTS (SELECT 1 FROM jsonb_array_elements(records) r
           WHERE r->>'kind'='accepted_bead' AND r->>'id'=version_id::text)
       OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(records) r
           WHERE r->>'kind'='source_object' AND r->>'id'=src.source_object_id::text)
       OR EXISTS (SELECT 1 FROM jsonb_array_elements(records) r
           WHERE r->>'kind'='source_object' AND r->>'id' IS DISTINCT FROM src.source_object_id::text)
    THEN RAISE EXCEPTION 'claim_read_unavailable' USING ERRCODE='42501'; END IF;
    -- The retained result cannot attest a derivation accepted after delivery.
    -- Authorize both cuts as this agent, keeping the response at its original
    -- cut. Root identities are internal and cannot widen the enrollment.
    FOR cutoff IN SELECT DISTINCT unnest(ARRAY[known,statement_timestamp()]) LOOP
        dependencies := memoriesql.qualified_bead_roots_v2(
            src.tenant_id,bead,cutoff,'agent')->'dependencies';
        IF NOT EXISTS (SELECT 1 FROM jsonb_array_elements(dependencies) r
                       WHERE r->>'kind'='source_event')
           OR EXISTS (SELECT 1 FROM jsonb_array_elements(dependencies) r
               WHERE r->>'kind'='source_event' AND NOT EXISTS (
                   SELECT 1 FROM memoriesql.source_events e
                   WHERE e.tenant_id=src.tenant_id AND e.workspace_id=src.workspace_id
                     AND e.event_id=(r->>'id')::uuid AND e.source_object_id=src.source_object_id
                     AND e.access_scope_id=src.access_scope_id))
        THEN RAISE EXCEPTION 'claim_read_unavailable' USING ERRCODE='42501'; END IF;
    END LOOP;
    RETURN records;
END $$;
REVOKE ALL ON FUNCTION memoriesql.enrolled_claim_bead_records_v1(memoriesql.source_objects,uuid,uuid,timestamptz) FROM PUBLIC;

CREATE FUNCTION memoriesql.enrolled_claim_support_v1(src memoriesql.source_objects,
    claim memoriesql.bead_claims, known timestamptz) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,memoriesql SET row_security=off AS $$
DECLARE records jsonb; pins jsonb; missing boolean;
BEGIN
    IF claim.tenant_id IS DISTINCT FROM src.tenant_id OR claim.workspace_id IS DISTINCT FROM src.workspace_id
       OR claim.access_scope_id IS DISTINCT FROM src.access_scope_id OR claim.recorded_at>known
    THEN RAISE EXCEPTION 'claim_read_unavailable' USING ERRCODE='42501'; END IF;
    records := memoriesql.enrolled_claim_bead_records_v1(src,claim.bead_id,claim.bead_version_id,known);
    -- LEFT JOIN makes a claim statement with no authorized source a refusal.
    SELECT jsonb_agg(jsonb_build_object('statement_id',cs.statement_id,'source_unit_id',ev->>'source_unit_id',
            'content_sha256',ev->>'content_hash') ORDER BY cs.statement_id,ev->>'source_unit_id'),
           bool_or(ev IS NULL) INTO pins,missing
    FROM memoriesql.bead_claim_statements cs LEFT JOIN LATERAL (
        SELECT r->'row' AS ev FROM jsonb_array_elements(records) r
        WHERE r->>'kind'='statement_evidence' AND r#>>'{row,statement_id}'=cs.statement_id::text
    ) proofs ON true
    WHERE cs.tenant_id=claim.tenant_id AND cs.claim_id=claim.claim_id;
    IF pins IS NULL OR missing OR jsonb_array_length(pins)>64 THEN
        RAISE EXCEPTION 'claim_read_unavailable' USING ERRCODE='42501'; END IF;
    RETURN pins;
END $$;
REVOKE ALL ON FUNCTION memoriesql.enrolled_claim_support_v1(memoriesql.source_objects,memoriesql.bead_claims,timestamptz) FROM PUBLIC;

CREATE FUNCTION memoriesql.enrolled_claim_event_evidence_v1(src memoriesql.source_objects,
    event_row memoriesql.bead_claim_events, known timestamptz) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,memoriesql SET row_security=off AS $$
DECLARE item record; records jsonb; pins jsonb := '[]'; proof jsonb;
BEGIN
    IF event_row.workspace_id IS DISTINCT FROM src.workspace_id OR event_row.tenant_id IS DISTINCT FROM src.tenant_id
       OR event_row.recorded_at>known THEN RAISE EXCEPTION 'claim_read_unavailable' USING ERRCODE='42501'; END IF;
    IF event_row.origin='authored' THEN
        PERFORM memoriesql.enrolled_claim_bead_records_v1(src,event_row.authoring_bead_id,event_row.authoring_bead_version_id,known);
    END IF;
    -- Links commit atomically with the judgment. Check every link even if its
    -- insertion clock falls just after the event's own recorded_at (M0062).
    FOR item IN SELECT l.statement_id,l.evidence_source_unit_id,s.bead_id,s.bead_version_id
        FROM memoriesql.semantic_evidence_links l JOIN memoriesql.bead_semantic_statements s USING(tenant_id,workspace_id,statement_id)
        WHERE l.tenant_id=src.tenant_id AND l.owner_kind='claim_event' AND l.owner_id=event_row.claim_event_id
        ORDER BY l.statement_id,l.evidence_source_unit_id LIMIT 65
    LOOP
        IF jsonb_array_length(pins)=64 THEN RAISE EXCEPTION 'claim_read_unavailable' USING ERRCODE='42501'; END IF;
        records := memoriesql.enrolled_claim_bead_records_v1(src,item.bead_id,item.bead_version_id,known);
        SELECT r->'row' INTO proof FROM jsonb_array_elements(records) r WHERE r->>'kind'='statement_evidence'
            AND r#>>'{row,statement_id}'=item.statement_id::text AND r#>>'{row,source_unit_id}'=item.evidence_source_unit_id::text;
        IF proof IS NULL THEN RAISE EXCEPTION 'claim_read_unavailable' USING ERRCODE='42501'; END IF;
        pins := pins || jsonb_build_array(jsonb_build_object('statement_id',item.statement_id,
            'source_unit_id',item.evidence_source_unit_id,'content_sha256',proof->>'content_hash'));
    END LOOP;
    RETURN pins;
END $$;
REVOKE ALL ON FUNCTION memoriesql.enrolled_claim_event_evidence_v1(memoriesql.source_objects,memoriesql.bead_claim_events,timestamptz) FROM PUBLIC;

-- An original, settled delivery of one actual row, with typed references in the
-- sealed result schema. Merely seeing two references elsewhere on a page, or
-- having their values in the protected population, cannot identify a position.
CREATE FUNCTION memoriesql.enrolled_claim_anchor_v1(src memoriesql.source_objects,
    run_id uuid, origin jsonb, source_ref jsonb, statement uuid)
RETURNS TABLE (known_at timestamptz, source_scopes uuid[])
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,memoriesql SET row_security=off AS $$
DECLARE
    result_id_value uuid := (origin#>>'{result,result_id}')::uuid;
    hash text := origin#>>'{result,content_digest}';
    a memoriesql.result_preparation_artifacts%ROWTYPE;
    st memoriesql.bead_semantic_statements%ROWTYPE;
    r memoriesql.query_runs%ROWTYPE;
    c memoriesql.authorization_contexts%ROWTYPE;
    body jsonb; binding jsonb; bound jsonb; statement_ref jsonb;
BEGIN
    c := memoriesql.result_preparation_authority_v1();
    SELECT * INTO r FROM memoriesql.query_runs WHERE tenant_id=c.tenant_id AND run_ref=run_id;
    IF memoriesql.query_run_owner_v1(r,c) IS NOT TRUE OR r.expires_at<=clock_timestamp()
       OR EXISTS (SELECT 1 FROM memoriesql.query_run_closures z WHERE z.tenant_id=r.tenant_id AND z.run_ref=r.run_ref)
    THEN RAISE EXCEPTION 'claim_read_unavailable' USING ERRCODE='42501'; END IF;
    -- The originally delivered access context controls retention. A named or
    -- automatic checkpoint may outlive standalone retention, but never a dead
    -- consuming run or a released/expired context.
    PERFORM memoriesql.query_result_access_v1(result_id_value,hash,origin->'access');
    SELECT x.* INTO a FROM memoriesql.result_preparation_artifacts x
        JOIN memoriesql.query_result_creations q ON q.tenant_id=x.tenant_id AND q.result_id=x.artifact_ref
    WHERE x.tenant_id=src.tenant_id AND x.artifact_ref=result_id_value
        AND q.content_digest=hash;
    IF NOT FOUND THEN RAISE EXCEPTION 'claim_read_unavailable' USING ERRCODE='42501'; END IF;
    body := convert_from(a.content_bytes,'UTF8')::jsonb;
    binding := (convert_from(a.dependency_bytes,'UTF8')::jsonb)#>ARRAY['evidence_bindings',source_ref->>'ref'];
    IF binding IS DISTINCT FROM jsonb_build_object('statement_id',statement,'source_unit_id',source_ref->'unit_ref',
            'content_sha256',source_ref->'content_sha256') THEN
        RAISE EXCEPTION 'claim_read_unavailable' USING ERRCODE='42501'; END IF;
    SELECT s.* INTO STRICT st FROM memoriesql.bead_semantic_statements s
        JOIN memoriesql.source_events se USING (tenant_id,workspace_id,access_scope_id,event_id)
        WHERE s.tenant_id=src.tenant_id AND s.workspace_id=src.workspace_id AND s.access_scope_id=src.access_scope_id
          AND s.statement_id=statement AND se.source_object_id=src.source_object_id;
    statement_ref := jsonb_build_object('kind','statement','ref',statement,'version_ref',st.bead_version_id);
    IF NOT EXISTS (
        SELECT 1 FROM memoriesql.query_disclosures x
        JOIN memoriesql.query_deliveries d USING(tenant_id,delivery_ref)
        JOIN memoriesql.query_steps step USING(tenant_id,run_ref,step_key)
        CROSS JOIN LATERAL jsonb_array_elements(body->'rows') WITH ORDINALITY AS rr(row_data,row_no)
        WHERE x.tenant_id=src.tenant_id AND d.run_ref=run_id AND step.state='complete' AND step.purged_at IS NULL
          AND d.state='settled' AND d.outcome='available' AND d.response_sha256=x.response_sha256
          AND x.result_id=result_id_value AND x.content_digest=hash AND x.access_context=origin->'access'
          AND rr.row_no BETWEEN x.first_row AND x.first_row+x.row_count-1
          AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(x.delivered_refs) k WHERE k::jsonb=source_ref)
          AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(x.delivered_refs) k WHERE k::jsonb=statement_ref)
          AND EXISTS (SELECT 1 FROM jsonb_array_elements(body->'result_schema') WITH ORDINALITY col(schema_col,n)
              WHERE schema_col->>'ref_type'='statement_ref' AND rr.row_data->'values'->>((n-1)::int)=statement::text)
          AND EXISTS (SELECT 1 FROM jsonb_array_elements(body->'result_schema') WITH ORDINALITY col(schema_col,n)
              WHERE schema_col->>'ref_type'='evidence_ref_ref' AND rr.row_data->'values'->>((n-1)::int)=source_ref->>'ref')
    ) THEN RAISE EXCEPTION 'claim_read_unavailable' USING ERRCODE='42501'; END IF;
    bound := memoriesql.bind_query_source_text_v1(src.tenant_id,source_ref,result_id_value);
    IF EXISTS (SELECT 1 FROM jsonb_array_elements(bound->'records') rec
            WHERE rec->>'kind'='source_object' AND rec->>'id' IS DISTINCT FROM src.source_object_id::text)
       OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(bound->'records') rec
            WHERE rec->>'kind'='source_object' AND rec->>'id'=src.source_object_id::text)
    THEN RAISE EXCEPTION 'claim_read_unavailable' USING ERRCODE='42501'; END IF;
    -- M0065: a join may depend on more enrolled scopes than the requested
    -- statement. Preserve all scope IDs privately for the final clock check.
    RETURN QUERY SELECT (bound->>'known_at')::timestamptz,array_agg(DISTINCT se.access_scope_id)
        FROM jsonb_array_elements(convert_from(decode((convert_from(a.dependency_bytes,'UTF8')::jsonb)
            ->>'manifest_base64','base64'),'UTF8')::jsonb) AS manifest(pin)
        LEFT JOIN memoriesql.source_events se ON se.tenant_id=c.tenant_id AND se.workspace_id=c.workspace_id
            AND se.event_id=CASE WHEN pin->>'kind'='source_event' THEN (pin->>'id')::uuid END
        WHERE pin->>'kind'='source_event';
END $$;
REVOKE ALL ON FUNCTION memoriesql.enrolled_claim_anchor_v1(memoriesql.source_objects,uuid,jsonb,jsonb,uuid) FROM PUBLIC;

CREATE FUNCTION memoriesql.read_claim_candidates_v1(request jsonb) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path=pg_catalog,memoriesql SET row_security=off SET lock_timeout='500ms' AS $$
DECLARE
    c memoriesql.authorization_contexts%ROWTYPE;
    src memoriesql.source_objects%ROWTYPE;
    claim memoriesql.bead_claims%ROWTYPE;
    other memoriesql.bead_claims%ROWTYPE;
    event_row memoriesql.bead_claim_events%ROWTYPE;
    correction record;
    withdrawal memoriesql.bead_claim_events%ROWTYPE;
    grant_enabled boolean; known timestamptz; checked_at timestamptz; statement uuid; run_id uuid; other_id uuid;
    origin_scopes uuid[];
    cp memoriesql.query_checkpoints%ROWTYPE;
    candidates jsonb := '[]'; revisions jsonb; support jsonb; related_support jsonb;
    evidence jsonb; state jsonb; answer jsonb;
    denied CONSTANT jsonb := '{"contract_version":1,"outcome":"unavailable"}';
BEGIN
    IF jsonb_typeof(request) IS DISTINCT FROM 'object' OR octet_length(request::text)>16384
       OR request->'contract_version' IS DISTINCT FROM '1'::jsonb
       OR request - ARRAY['contract_version','source_object_id','run_ref','origin','source','statement_id']<>'{}'
       OR jsonb_typeof(request->'origin') IS DISTINCT FROM 'object'
       OR (request->'origin') - ARRAY['result','access']<>'{}'
       OR jsonb_typeof(request#>'{origin,result}') IS DISTINCT FROM 'object'
       OR (request#>'{origin,result}') - ARRAY['result_id','content_digest']<>'{}'
       OR jsonb_typeof(request->'source') IS DISTINCT FROM 'object'
       OR request#>>'{source,kind}' IS DISTINCT FROM 'source'
       OR (request->'source') - ARRAY['kind','ref','unit_ref','content_sha256']<>'{}'
    THEN RETURN denied; END IF;
    -- The trusted broker holds the session fence before it opens this RR
    -- snapshot (relation_projection_frame). M0031 asserts the tenant fence
    -- and transaction mode in SQL; the application login stays host-only.
    c := memoriesql.result_preparation_authority_v1();
    IF c.principal_kind IS DISTINCT FROM 'agent' OR c.pairing_grant_id IS NULL OR c.on_behalf_of_user_id IS NULL
    THEN RETURN denied; END IF;
    SELECT * INTO src FROM memoriesql.source_objects s WHERE s.tenant_id=c.tenant_id AND s.workspace_id=c.workspace_id
        AND s.source_object_id=(request->>'source_object_id')::uuid AND s.owner_user_id=c.on_behalf_of_user_id;
    IF NOT FOUND OR NOT memoriesql.current_context_source_authorized(src.access_scope_id,src.source_object_id,'memory.query','read')
       OR NOT memoriesql.current_context_source_authorized(src.access_scope_id,src.source_object_id,'source.read','read')
       OR NOT memoriesql.current_context_scope_time_authorized(src.access_scope_id,'read',clock_timestamp())
    THEN RETURN denied; END IF;
    SELECT x.enabled INTO grant_enabled FROM memoriesql.enrollment_claim_read_revisions x
    WHERE x.tenant_id=src.tenant_id AND x.workspace_id=src.workspace_id AND x.access_scope_id=src.access_scope_id
        AND x.source_object_id=src.source_object_id AND x.pairing_grant_id=c.pairing_grant_id
    ORDER BY x.revision DESC LIMIT 1;
    IF grant_enabled IS NOT TRUE THEN RETURN denied; END IF;
    run_id := (request->>'run_ref')::uuid;
    statement := (request->>'statement_id')::uuid;
    SELECT frame.known_at,frame.source_scopes INTO STRICT known,origin_scopes
        FROM memoriesql.enrolled_claim_anchor_v1(src,run_id,request->'origin',request->'source',statement) frame;
    FOR claim IN SELECT cl.* FROM memoriesql.bead_claims cl JOIN memoriesql.bead_claim_statements cs USING(tenant_id,claim_id)
        WHERE cl.tenant_id=src.tenant_id AND cs.statement_id=statement AND cl.recorded_at<=known
        ORDER BY cl.claim_id LIMIT 17
    LOOP
        IF jsonb_array_length(candidates)=16 THEN RETURN denied; END IF;
        support := memoriesql.enrolled_claim_support_v1(src,claim,known);
        revisions := '[]';
        FOR event_row IN SELECT e.* FROM memoriesql.bead_claim_events e
            WHERE e.tenant_id=src.tenant_id AND (e.claim_id=claim.claim_id OR e.related_claim_id=claim.claim_id)
                AND e.recorded_at<=known ORDER BY e.recorded_at,e.claim_event_id LIMIT 65
        LOOP
            IF jsonb_array_length(revisions)=64 THEN RETURN denied; END IF;
            evidence := memoriesql.enrolled_claim_event_evidence_v1(src,event_row,known);
            other_id := CASE WHEN event_row.claim_id=claim.claim_id THEN event_row.related_claim_id ELSE event_row.claim_id END;
            related_support := '[]';
            IF other_id IS NOT NULL THEN
                SELECT * INTO STRICT other FROM memoriesql.bead_claims cl WHERE cl.tenant_id=src.tenant_id AND cl.claim_id=other_id;
                related_support := memoriesql.enrolled_claim_support_v1(src,other,known);
                -- M0062: a retraction of the other position can change this
                -- candidate's state. Authorize the complete evidence before
                -- interpreting that state, including hidden withdrawal proofs.
                FOR withdrawal IN SELECT e.* FROM memoriesql.bead_claim_events e WHERE e.tenant_id=src.tenant_id
                    AND e.claim_id=other_id AND e.action='retract' AND e.recorded_at<=known
                LOOP
                    PERFORM memoriesql.enrolled_claim_event_evidence_v1(src,withdrawal,known);
                END LOOP;
            END IF;
            revisions := revisions || jsonb_build_array(jsonb_build_object('action',event_row.action,
                'direction',CASE WHEN event_row.claim_id=claim.claim_id THEN 'outgoing' ELSE 'incoming' END,
                'recorded_at',memoriesql.relation_packet_time(event_row.recorded_at),
                'related_claim_id',other_id,'related_support',related_support,'evidence',evidence));
        END LOOP;
        state := memoriesql.bead_claim_state_v1(src.tenant_id,claim.claim_id,known);
        -- Keep the correction dependency private while still authorizing its
        -- actual superseding version, even when it has no accepted claims.
        FOR correction IN SELECT b.bead_id,b.bead_version_id FROM memoriesql.bead_supersessions b
            JOIN memoriesql.bead_versions v ON v.tenant_id=b.tenant_id AND v.bead_version_id=b.bead_version_id
            WHERE b.tenant_id=src.tenant_id AND b.superseded_bead_id=claim.bead_id AND v.authored_at<=known
        LOOP
            PERFORM memoriesql.enrolled_claim_bead_records_v1(src,correction.bead_id,correction.bead_version_id,known);
        END LOOP;
        candidates := candidates || jsonb_build_array(jsonb_build_object('claim_id',claim.claim_id,'subject',claim.subject_text,
            'slot',claim.slot_text,'value',claim.value_text,'applicability',claim.applicability_text,
            'state',state->'state','support',support,'revisions',revisions));
        IF octet_length(candidates::text)>65536 THEN RETURN denied; END IF;
    END LOOP;
    answer := jsonb_build_object('contract_version',1,'outcome','available','known_at',memoriesql.relation_packet_time(known),
        'candidates',candidates);
    -- The shared authority fence orders mutations; time-limited read authority
    -- and run/result lifetimes can end without a mutation during this call.
    IF memoriesql.query_result_context_live_v1((request#>>'{origin,result,result_id}')::uuid,
            request#>>'{origin,result,content_digest}',request#>'{origin,access}') IS NOT TRUE THEN RETURN denied; END IF;
    -- A checkpoint can hold other roots. M0067 checks every event scope in
    -- its working chain. Apply that clock check to ordinary automatic roots too.
    IF request#>>'{origin,access,kind}'='checkpoint' THEN
        SELECT * INTO STRICT cp FROM memoriesql.query_checkpoints x WHERE x.tenant_id=c.tenant_id
            AND x.checkpoint_id=(request#>>'{origin,access,checkpoint_id}')::uuid;
        IF memoriesql.named_checkpoint_clock_live_v1(cp,request#>'{origin,access,basis}') IS NOT TRUE THEN RETURN denied; END IF;
    END IF;
    checked_at := clock_timestamp();
    IF octet_length(answer::text)>65536 OR NOT memoriesql.relation_current_authority_v1(src.tenant_id)
       OR NOT memoriesql.current_context_scope_time_authorized(src.access_scope_id,'read',checked_at)
       OR origin_scopes IS NULL OR EXISTS (SELECT 1 FROM unnest(origin_scopes) s(scope_id)
            WHERE memoriesql.current_context_scope_time_authorized(s.scope_id,'read',checked_at) IS NOT TRUE)
       OR NOT EXISTS (SELECT 1 FROM memoriesql.pairing_grant_revisions p WHERE p.tenant_id=c.tenant_id
            AND p.pairing_grant_id=c.pairing_grant_id AND p.revision=c.pairing_grant_revision AND p.expires_at>clock_timestamp())
       OR NOT EXISTS (SELECT 1 FROM memoriesql.query_runs r WHERE r.tenant_id=c.tenant_id AND r.run_ref=run_id
            AND r.expires_at>clock_timestamp())
    THEN RETURN denied; END IF;
    RETURN answer;
EXCEPTION WHEN insufficient_privilege OR no_data_found OR data_exception THEN RETURN denied;
END $$;
REVOKE ALL ON FUNCTION memoriesql.read_claim_candidates_v1(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION memoriesql.read_claim_candidates_v1(jsonb) TO memoriesql_application;
