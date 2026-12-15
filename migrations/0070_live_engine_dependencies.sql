-- Current deletion status is an additional condition for native evidence.
-- No extension, credential or serving authority is installed by this migration.
-- The installation owner alone provisions an exact-source, transaction-live
-- projection. There is no positive cache, fallback to an export or user input.
CREATE FUNCTION memoriesql.native_event_live_v1(
    t uuid, w uuid, source_id uuid, canonical_id uuid,
    native_key text, revision_key text
) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, memoriesql SET row_security = off AS $$
DECLARE
    live_relation text := 'live_engine_' || replace(source_id::text, '-', '');
    native_workspace text;
    native_id uuid;
    enrolled_scope text;
    proof_hash text;
BEGIN
    -- M0061 requires this external identity even for the first binding.
    -- Capture sets it before authorship. Do not mistake an as-yet unbound
    -- capture for an independently authored event.
    IF native_key IS NULL OR left(native_key, 15) <> 'core-memory.v2:'
       OR length(native_key) NOT BETWEEN 53 AND 180
       OR substr(native_key, length(native_key) - 36, 1) <> ':' THEN
        RETURN false;
    END IF;
    native_id := right(native_key, 36)::uuid;
    native_workspace := substr(native_key, 16, length(native_key) - 52);
    IF native_key <> 'core-memory.v2:' || native_workspace || ':' || native_id::text
       OR btrim(native_workspace) = ''
       OR (left(revision_key, 15) = 'core-memory.v2:' AND revision_key <> native_key) THEN
        RETURN false;
    END IF;
    SELECT s.external_object_id INTO STRICT enrolled_scope
    FROM memoriesql.source_objects s
    WHERE s.tenant_id=t AND s.workspace_id=w AND s.source_object_id=source_id
        AND s.source_system='core-memory' AND s.object_kind='engine_scope';

    -- Only a relation in the fixed custodian namespace owned by the definer
    -- is a status authority. It may be a local live view or a foreign table
    -- backed by the same view. A table of previously observed statuses cannot
    -- take its place. The caller has no schema, mapping or SQL control.
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_namespace n
        JOIN pg_catalog.pg_class r ON r.relnamespace=n.oid
        WHERE n.nspname='memoriesql_claim_guard'
          AND n.nspowner=current_user::regrole AND r.relowner=n.nspowner
          AND r.relname=live_relation AND r.relkind IN ('f','v')
    ) THEN RETURN false; END IF;

    EXECUTE format(
        'SELECT x.event_sha256 FROM memoriesql_claim_guard.%I x
          WHERE x.engine_event_id = $1 AND x.tenant_id = $2 AND x.workspace_id = $3
            AND x.source_object_id = $4 AND x.engine_workspace = $5 AND x.engine_scope = $6',
        live_relation)
        INTO STRICT proof_hash USING native_id, t, w, source_id, native_workspace, enrolled_scope;
    IF proof_hash IS NULL OR proof_hash !~ '^[0-9a-f]{64}$' THEN RETURN false; END IF;
    -- A captured event can have an issued worker task before a citation
    -- exists. Check each materialized unit against the complete normalized
    -- UTF-8 event, never just an identifier or the package inventory hash.
    -- Ingress may check authority before inserting the first unit.
    IF EXISTS (
        SELECT FROM memoriesql.logical_unit_materializations u
        LEFT JOIN memoriesql.logical_unit_query_facts f
          ON (f.tenant_id,f.source_unit_id,f.package_id)=(u.tenant_id,u.source_unit_id,u.package_id)
        WHERE u.tenant_id=t AND u.workspace_id=w AND u.event_id=canonical_id
          AND (f.normalized IS NOT TRUE OR
            encode(sha256(convert_to(f.normalized_text,'UTF8')),'hex') IS DISTINCT FROM proof_hash)
    ) THEN RETURN false; END IF;
    -- Once bound, independently require agreement with the issued receipt.
    RETURN NOT EXISTS (
        SELECT 1 FROM memoriesql.engine_event_evidence m
        WHERE m.tenant_id=t AND m.source_object_id=source_id
          AND m.engine_workspace=native_workspace AND m.engine_event_id=native_id
          AND (m.workspace_id<>w OR m.event_id<>canonical_id OR m.event_sha256<>proof_hash)
    );
EXCEPTION WHEN OTHERS THEN
    -- Includes absent/ambiguous proof, connection failure, locked row and
    -- withdrawn view permission. Do not expose a server, DSN or native id.
    RETURN false;
END $$;
REVOKE ALL ON FUNCTION memoriesql.native_event_live_v1(uuid, uuid, uuid, uuid, text, text) FROM PUBLIC;

-- Keep the existing per-event authorization function and its grants. Both
-- owner and paired reads reach this check for every supporting statement.
CREATE OR REPLACE FUNCTION memoriesql.current_context_event_authorized(
    requested_access_scope_id uuid,
    requested_event_id uuid,
    requested_capability text,
    requested_permission text
)
RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, memoriesql
AS $$
    SELECT EXISTS (
        SELECT 1
        FROM memoriesql.current_authorization_context() AS context
        JOIN memoriesql.source_events AS ev
          ON ev.tenant_id = context.tenant_id
         AND ev.workspace_id = context.workspace_id
         AND ev.access_scope_id = requested_access_scope_id
         AND ev.event_id = requested_event_id
        WHERE CASE
            WHEN memoriesql.current_context_source_authorized(
                requested_access_scope_id, ev.source_object_id,
                requested_capability, requested_permission
            ) IS NOT TRUE THEN false
            WHEN ev.source_system='core-memory' AND (
                left(ev.external_event_id, 15)='core-memory.v2:'
                OR left(ev.source_revision_key, 15)='core-memory.v2:'
            )
            THEN memoriesql.native_event_live_v1(
                ev.tenant_id, ev.workspace_id, ev.source_object_id, ev.event_id,
                ev.external_event_id, ev.source_revision_key
            )
            ELSE true
        END
    )
$$;

-- The earlier owner reader checked additional withdrawal evidence only.
-- Every returned lifecycle decision also depends on its own evidence. Apply
-- the same current checks to those links at any requested historical cutoff.
-- Retain both the statement and evidence scopes for readers which must
-- recheck expiring grants at completion, after this traversal has finished.
CREATE FUNCTION memoriesql.claim_withdrawal_dependencies_v1(
    t uuid, w uuid, inspected_bead uuid, known timestamptz
) RETURNS TABLE (evidence_bead uuid, statement_scope uuid, evidence_scope uuid)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, memoriesql SET row_security = off AS $$
DECLARE
    dependency record;
BEGIN
    FOR dependency IN
        WITH inspected_claims AS (
            SELECT c.claim_id
            FROM memoriesql.bead_claims AS c
            WHERE c.tenant_id = t AND c.workspace_id = w
              AND c.bead_id = inspected_bead AND c.recorded_at <= known
        ), withdrawal_targets AS (
            SELECT c.claim_id FROM inspected_claims AS c
            UNION
            SELECT e.related_claim_id
            FROM inspected_claims AS c
            JOIN memoriesql.bead_claim_events AS e ON e.claim_id = c.claim_id
            WHERE e.tenant_id = t AND e.workspace_id = w AND e.recorded_at <= known
              AND (e.action = 'supersede' OR (e.action = 'dispute' AND NOT EXISTS (
                    SELECT 1 FROM memoriesql.bead_claim_events AS r
                    WHERE r.tenant_id = t AND r.workspace_id = w AND r.action = 'resolve_dispute'
                      AND r.recorded_at BETWEEN e.recorded_at AND known
                      AND ((r.claim_id = e.claim_id AND r.related_claim_id = e.related_claim_id)
                        OR (r.claim_id = e.related_claim_id AND r.related_claim_id = e.claim_id)))))
            UNION
            SELECT e.claim_id
            FROM inspected_claims AS c
            JOIN memoriesql.bead_claim_events AS e ON e.related_claim_id = c.claim_id
            WHERE e.tenant_id = t AND e.workspace_id = w AND e.recorded_at <= known
              AND e.action = 'dispute' AND NOT EXISTS (
                    SELECT 1 FROM memoriesql.bead_claim_events AS r
                    WHERE r.tenant_id = t AND r.workspace_id = w AND r.action = 'resolve_dispute'
                      AND r.recorded_at BETWEEN e.recorded_at AND known
                      AND ((r.claim_id = e.claim_id AND r.related_claim_id = e.related_claim_id)
                        OR (r.claim_id = e.related_claim_id AND r.related_claim_id = e.claim_id)))
        ), visible_events AS (
            SELECT e.claim_event_id
            FROM withdrawal_targets c JOIN memoriesql.bead_claim_events e ON e.claim_id=c.claim_id
            WHERE e.tenant_id=t AND e.workspace_id=w AND e.action='retract' AND e.recorded_at<=known
            UNION
            SELECT e.claim_event_id
            FROM inspected_claims c JOIN memoriesql.bead_claim_events e
                ON e.claim_id=c.claim_id OR (
                    e.related_claim_id=c.claim_id AND e.action IN ('dispute','resolve_dispute'))
            WHERE e.tenant_id=t AND e.workspace_id=w AND e.recorded_at<=known
        )
        SELECT DISTINCT s.bead_id, s.statement_id, s.access_scope_id,
            evidence_event.access_scope_id AS evidence_scope_id,
            statement_event.source_object_id AS statement_source_id,
            evidence_event.source_object_id AS evidence_source_id
        FROM visible_events AS e
        JOIN memoriesql.semantic_evidence_links AS l
          ON l.tenant_id = t AND l.workspace_id = w
         AND l.owner_kind = 'claim_event' AND l.owner_id = e.claim_event_id
        JOIN memoriesql.bead_semantic_statements AS s
          ON s.tenant_id = l.tenant_id AND s.workspace_id = l.workspace_id
         AND s.statement_id = l.statement_id
        JOIN memoriesql.bead_semantic_statement_evidence AS x
          ON x.tenant_id = l.tenant_id AND x.workspace_id = l.workspace_id
         AND x.statement_id = l.statement_id AND x.evidence_source_unit_id = l.evidence_source_unit_id
        JOIN memoriesql.source_events AS statement_event
          ON statement_event.tenant_id = s.tenant_id AND statement_event.event_id = s.event_id
        JOIN memoriesql.source_events AS evidence_event
          ON evidence_event.tenant_id = x.tenant_id AND evidence_event.event_id = x.evidence_event_id
        -- The event and its evidence commit together. Authorize all links
        -- even at a cutoff between their separately recorded timestamps.
        ORDER BY s.statement_id, s.access_scope_id, statement_source_id, evidence_source_id
    LOOP
        IF NOT memoriesql.current_context_semantic_statement_authorized(
            t, w, dependency.access_scope_id, dependency.statement_id)
        THEN
            RAISE EXCEPTION 'bead_relations_unavailable' USING ERRCODE = '42501';
        END IF;
        PERFORM memoriesql.revisiting_source_authorize(dependency.statement_source_id);
        IF dependency.evidence_source_id <> dependency.statement_source_id THEN
            PERFORM memoriesql.revisiting_source_authorize(dependency.evidence_source_id);
        END IF;
        RETURN QUERY SELECT dependency.bead_id,dependency.access_scope_id,dependency.evidence_scope_id;
    END LOOP;
END;
$$;
REVOKE ALL ON FUNCTION memoriesql.claim_withdrawal_dependencies_v1(uuid,uuid,uuid,timestamptz)
    FROM PUBLIC;

-- Preserve the M0062 signature and privileges for its existing callers.
CREATE OR REPLACE FUNCTION memoriesql.require_claim_withdrawal_evidence_v1(
    t uuid, w uuid, inspected_bead uuid, known timestamptz
) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, memoriesql SET row_security = off AS $$
BEGIN
    PERFORM memoriesql.claim_withdrawal_dependencies_v1(t,w,inspected_bead,known);
END;
$$;

-- An engine copy can be reopened by source receipt as well as by event.
-- A package and all its raw slices share the source and requested_revision (0059).
-- Use the actual immutable part lineage, not the text, time or a UUID guess.
-- A native revision needs a live materialization, not an accepted claim.
-- Capture, sealing, replay, worker transitions and independent sources keep
-- their existing write and repair paths.
CREATE FUNCTION memoriesql.engine_copy_live_v1(
    t uuid, w uuid, requested_source_ref uuid, requested_revision text,
    requested_package_ref uuid, requested_range_ref uuid, requested_capability text
) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, memoriesql SET row_security = off AS $$
DECLARE
    dep record;
    confirmed boolean := false;
    native_revision boolean := coalesce(left(requested_revision,15)='core-memory.v2:',false);
BEGIN
    IF (requested_package_ref IS NULL) = (requested_range_ref IS NULL) THEN RETURN false; END IF;
    IF NOT EXISTS (
        SELECT 1 FROM memoriesql.source_objects s
        WHERE s.tenant_id=t AND s.workspace_id=w AND s.source_object_id=requested_source_ref
          AND s.source_system='core-memory'
    ) THEN RETURN true; END IF;

    FOR dep IN
        SELECT p.declaration#>>'{native,native_id}' AS package_key,
               e.access_scope_id, e.event_id, e.external_event_id, e.source_revision_key
        FROM memoriesql.evidence_packages p
        LEFT JOIN memoriesql.logical_unit_materializations m
          ON m.tenant_id=p.tenant_id AND m.workspace_id=p.workspace_id
         AND m.access_scope_id=p.access_scope_id AND m.package_id=p.package_id
        LEFT JOIN memoriesql.source_events e
          ON e.tenant_id=m.tenant_id AND e.workspace_id=m.workspace_id
         AND e.access_scope_id=m.access_scope_id AND e.event_id=m.event_id
         AND e.source_object_id=p.source_object_id
        WHERE p.tenant_id=t AND p.workspace_id=w AND p.source_object_id=requested_source_ref
          AND p.declaration->>'source_revision_key'=requested_revision
          AND (p.package_id=requested_package_ref OR (requested_range_ref IS NOT NULL AND EXISTS (
              SELECT 1 FROM memoriesql.evidence_package_parts part
              CROSS JOIN LATERAL jsonb_array_elements(part.inventory->'lineage') AS l(slice)
              WHERE part.tenant_id=t AND part.package_id=p.package_id
                AND (l.slice->>'source_range_receipt_id')::uuid=requested_range_ref
          )))
    LOOP
        IF native_revision OR left(dep.package_key,15)='core-memory.v2:'
           OR left(dep.external_event_id,15)='core-memory.v2:'
           OR left(dep.source_revision_key,15)='core-memory.v2:' THEN
            IF dep.event_id IS NULL OR left(dep.external_event_id,15) IS DISTINCT FROM 'core-memory.v2:'
               OR (native_revision AND dep.external_event_id IS DISTINCT FROM requested_revision)
               OR (left(dep.package_key,15)='core-memory.v2:' AND dep.package_key<>dep.external_event_id)
               OR memoriesql.current_context_event_authorized(
                       dep.access_scope_id,dep.event_id,requested_capability,'read') IS NOT TRUE
               OR memoriesql.current_context_scope_time_authorized(
                       dep.access_scope_id,'read',clock_timestamp()) IS NOT TRUE
            THEN RETURN false; END IF;
            confirmed := true;
        END IF;
    END LOOP;
    RETURN confirmed OR NOT native_revision;
END $$;
REVOKE ALL ON FUNCTION memoriesql.engine_copy_live_v1(
    uuid,uuid,uuid,text,uuid,uuid,text
) FROM PUBLIC;

-- The three raw SELECT policies are source-wide after an audited operation.
-- Supplement them with a per-receipt check, including reads of sibling ranges.
-- The only new callable predicate is itself gated by the existing audit and
-- current source permission. Its input cannot nominate a tenant or a source.
CREATE FUNCTION memoriesql.current_context_range_live_v1(
    receipt_ref uuid, capability text
) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, memoriesql SET row_security = off AS $$
DECLARE
    audit_request text;
    r memoriesql.source_range_capture_receipts%ROWTYPE;
BEGIN
    audit_request := CASE capability
        WHEN 'source.raw.read' THEN current_setting('memoriesql.raw_detail_request_id',true)
        WHEN 'source.raw.inspect' THEN current_setting('memoriesql.raw_inspection_request_id',true)
    END;
    IF audit_request IS NULL OR audit_request='' THEN RETURN false; END IF;
    SELECT a.* INTO r
    FROM memoriesql.current_authorization_context() c
    JOIN memoriesql.source_range_capture_receipts a
      ON a.tenant_id=c.tenant_id AND a.workspace_id=c.workspace_id
     AND a.source_range_receipt_id=receipt_ref
    WHERE memoriesql.current_context_source_authorized(
              a.access_scope_id,a.source_object_id,capability,'read')
      AND EXISTS (
          SELECT 1 FROM memoriesql.authorization_audit_events au
          WHERE au.tenant_id=c.tenant_id AND au.workspace_id=c.workspace_id
            AND au.authenticated_principal_id=c.principal_id
            AND au.request_id::text=audit_request AND au.resource_kind='source'
            AND au.resource_id=a.source_object_id AND au.capability_key=capability
            AND au.permission_key='read' AND au.decision='allowed'
            AND au.recorded_at>=transaction_timestamp()
      );
    IF NOT FOUND THEN RETURN false; END IF;
    RETURN memoriesql.engine_copy_live_v1(r.tenant_id,r.workspace_id,r.source_object_id,
                                        r.source_revision_key,NULL,receipt_ref,capability);
END $$;
REVOKE ALL ON FUNCTION memoriesql.current_context_range_live_v1(uuid,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION memoriesql.current_context_range_live_v1(uuid,text)
    TO memoriesql_application, memoriesql_worker;
CREATE POLICY live_range_receipt ON memoriesql.source_range_capture_receipts
    AS RESTRICTIVE FOR SELECT TO memoriesql_application,memoriesql_worker
    USING (memoriesql.current_context_range_live_v1(source_range_receipt_id,'source.raw.inspect'));
CREATE POLICY live_range_detail ON memoriesql.captured_source_ranges
    AS RESTRICTIVE FOR SELECT TO memoriesql_application,memoriesql_worker
    USING (memoriesql.current_context_range_live_v1(source_range_receipt_id,'source.raw.read'));
CREATE POLICY live_range_advance ON memoriesql.source_byte_checkpoint_advances
    AS RESTRICTIVE FOR SELECT TO memoriesql_application,memoriesql_worker
    USING (memoriesql.current_context_range_live_v1(source_range_receipt_id,'source.raw.inspect'));

-- M0013. Check native dependencies after personal and raw authority, before exposing a handle.
CREATE OR REPLACE FUNCTION memoriesql.inspect_captured_source_range(
    requested_source_range_receipt_id uuid,
    request_id uuid,
    diagnostic_context jsonb DEFAULT '{}'::jsonb
)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, memoriesql
AS $$
DECLARE
    context_record memoriesql.authorization_contexts%ROWTYPE;
    workspace_record memoriesql.workspaces%ROWTYPE;
    receipt_record memoriesql.source_range_capture_receipts%ROWTYPE;
BEGIN
    IF request_id IS NULL
       OR jsonb_typeof(diagnostic_context) IS DISTINCT FROM 'object'
       OR pg_catalog.octet_length(diagnostic_context::text) > 8192
       OR diagnostic_context - ARRAY[
            'parser_profile_version', 'diagnostic_code',
            'recognized_record_type', 'failing_field_name', 'json_pointer',
            'byte_offset', 'record_index'
          ] <> '{}'::jsonb THEN
        RETURN NULL;
    END IF;
    IF (
            diagnostic_context ? 'parser_profile_version'
            AND (
                jsonb_typeof(diagnostic_context -> 'parser_profile_version')
                    IS DISTINCT FROM 'string'
                OR length(diagnostic_context ->> 'parser_profile_version')
                    NOT BETWEEN 1 AND 128
            )
       ) OR (
            diagnostic_context ? 'diagnostic_code'
            AND (
                jsonb_typeof(diagnostic_context -> 'diagnostic_code')
                    IS DISTINCT FROM 'string'
                OR diagnostic_context ->> 'diagnostic_code'
                    !~ '^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$'
                OR length(diagnostic_context ->> 'diagnostic_code') > 128
            )
       ) OR (
            diagnostic_context ? 'recognized_record_type'
            AND (
                jsonb_typeof(diagnostic_context -> 'recognized_record_type')
                    IS DISTINCT FROM 'string'
                OR length(diagnostic_context ->> 'recognized_record_type')
                    NOT BETWEEN 1 AND 128
            )
       ) OR (
            diagnostic_context ? 'failing_field_name'
            AND (
                jsonb_typeof(diagnostic_context -> 'failing_field_name')
                    IS DISTINCT FROM 'string'
                OR length(diagnostic_context ->> 'failing_field_name')
                    NOT BETWEEN 1 AND 256
            )
       ) OR (
            diagnostic_context ? 'json_pointer'
            AND (
                jsonb_typeof(diagnostic_context -> 'json_pointer')
                    IS DISTINCT FROM 'string'
                OR length(diagnostic_context ->> 'json_pointer')
                    NOT BETWEEN 1 AND 512
            )
       ) OR (
            diagnostic_context ? 'byte_offset'
            AND (
                jsonb_typeof(diagnostic_context -> 'byte_offset')
                    IS DISTINCT FROM 'number'
                OR diagnostic_context ->> 'byte_offset' !~ '^[0-9]+$'
            )
       ) OR (
            diagnostic_context ? 'record_index'
            AND (
                jsonb_typeof(diagnostic_context -> 'record_index')
                    IS DISTINCT FROM 'number'
                OR diagnostic_context ->> 'record_index' !~ '^[0-9]+$'
            )
       ) THEN
        RETURN NULL;
    END IF;
    SELECT * INTO context_record
    FROM memoriesql.current_authorization_context();
    SELECT * INTO receipt_record
    FROM memoriesql.source_range_capture_receipts AS receipt
    WHERE receipt.tenant_id = context_record.tenant_id
      AND receipt.workspace_id = context_record.workspace_id
      AND receipt.source_range_receipt_id = requested_source_range_receipt_id;
    IF NOT FOUND OR NOT memoriesql.application_authorize_resource(
        'source', receipt_record.source_object_id,
        'source.raw.inspect', 'read', request_id
    ) THEN
        RETURN NULL;
    END IF;
    SELECT * INTO workspace_record
    FROM memoriesql.workspaces AS workspace
    WHERE workspace.tenant_id = context_record.tenant_id
      AND workspace.workspace_id = context_record.workspace_id;
    IF context_record.principal_kind <> 'human'
       OR workspace_record.authority_mode <> 'personal_local'
       OR (
            diagnostic_context ? 'byte_offset'
            AND (
                (diagnostic_context ->> 'byte_offset')::bigint
                    < receipt_record.byte_start
                OR (diagnostic_context ->> 'byte_offset')::bigint
                    >= receipt_record.byte_end_exclusive
            )
       )
       OR (
            diagnostic_context ? 'record_index'
            AND (diagnostic_context ->> 'record_index')::bigint < 0
       ) THEN
        RETURN NULL;
    END IF;
    IF memoriesql.engine_copy_live_v1(
        receipt_record.tenant_id, receipt_record.workspace_id, receipt_record.source_object_id,
        receipt_record.source_revision_key, NULL, receipt_record.source_range_receipt_id,
        'source.raw.inspect'
    ) IS NOT TRUE THEN RETURN NULL; END IF;
    PERFORM pg_catalog.set_config(
        'memoriesql.raw_inspection_request_id', request_id::text, true
    );
    RETURN jsonb_build_object(
        'source_range_receipt_id', receipt_record.source_range_receipt_id,
        'source_object_id', receipt_record.source_object_id,
        'source_revision_key', receipt_record.source_revision_key,
        'file_identity_key', receipt_record.file_identity_key,
        'byte_start', receipt_record.byte_start,
        'byte_end_exclusive', receipt_record.byte_end_exclusive,
        'payload_byte_count', receipt_record.payload_byte_count,
        'payload_sha256', receipt_record.payload_sha256,
        'chunk_count', receipt_record.chunk_count,
        'connector_id', receipt_record.connector_id,
        'observed_connector_version', receipt_record.observed_connector_version,
        'observed_source_format_version',
            receipt_record.observed_source_format_version,
        'parser_profile_version', diagnostic_context ->> 'parser_profile_version',
        'diagnostic_code', diagnostic_context ->> 'diagnostic_code',
        'recognized_record_type', diagnostic_context ->> 'recognized_record_type',
        'failing_field_name', diagnostic_context ->> 'failing_field_name',
        'json_pointer', diagnostic_context ->> 'json_pointer',
        'byte_offset', diagnostic_context -> 'byte_offset',
        'record_index', diagnostic_context -> 'record_index',
        'interpretation_status', receipt_record.interpretation_status,
        'raw_bytes_available', receipt_record.chunk_count > 0
    );
END;
$$;

-- M0013. Check native dependencies after personal and raw authority, before exposing a handle.
CREATE OR REPLACE FUNCTION memoriesql.read_captured_source_range_bytes(
    requested_source_range_receipt_id uuid,
    request_id uuid,
    confirmation text
)
RETURNS SETOF jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, memoriesql
AS $$
DECLARE
    context_record memoriesql.authorization_contexts%ROWTYPE;
    workspace_record memoriesql.workspaces%ROWTYPE;
    receipt_record memoriesql.source_range_capture_receipts%ROWTYPE;
BEGIN
    IF request_id IS NULL
       OR confirmation <> 'confirm_local_raw_disclosure' THEN
        RETURN;
    END IF;
    SELECT * INTO context_record
    FROM memoriesql.current_authorization_context();
    SELECT * INTO receipt_record
    FROM memoriesql.source_range_capture_receipts AS receipt
    WHERE receipt.tenant_id = context_record.tenant_id
      AND receipt.workspace_id = context_record.workspace_id
      AND receipt.source_range_receipt_id = requested_source_range_receipt_id;
    IF NOT FOUND OR NOT memoriesql.application_authorize_resource(
        'source', receipt_record.source_object_id,
        'source.raw.read', 'read', request_id
    ) THEN
        RETURN;
    END IF;
    SELECT * INTO workspace_record
    FROM memoriesql.workspaces AS workspace
    WHERE workspace.tenant_id = context_record.tenant_id
      AND workspace.workspace_id = context_record.workspace_id;
    IF context_record.principal_kind <> 'human'
       OR workspace_record.authority_mode <> 'personal_local' THEN
        RETURN;
    END IF;
    IF memoriesql.engine_copy_live_v1(
        receipt_record.tenant_id, receipt_record.workspace_id, receipt_record.source_object_id,
        receipt_record.source_revision_key, NULL, receipt_record.source_range_receipt_id,
        'source.raw.read'
    ) IS NOT TRUE THEN RETURN; END IF;
    PERFORM pg_catalog.set_config(
        'memoriesql.raw_detail_request_id', request_id::text, true
    );
    RETURN QUERY
    SELECT jsonb_build_object(
        'source_range_receipt_id', chunk.source_range_receipt_id,
        'chunk_ordinal', chunk.chunk_ordinal,
        'byte_start', chunk.byte_start,
        'byte_end_exclusive', chunk.byte_end_exclusive,
        'payload_sha256', chunk.payload_sha256,
        'payload_hex', encode(chunk.payload_bytes, 'hex')
    )
    FROM memoriesql.captured_source_ranges AS chunk
    WHERE chunk.tenant_id = receipt_record.tenant_id
      AND chunk.source_range_receipt_id = receipt_record.source_range_receipt_id
    ORDER BY chunk.chunk_ordinal;
END;
$$;

-- M0059. Inspect, inventory, read and M0025 scoped inspection all pass here.
CREATE OR REPLACE FUNCTION memoriesql.read_evidence_package_v1(request jsonb) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,memoriesql
SET lock_timeout='500ms' AS $$
DECLARE
    started timestamptz:=clock_timestamp(); waited interval:=interval '0'; lock_at timestamptz; c memoriesql.authorization_contexts%ROWTYPE;
    p memoriesql.evidence_packages%ROWTYPE; item memoriesql.evidence_package_parts%ROWTYPE;
    op text:=request->>'operation'; position integer:=0; maximum integer;
    following integer; result jsonb; cursor jsonb; entries jsonb; content text;
    ready boolean;
BEGIN
    IF jsonb_typeof(request) IS DISTINCT FROM 'object' OR pg_column_size(request)>8192 THEN
        RAISE EXCEPTION 'evidence_read_bound' USING ERRCODE='22023';
    END IF;
    IF request->>'contract_version' IS DISTINCT FROM '1' OR op IS NULL OR op NOT IN ('inspect','inventory','read') OR
       octet_length(memoriesql.canonical_semantic_json_text(request))>4096 THEN RAISE EXCEPTION 'invalid_evidence_read' USING ERRCODE='22023'; END IF;
    IF request - (CASE op WHEN 'inspect' THEN ARRAY['contract_version','operation','package_id'] WHEN 'inventory' THEN ARRAY['contract_version','operation','package_id','continuation','limit'] ELSE ARRAY['contract_version','operation','package_id','part_id','continuation','max_characters'] END) <> '{}'::jsonb THEN RAISE EXCEPTION 'invalid_evidence_read' USING ERRCODE='22023'; END IF;
    SELECT * INTO c FROM memoriesql.current_authorization_context();
    SELECT * INTO p FROM memoriesql.evidence_packages WHERE tenant_id=c.tenant_id AND workspace_id=c.workspace_id AND package_id=(request->>'package_id')::uuid;
    lock_at:=clock_timestamp(); PERFORM memoriesql.evidence_package_authorize(p.source_object_id,false); waited:=waited+(clock_timestamp()-lock_at);
    IF memoriesql.engine_copy_live_v1(
        p.tenant_id,p.workspace_id,p.source_object_id,p.declaration->>'source_revision_key',
        p.package_id,NULL,'source.raw.read'
    ) IS NOT TRUE THEN
        RAISE EXCEPTION 'evidence_unavailable' USING ERRCODE='42501';
    END IF;
    IF op='inspect' THEN
        ready:=p.sealed_receipt_id IS NOT NULL AND p.declaration#>>'{qualification,boundary}'='qualified_native_unit' AND p.declaration#>>'{qualification,physical_records}'='complete' AND p.declaration#>>'{qualification,normalized_input}'='complete' AND p.declaration#>>'{qualification,source_completeness}'='producer_attested' AND p.declaration#>'{qualification,unresolved_coverage}'='[]'::jsonb;
        result:=jsonb_build_object('package_id',p.package_id,'declaration',p.declaration,'producer_principal_id',p.producer_principal_id,'appended_parts',p.part_count,'appended_characters',p.character_count,'appended_utf8_bytes',p.utf8_byte_count,'sealed',p.sealed_receipt_id IS NOT NULL,'inventory_sha256',p.inventory_hash,'readiness',CASE WHEN ready THEN 'ready_producer_attested' WHEN p.declaration#>>'{qualification,boundary}'='unresolved' OR p.declaration#>>'{qualification,physical_records}'='pending_tail' OR p.sealed_receipt_id IS NOT NULL THEN 'pending_source_qualification' ELSE 'assembling' END,'independently_proven_source_complete',false,'currently_authorized',true);
    ELSE
        IF p.sealed_receipt_id IS NULL THEN RAISE EXCEPTION 'evidence_package_not_sealed' USING ERRCODE='55000'; END IF;
        cursor:=request->'continuation';
        IF cursor IS NOT NULL AND cursor<>'null'::jsonb THEN
            IF jsonb_typeof(cursor)<>'object' OR (SELECT count(*) FROM jsonb_object_keys(cursor))<>4 OR
               cursor-ARRAY['package_id','inventory_sha256','part_id','position']<>'{}'::jsonb OR
               cursor->>'package_id' IS DISTINCT FROM p.package_id::text OR cursor->>'inventory_sha256' IS DISTINCT FROM p.inventory_hash OR
               cursor->>'part_id' IS DISTINCT FROM request->>'part_id' OR
               COALESCE((cursor->>'position')::integer,-1)<0 THEN
                RAISE EXCEPTION 'invalid_evidence_continuation' USING ERRCODE='22023';
            END IF;
            position:=(cursor->>'position')::integer;
        END IF;
        IF op='inventory' THEN
            maximum:=(request->>'limit')::integer;
            IF maximum IS NULL OR maximum NOT BETWEEN 1 AND 4 OR position>=p.part_count THEN RAISE EXCEPTION 'invalid_evidence_continuation' USING ERRCODE='22023'; END IF;
            SELECT jsonb_agg(inventory ORDER BY ordinal) INTO entries FROM (
                SELECT inventory,ordinal FROM memoriesql.evidence_package_parts WHERE tenant_id=c.tenant_id AND package_id=p.package_id AND ordinal>=position ORDER BY ordinal LIMIT maximum
            ) bounded;
            following:=LEAST(position+maximum,p.part_count);
            result:=jsonb_build_object('package_id',p.package_id,'inventory_sha256',p.inventory_hash,'entries',entries,'terminal',following=p.part_count,'continuation',CASE WHEN following=p.part_count THEN NULL ELSE jsonb_build_object('package_id',p.package_id,'inventory_sha256',p.inventory_hash,'part_id',NULL,'position',following) END);
        ELSE
            maximum:=(request->>'max_characters')::integer;
            SELECT * INTO item FROM memoriesql.evidence_package_parts WHERE tenant_id=c.tenant_id AND package_id=p.package_id AND part_id=(request->>'part_id')::uuid;
            IF item.part_id IS NULL THEN RAISE EXCEPTION 'evidence_unavailable' USING ERRCODE='42501'; END IF;
            IF maximum IS NULL OR maximum NOT BETWEEN 1 AND 1024 OR position>=(item.inventory->>'characters')::integer THEN RAISE EXCEPTION 'invalid_evidence_continuation' USING ERRCODE='22023'; END IF;
            content:=substring(item.content FROM position+1 FOR maximum);
            following:=position+char_length(content);
            result:=jsonb_build_object('package_id',p.package_id,'inventory_sha256',p.inventory_hash,'part_id',item.part_id,'part_sha256',item.inventory->>'content_sha256','character_start',position,'character_end_exclusive',following,'content',content,'content_sha256',encode(sha256(convert_to(content,'UTF8')),'hex'),'utf8_bytes',octet_length(content),'terminal',following=(item.inventory->>'characters')::integer,'continuation',CASE WHEN following=(item.inventory->>'characters')::integer THEN NULL ELSE jsonb_build_object('package_id',p.package_id,'inventory_sha256',p.inventory_hash,'part_id',item.part_id,'position',following) END);
        END IF;
    END IF;
    lock_at:=clock_timestamp(); PERFORM memoriesql.evidence_package_authorize(p.source_object_id,false); waited:=waited+(clock_timestamp()-lock_at);
    IF octet_length(memoriesql.canonical_semantic_json_text(result))>65536 THEN RAISE EXCEPTION 'evidence_response_bound' USING ERRCODE='22023'; END IF;
    IF clock_timestamp()-started-waited>interval '2 seconds' THEN RAISE EXCEPTION 'evidence_work_timeout' USING ERRCODE='57014'; END IF;
    RETURN result;
END; $$;

-- M0017. Guard only the external progress read, never the materialization writer.
CREATE OR REPLACE FUNCTION memoriesql.inspect_logical_event_v1(request jsonb) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,memoriesql SET lock_timeout='500ms' AS $$
DECLARE c memoriesql.authorization_contexts%ROWTYPE; source_id uuid; result jsonb;
BEGIN
    IF current_setting('transaction_isolation') IS DISTINCT FROM 'read committed' THEN
        RAISE EXCEPTION 'materialization_requires_read_committed' USING ERRCODE='25000';
    END IF;
    IF jsonb_typeof(request) IS DISTINCT FROM 'object' OR octet_length(request::text)>1024 OR request-ARRAY['contract_version','event_id']<>'{}'::jsonb OR request->'contract_version' IS DISTINCT FROM '1'::jsonb THEN RAISE EXCEPTION 'invalid_materialization_contract' USING ERRCODE='22023'; END IF;
    SELECT * INTO c FROM memoriesql.current_authorization_context();
    SELECT source_object_id INTO source_id FROM memoriesql.source_events WHERE tenant_id=c.tenant_id AND workspace_id=c.workspace_id AND event_id=(request->>'event_id')::uuid AND materialization_version=1;
    PERFORM memoriesql.evidence_package_authorize(source_id,false);
    IF EXISTS (
        SELECT 1 FROM memoriesql.source_events e
        WHERE e.tenant_id=c.tenant_id AND e.workspace_id=c.workspace_id
          AND e.event_id=(request->>'event_id')::uuid AND e.source_object_id=source_id
          AND e.source_system='core-memory'
          AND (left(e.external_event_id,15)='core-memory.v2:'
               OR left(e.source_revision_key,15)='core-memory.v2:')
          AND (memoriesql.current_context_event_authorized(
                    e.access_scope_id,e.event_id,'source.raw.read','read') IS NOT TRUE
               OR memoriesql.current_context_scope_time_authorized(
                    e.access_scope_id,'read',clock_timestamp()) IS NOT TRUE)
    ) THEN RAISE EXCEPTION 'evidence_unavailable' USING ERRCODE='42501'; END IF;
    result:=memoriesql.logical_event_progress_v1(c.tenant_id,(request->>'event_id')::uuid);
    RETURN result;
END; $$;

-- Complete-input readers and the transcript window also return copied bytes.
CREATE OR REPLACE FUNCTION memoriesql.read_complete_evidence_v2(request jsonb) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,memoriesql SET lock_timeout='500ms' AS $$
DECLARE c memoriesql.authorization_contexts%ROWTYPE; p memoriesql.evidence_packages%ROWTYPE;
    result jsonb; items jsonb; n integer:=(request->>'next_ordinal')::integer; lim integer:=(request->>'limit')::integer;
BEGIN
    IF current_setting('transaction_isolation') IS DISTINCT FROM 'read committed' THEN RAISE EXCEPTION 'complete_input_requires_read_committed' USING ERRCODE='25000'; END IF;
    IF request->>'contract_version' IS DISTINCT FROM '2' OR n IS NULL OR n NOT BETWEEN 0 AND 255 OR lim IS NULL OR lim NOT BETWEEN 1 AND 8 OR
       request-ARRAY['contract_version','package_id','inventory_sha256','next_ordinal','limit']<>'{}'::jsonb OR octet_length(request::text)>2048 THEN
        RAISE EXCEPTION 'invalid_complete_evidence_read' USING ERRCODE='22023'; END IF;
    SELECT * INTO c FROM memoriesql.current_authorization_context();
    SELECT * INTO p FROM memoriesql.evidence_packages WHERE tenant_id=c.tenant_id AND workspace_id=c.workspace_id AND package_id=(request->>'package_id')::uuid;
    PERFORM memoriesql.evidence_package_authorize(p.source_object_id,false);
    IF p.sealed_receipt_id IS NULL OR p.inventory_hash IS DISTINCT FROM request->>'inventory_sha256' OR n>=p.part_count THEN
        RAISE EXCEPTION 'complete_evidence_pin_unavailable' USING ERRCODE='55000'; END IF;
    IF memoriesql.engine_copy_live_v1(
        p.tenant_id,p.workspace_id,p.source_object_id,p.declaration->>'source_revision_key',
        p.package_id,NULL,'source.raw.read'
    ) IS NOT TRUE THEN
        RAISE EXCEPTION 'evidence_unavailable' USING ERRCODE='42501';
    END IF;
    SELECT jsonb_agg(jsonb_build_object('inventory',inventory,'content',content) ORDER BY ordinal) INTO items
    FROM (SELECT ordinal,inventory,content FROM memoriesql.evidence_package_parts WHERE tenant_id=c.tenant_id AND package_id=p.package_id AND ordinal>=n ORDER BY ordinal LIMIT lim) bounded;
    result:=jsonb_build_object('contract_version',2,'package_id',p.package_id,'inventory_sha256',p.inventory_hash,'parts',items,'next_ordinal',CASE WHEN n+jsonb_array_length(items)<p.part_count THEN n+jsonb_array_length(items) END);
    IF octet_length(result::text)>4194304 THEN RAISE EXCEPTION 'complete_evidence_response_bound' USING ERRCODE='54000'; END IF;
    PERFORM memoriesql.evidence_package_authorize(p.source_object_id,false);
    RETURN result;
END; $$;

CREATE OR REPLACE FUNCTION memoriesql.read_transcript_fold_window(
    requested_source_object_id uuid,
    requested_source_revision_key text,
    requested_file_identity_key text,
    requested_byte_start bigint,
    requested_max_bytes integer,
    request_id uuid,
    confirmation text
)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, memoriesql
AS $$
DECLARE
    context_record memoriesql.authorization_contexts%ROWTYPE;
    workspace_record memoriesql.workspaces%ROWTYPE;
    range_record memoriesql.source_range_capture_receipts%ROWTYPE;
    durable_end bigint;
    window_end bigint;
    expected_offset bigint;
    receipt_payload bytea;
    slice_payload bytea;
    slice_start bigint;
    slice_end bigint;
    response_payload bytea := ''::bytea;
    response_ranges jsonb := '[]'::jsonb;
    response_file_identity jsonb;
    response_connector_id text;
    response_connector_version text;
    response_source_format text;
    response_captured_at timestamp with time zone;
BEGIN
    IF requested_source_object_id IS NULL
       OR btrim(requested_source_revision_key) = ''
       OR length(requested_source_revision_key) > 512
       OR btrim(requested_file_identity_key) = ''
       OR length(requested_file_identity_key) > 256
       OR requested_byte_start < 0
       OR requested_max_bytes NOT BETWEEN 1 AND 67108864
       OR request_id IS NULL
       OR confirmation <> 'confirm_local_transcript_fold' THEN
        RETURN NULL;
    END IF;

    SELECT * INTO context_record
    FROM memoriesql.current_authorization_context();
    IF NOT FOUND
       OR NOT memoriesql.application_authorize_resource(
            'source', requested_source_object_id,
            'source.raw.inspect', 'read', request_id
       )
       OR NOT memoriesql.application_authorize_resource(
            'source', requested_source_object_id,
            'source.raw.read', 'read', request_id
       ) THEN
        RETURN NULL;
    END IF;
    SELECT * INTO workspace_record
    FROM memoriesql.workspaces AS workspace
    WHERE workspace.tenant_id = context_record.tenant_id
      AND workspace.workspace_id = context_record.workspace_id;
    IF context_record.principal_kind <> 'human'
       OR workspace_record.authority_mode <> 'personal_local' THEN
        RETURN NULL;
    END IF;
    PERFORM pg_catalog.set_config(
        'memoriesql.raw_inspection_request_id', request_id::text, true
    );
    PERFORM pg_catalog.set_config(
        'memoriesql.raw_detail_request_id', request_id::text, true
    );

    -- Engine ranges use a virtual file per event. Validate the whole
    -- requested revision before returning any byte, size or completion fact.
    IF EXISTS (
        SELECT FROM memoriesql.source_objects s
        WHERE s.tenant_id=context_record.tenant_id AND s.workspace_id=context_record.workspace_id
          AND s.source_object_id=requested_source_object_id AND s.source_system='core-memory'
    ) AND EXISTS (
        SELECT FROM memoriesql.source_range_capture_receipts x
        WHERE x.tenant_id=context_record.tenant_id AND x.workspace_id=context_record.workspace_id
          AND x.source_object_id=requested_source_object_id
          AND x.source_revision_key=requested_source_revision_key
          AND x.file_identity_key=requested_file_identity_key
          AND memoriesql.engine_copy_live_v1(
            x.tenant_id,x.workspace_id,x.source_object_id,x.source_revision_key,
            NULL,x.source_range_receipt_id,'source.raw.read'
          ) IS NOT TRUE
    ) THEN RETURN NULL; END IF;
    SELECT max(receipt.byte_end_exclusive) INTO durable_end
    FROM memoriesql.source_range_capture_receipts AS receipt
    WHERE receipt.tenant_id = context_record.tenant_id
      AND receipt.workspace_id = context_record.workspace_id
      AND receipt.source_object_id = requested_source_object_id
      AND receipt.source_revision_key = requested_source_revision_key
      AND receipt.file_identity_key = requested_file_identity_key;
    durable_end := COALESCE(durable_end, 0);
    IF requested_byte_start > durable_end THEN
        RAISE EXCEPTION 'transcript_fold_source_gap' USING ERRCODE = '40001';
    END IF;
    IF requested_byte_start = durable_end THEN
        RETURN jsonb_build_object(
            'status', 'end_of_durable_ranges',
            'source_object_id', requested_source_object_id,
            'source_revision_key', requested_source_revision_key,
            'file_identity', NULL,
            'file_identity_key', requested_file_identity_key,
            'connector_id', NULL,
            'observed_connector_version', NULL,
            'observed_source_format_version', NULL,
            'byte_start', requested_byte_start,
            'byte_end_exclusive', requested_byte_start,
            'durable_end_offset', durable_end,
            'payload_hex', '',
            'payload_sha256', encode(pg_catalog.sha256(''::bytea), 'hex'),
            'ranges', '[]'::jsonb,
            'first_captured_at', NULL
        );
    END IF;

    window_end := LEAST(durable_end, requested_byte_start + requested_max_bytes);
    expected_offset := requested_byte_start;
    FOR range_record IN
        SELECT receipt.*
        FROM memoriesql.source_range_capture_receipts AS receipt
        WHERE receipt.tenant_id = context_record.tenant_id
          AND receipt.workspace_id = context_record.workspace_id
          AND receipt.source_object_id = requested_source_object_id
          AND receipt.source_revision_key = requested_source_revision_key
          AND receipt.file_identity_key = requested_file_identity_key
          AND receipt.byte_start < window_end
          AND receipt.byte_end_exclusive > requested_byte_start
        ORDER BY receipt.byte_start, receipt.byte_end_exclusive
    LOOP
        slice_start := GREATEST(range_record.byte_start, requested_byte_start);
        slice_end := LEAST(range_record.byte_end_exclusive, window_end);
        IF slice_start <> expected_offset THEN
            RAISE EXCEPTION 'transcript_fold_source_gap' USING ERRCODE = '40001';
        END IF;
        IF response_file_identity IS NULL THEN
            response_file_identity := range_record.file_identity;
            response_connector_id := range_record.connector_id;
            response_connector_version := range_record.observed_connector_version;
            response_source_format := range_record.observed_source_format_version;
            response_captured_at := range_record.captured_at;
        ELSIF response_file_identity IS DISTINCT FROM range_record.file_identity
           OR response_connector_id IS DISTINCT FROM range_record.connector_id
           OR response_connector_version IS DISTINCT FROM
                range_record.observed_connector_version
           OR response_source_format IS DISTINCT FROM
                range_record.observed_source_format_version THEN
            RAISE EXCEPTION 'transcript_fold_source_profile_drift'
                USING ERRCODE = '40001';
        END IF;
        SELECT decode(
            string_agg(encode(chunk.payload_bytes, 'hex'), ''
                ORDER BY chunk.chunk_ordinal),
            'hex'
        ) INTO receipt_payload
        FROM memoriesql.captured_source_ranges AS chunk
        WHERE chunk.tenant_id = range_record.tenant_id
          AND chunk.source_range_receipt_id =
              range_record.source_range_receipt_id;
        IF receipt_payload IS NULL
           OR octet_length(receipt_payload) <> range_record.payload_byte_count
           OR encode(pg_catalog.sha256(receipt_payload), 'hex')
                IS DISTINCT FROM range_record.payload_sha256 THEN
            RAISE EXCEPTION 'transcript_fold_source_integrity'
                USING ERRCODE = '55000';
        END IF;
        slice_payload := substring(
            receipt_payload
            FROM (slice_start - range_record.byte_start + 1)::integer
            FOR (slice_end - slice_start)::integer
        );
        response_payload := response_payload || slice_payload;
        response_ranges := response_ranges || jsonb_build_array(
            jsonb_build_object(
                'source_range_receipt_id', range_record.source_range_receipt_id,
                'receipt_byte_start', range_record.byte_start,
                'receipt_byte_end_exclusive', range_record.byte_end_exclusive,
                'receipt_payload_sha256', range_record.payload_sha256,
                'byte_start', slice_start,
                'byte_end_exclusive', slice_end,
                'source_bytes_sha256',
                    encode(pg_catalog.sha256(slice_payload), 'hex')
            )
        );
        expected_offset := slice_end;
        EXIT WHEN expected_offset = window_end;
    END LOOP;
    IF expected_offset <> window_end
       OR octet_length(response_payload) <> window_end - requested_byte_start THEN
        RAISE EXCEPTION 'transcript_fold_source_gap' USING ERRCODE = '40001';
    END IF;
    RETURN jsonb_build_object(
        'status', 'data',
        'source_object_id', requested_source_object_id,
        'source_revision_key', requested_source_revision_key,
        'file_identity', response_file_identity,
        'file_identity_key', requested_file_identity_key,
        'connector_id', response_connector_id,
        'observed_connector_version', response_connector_version,
        'observed_source_format_version', response_source_format,
        'byte_start', requested_byte_start,
        'byte_end_exclusive', window_end,
        'durable_end_offset', durable_end,
        'payload_hex', encode(response_payload, 'hex'),
        'payload_sha256', encode(pg_catalog.sha256(response_payload), 'hex'),
        'ranges', response_ranges,
        'first_captured_at', response_captured_at
    );
END;
$$;
-- M0027 freezes a candidate's claim state but not the evidence of its later
-- lifecycle events. M0063 already covers withdrawals and the candidate's
-- original statements. For new reads only, check the additional native
-- evidence that could supply a supersession, dispute or resolution.
CREATE FUNCTION memoriesql.worker_engine_candidate_state_v1(t uuid, job uuid)
RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, memoriesql SET row_security = off AS $$
DECLARE
    w uuid;
    packet jsonb;
    activated_through timestamptz;
    checked timestamptz;
    dependency record;
BEGIN
    -- The same conservative upper bound as M0063. A later change to the
    -- live graph does not retroactively enter this frozen prompt.
    SELECT q.workspace_id, x.relation_candidates, r.completed_at
      INTO w, packet, activated_through
    FROM memoriesql.complete_input_executions x
    JOIN memoriesql.semantic_tasks q
      ON q.tenant_id=x.tenant_id AND q.task_id=x.execution_task_id
    JOIN memoriesql.idempotency_receipts r
      ON r.tenant_id=x.tenant_id AND r.idempotency_receipt_id=x.activation_receipt_id
     AND r.workspace_id=q.workspace_id AND r.status='succeeded'
    WHERE x.tenant_id=t AND x.execution_task_id=job AND x.execution_contract_revision=6;
    IF packet IS NULL OR activated_through IS NULL THEN RETURN false; END IF;

    FOR dependency IN
        WITH pinned AS (
            SELECT p.claim_id, p.state_at_activation
            FROM jsonb_array_elements(packet) AS c(item)
            CROSS JOIN LATERAL jsonb_to_recordset(c.item->'claims')
              AS p(claim_id uuid, state_at_activation text)
        ), affecting AS (
            SELECT DISTINCT e.claim_event_id,
                   CASE WHEN e.claim_id=p.claim_id THEN e.related_claim_id ELSE e.claim_id END AS peer
            FROM pinned p JOIN memoriesql.bead_claim_events e
              ON e.tenant_id=t AND e.workspace_id=w AND e.recorded_at<=activated_through
             AND ((p.state_at_activation='superseded' AND e.action='supersede'
                      AND e.claim_id=p.claim_id)
               OR ((e.claim_id=p.claim_id OR e.related_claim_id=p.claim_id)
                   AND ((p.state_at_activation='disputed' AND e.action='dispute')
                     OR (p.state_at_activation='current' AND e.action='resolve_dispute'))))
        ), links AS (
            SELECT l.statement_id, l.evidence_source_unit_id
            FROM affecting a
            JOIN memoriesql.semantic_evidence_links l
              ON l.tenant_id=t AND l.workspace_id=w AND l.owner_kind='claim_event'
             AND l.owner_id=a.claim_event_id
            UNION
            -- A governed event can name the other claim without supplying
            -- separate evidence links. Its own statement support still matters.
            SELECT cs.statement_id, sx.evidence_source_unit_id
            FROM affecting a
            JOIN memoriesql.bead_claim_statements cs
              ON cs.tenant_id=t AND cs.workspace_id=w AND cs.claim_id=a.peer
            JOIN memoriesql.bead_semantic_statement_evidence sx
              ON sx.tenant_id=t AND sx.workspace_id=w AND sx.statement_id=cs.statement_id
        )
        SELECT DISTINCT l.statement_id, l.evidence_source_unit_id, x.evidence_content_hash,
               s.access_scope_id AS statement_scope, s.event_id AS statement_event,
               x.access_scope_id AS evidence_scope, x.evidence_event_id AS evidence_event,
               se.source_object_id AS statement_source, ee.source_object_id AS evidence_source
        FROM links l
        JOIN memoriesql.bead_semantic_statements s
          ON s.tenant_id=t AND s.workspace_id=w AND s.statement_id=l.statement_id
        JOIN memoriesql.bead_semantic_statement_evidence x
          ON x.tenant_id=t AND x.workspace_id=w AND x.statement_id=l.statement_id
         AND x.evidence_source_unit_id=l.evidence_source_unit_id
        JOIN memoriesql.source_events se ON se.tenant_id=t AND se.event_id=s.event_id
        JOIN memoriesql.source_events ee ON ee.tenant_id=t AND ee.event_id=x.evidence_event_id
        WHERE (se.source_system='core-memory' AND (left(se.external_event_id,15)='core-memory.v2:'
               OR left(se.source_revision_key,15)='core-memory.v2:'))
           OR (ee.source_system='core-memory' AND (left(ee.external_event_id,15)='core-memory.v2:'
               OR left(ee.source_revision_key,15)='core-memory.v2:'))
        ORDER BY l.statement_id, l.evidence_source_unit_id
    LOOP
        -- Verify the actual linked statement and unit, and the worker and
        -- task origin's current authority, as for M0063 withdrawal evidence.
        PERFORM memoriesql.revisiting_source_authorize(dependency.statement_source);
        IF dependency.evidence_source <> dependency.statement_source THEN
            PERFORM memoriesql.revisiting_source_authorize(dependency.evidence_source);
        END IF;
        checked := clock_timestamp();
        IF (memoriesql.lifecycle_evidence_authorized(t,w,jsonb_build_object(
                'statement_id',dependency.statement_id,
                'source_unit_id',dependency.evidence_source_unit_id,
                'content_hash',dependency.evidence_content_hash))
            AND memoriesql.relation_assessment_origin_event_authorized(
                t,job,dependency.statement_scope,dependency.statement_event,'memory.maintain',checked)
            AND memoriesql.relation_assessment_origin_event_authorized(
                t,job,dependency.evidence_scope,dependency.evidence_event,'memory.maintain',checked)
            AND memoriesql.relation_assessment_origin_source_authorized(
                t,job,dependency.statement_source,checked)
            AND memoriesql.relation_assessment_origin_source_authorized(
                t,job,dependency.evidence_source,checked)) IS NOT TRUE
        THEN RETURN false; END IF;
    END LOOP;
    RETURN true;
EXCEPTION WHEN insufficient_privilege OR object_not_in_prerequisite_state THEN RETURN false;
END $$;
REVOKE ALL ON FUNCTION memoriesql.worker_engine_candidate_state_v1(uuid,uuid)
    FROM PUBLIC, memoriesql_application, memoriesql_worker;

-- Native liveness is a prerequisite of new worker reads and dispatch.
-- Preserve the existing authorizations on post-contact attestations, usage,
-- outcome settlement and replay. Those operations never grant a new read.
-- Check the bound target and this attempt's actual prior deliveries. The
-- optional context inventory alone does not make a neighbour a dependency.
CREATE FUNCTION memoriesql.worker_engine_packages_live_v1(
    t uuid, job uuid, active_attempt uuid, selected uuid
) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, memoriesql SET row_security = off AS $$
DECLARE
    required_package uuid;
    item record;
BEGIN
    IF selected IS NULL THEN
        SELECT b.package_id INTO required_package
        FROM memoriesql.complete_input_executions x
        JOIN memoriesql.logical_unit_materializations b
          ON b.tenant_id=x.tenant_id AND b.task_id=x.binding_task_id
        WHERE x.tenant_id=t AND x.execution_task_id=job;
        IF NOT FOUND THEN RETURN false; END IF;
    ELSE
        -- Only called after source_revisiting_authorize checked this exact pin.
        required_package := selected;
    END IF;
    FOR item IN
        WITH packages AS (
            SELECT required_package AS id
            UNION
            -- Delivery v1 is target-only. M0023 also requires v2 receipts
            -- for every non-target package used by a v3 classification.
            SELECT (d.selection->>'package_id')::uuid
            FROM memoriesql.complete_input_dispatch_receipts d
            JOIN memoriesql.model_provider_request_intents i USING (tenant_id,request_id)
            WHERE selected IS NULL AND i.tenant_id=t AND i.task_id=job
              AND i.attempt_id=active_attempt AND d.delivery_version=2
        )
        SELECT p.workspace_id, p.source_object_id, p.package_id,
               p.declaration->>'source_revision_key' AS revision
        FROM packages q LEFT JOIN memoriesql.evidence_packages p
          ON p.tenant_id=t AND p.package_id=q.id
        ORDER BY q.id
    LOOP
        IF item.package_id IS NULL OR memoriesql.engine_copy_live_v1(
            t,item.workspace_id,item.source_object_id,item.revision,
            item.package_id,NULL,'source.raw.read'
        ) IS NOT TRUE THEN RETURN false; END IF;
    END LOOP;
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION memoriesql.worker_engine_packages_live_v1(uuid,uuid,uuid,uuid)
    FROM PUBLIC, memoriesql_application, memoriesql_worker;

-- M0058. Only the intent recorder supplies a request ID. The recorder
-- still compares the complete prior row and rejects collisions. A replay
-- cannot authorize a delivery, a new request, or a different attempt.
CREATE FUNCTION memoriesql.reauthorize_worker_use_v1(
    requested_tenant_id uuid,
    requested_task_id uuid,
    requested_attempt_id uuid,
    requested_lease_generation bigint,
    requested_worker_id text,
    requested_worker_instance_id text,
    requested_phase text,
    requested_at timestamp with time zone,
    prior_request uuid
)
RETURNS text
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, memoriesql
AS $$
DECLARE
    context_record memoriesql.authorization_contexts%ROWTYPE;
    task_record memoriesql.semantic_tasks%ROWTYPE;
    source_revision integer;
    database_now timestamp with time zone := pg_catalog.clock_timestamp();
BEGIN
    SELECT * INTO context_record
    FROM memoriesql.current_authorization_context();
    IF NOT FOUND
       OR context_record.principal_kind <> 'service'
       OR context_record.expires_at <= database_now
       OR requested_phase IS NULL OR requested_at IS NULL
       OR requested_phase NOT IN ('hydrate', 'outcome')
       OR requested_at < database_now - interval '5 minutes'
       OR requested_at > database_now + interval '5 minutes' THEN
        RETURN 'invalid_phase';
    END IF;
    SELECT task.* INTO task_record
    FROM memoriesql.semantic_tasks AS task
    JOIN memoriesql.semantic_task_attempts AS attempt
      ON attempt.tenant_id = task.tenant_id
     AND attempt.task_id = task.task_id
     AND attempt.attempt_id = requested_attempt_id
     AND attempt.lease_generation = requested_lease_generation
     AND attempt.claimant_principal_id = context_record.principal_id
     AND attempt.worker_id = requested_worker_id
     AND attempt.worker_instance_id = requested_worker_instance_id
     AND attempt.status IN ('claimed', 'running')
    WHERE task.tenant_id = requested_tenant_id
      AND task.task_id = requested_task_id
      AND task.status = 'running'
      AND task.lease_generation = requested_lease_generation
      AND task.lease_owner = requested_worker_id
      AND task.worker_instance_id = requested_worker_instance_id
      AND task.lease_expires_at > database_now
      AND attempt.deadline_at > database_now
      AND (
          requested_phase = 'outcome'
          OR task.cancel_requested_at IS NULL
      )
      AND memoriesql.current_context_semantic_task_authorized(
          task.task_id, 'memory.maintain', 'read'
      );
    IF NOT FOUND THEN
        RETURN 'stale_fence';
    END IF;
    IF NOT memoriesql.current_context_scope_time_authorized(
        task_record.access_scope_id, 'read', database_now
    ) THEN
        RETURN 'stale_fence';
    END IF;
    IF NOT memoriesql.semantic_task_origin_authorized(
        requested_tenant_id, requested_task_id, database_now
    ) THEN
        RETURN 'policy_paused';
    END IF;
    IF task_record.evidence_manifest_id IS DISTINCT FROM
           task_record.input_payload #>> '{evidence_manifest,manifest_id}'
       OR task_record.evidence_manifest_hash IS DISTINCT FROM encode(
           pg_catalog.sha256(
               pg_catalog.convert_to(
                   (task_record.input_payload -> 'evidence_manifest')::text,
                   'UTF8'
               )
           ),
           'hex'
       ) THEN
        RETURN 'stale_evidence';
    END IF;

    IF task_record.target_kind = 'source_object' THEN
        SELECT source.schema_version INTO source_revision
        FROM memoriesql.source_objects AS source
        JOIN memoriesql.protected_resources AS resource
          ON resource.tenant_id = source.tenant_id
         AND resource.workspace_id = source.workspace_id
         AND resource.access_scope_id = source.access_scope_id
         AND resource.resource_kind = 'source'
         AND resource.resource_id = source.source_object_id
         AND resource.status = 'active'
        WHERE source.tenant_id = task_record.tenant_id
          AND source.workspace_id = task_record.workspace_id
          AND source.access_scope_id = task_record.access_scope_id
          AND source.source_object_id::text = task_record.target_reference;
        IF NOT FOUND THEN
            RETURN 'evidence_unavailable';
        END IF;
        IF task_record.expected_target_revision > 0
           AND source_revision <> task_record.expected_target_revision THEN
            RETURN 'stale_evidence';
        END IF;
    END IF;
    IF task_record.task_kind='memory.semantic.author-complete-unit' AND task_record.contract_revision IN (2,3,4,5,6,7,8) THEN
        BEGIN
            PERFORM memoriesql.complete_input_authorize(requested_tenant_id,
                (task_record.input_payload#>>'{payload,binding_task_id}')::uuid,
                (task_record.input_payload#>>'{payload,dispatch_policy_id}')::uuid);
        EXCEPTION WHEN insufficient_privilege THEN RETURN 'policy_paused';
                  WHEN object_not_in_prerequisite_state THEN RETURN 'stale_evidence';
        END;
        IF task_record.contract_revision IN (3,4,5,6,7) THEN
            BEGIN PERFORM memoriesql.source_revisiting_authorize(requested_tenant_id,requested_task_id);
            EXCEPTION WHEN insufficient_privilege THEN RETURN 'policy_paused';
                      WHEN object_not_in_prerequisite_state THEN RETURN 'stale_evidence'; END;
        END IF;
        -- Pinned relation candidates stay under the worker's current maintain authority.
        IF task_record.contract_revision=6 THEN
            BEGIN PERFORM memoriesql.relation_candidates_authorize(requested_tenant_id,requested_task_id);
            EXCEPTION WHEN insufficient_privilege THEN RETURN 'policy_paused'; END;
        END IF;
        IF requested_phase='hydrate' AND NOT EXISTS (
            SELECT FROM memoriesql.model_provider_request_intents i
            WHERE i.request_id=prior_request AND i.tenant_id=requested_tenant_id
              AND i.task_id=requested_task_id AND i.attempt_id=requested_attempt_id
        ) THEN
            IF task_record.contract_revision=6 AND memoriesql.worker_engine_candidate_state_v1(
                requested_tenant_id,requested_task_id
            ) IS NOT TRUE THEN RETURN 'policy_paused'; END IF;
            IF memoriesql.worker_engine_packages_live_v1(
                requested_tenant_id,requested_task_id,requested_attempt_id,NULL
            ) IS NOT TRUE THEN RETURN 'policy_paused'; END IF;
        END IF;
        -- Recheck the attempt after the authority fence wait, including expiry.
        IF NOT EXISTS(SELECT 1 FROM memoriesql.semantic_tasks q JOIN memoriesql.semantic_task_attempts a USING(tenant_id,task_id)
           WHERE q.tenant_id=requested_tenant_id AND q.task_id=requested_task_id AND a.attempt_id=requested_attempt_id
           AND q.lease_generation=requested_lease_generation AND a.lease_generation=requested_lease_generation
           AND q.status='running' AND a.status IN ('claimed','running') AND q.lease_expires_at>clock_timestamp()
           AND a.deadline_at>clock_timestamp() AND (requested_phase='outcome' OR q.cancel_requested_at IS NULL)) THEN RETURN 'stale_fence'; END IF;
    END IF;
    -- A relation task stays under its origin's and the worker's authority over every
    -- pinned bead, statement and evidence source, and its attestor policy stays active.
    IF task_record.task_kind='memory.semantic.assess-relations' AND task_record.contract_revision IN (1,2) THEN
        BEGIN PERFORM memoriesql.relation_assessment_pins_authorize(requested_tenant_id,requested_task_id);
        EXCEPTION WHEN insufficient_privilege THEN RETURN 'policy_paused';
                  WHEN object_not_in_prerequisite_state THEN RETURN 'stale_evidence'; END;
        IF NOT EXISTS(SELECT 1 FROM memoriesql.semantic_tasks q JOIN memoriesql.semantic_task_attempts a USING(tenant_id,task_id)
           WHERE q.tenant_id=requested_tenant_id AND q.task_id=requested_task_id AND a.attempt_id=requested_attempt_id
           AND q.lease_generation=requested_lease_generation AND a.lease_generation=requested_lease_generation
           AND q.status='running' AND a.status IN ('claimed','running') AND q.lease_expires_at>clock_timestamp()
           AND a.deadline_at>clock_timestamp() AND (requested_phase='outcome' OR q.cancel_requested_at IS NULL)) THEN RETURN 'stale_fence'; END IF;
    END IF;
    RETURN 'authorized';
END;
$$;
REVOKE ALL ON FUNCTION memoriesql.reauthorize_worker_use_v1(
    uuid,uuid,uuid,bigint,text,text,text,timestamptz,uuid
) FROM PUBLIC, memoriesql_application, memoriesql_worker;

-- Preserve the existing public signature and its ACL. No caller-supplied
-- argument can pass an intent ID through this read or dispatch gate.
CREATE OR REPLACE FUNCTION memoriesql.reauthorize_semantic_task(
    requested_tenant_id uuid,
    requested_task_id uuid,
    requested_attempt_id uuid,
    requested_lease_generation bigint,
    requested_worker_id text,
    requested_worker_instance_id text,
    requested_phase text,
    requested_at timestamp with time zone
)
RETURNS text
LANGUAGE sql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, memoriesql AS $$
    SELECT memoriesql.reauthorize_worker_use_v1(
        requested_tenant_id, requested_task_id, requested_attempt_id,
        requested_lease_generation, requested_worker_id, requested_worker_instance_id,
        requested_phase, requested_at, NULL::uuid)
$$;

-- M0063. A newly selected context has no delivery receipt yet.
CREATE OR REPLACE FUNCTION memoriesql.authorize_source_delivery_v1(t uuid, task uuid, attempt uuid, generation bigint, worker text, instance text, package uuid) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,memoriesql SET lock_timeout='500ms' AS $$
DECLARE
 outcome text;
BEGIN
 outcome := memoriesql.reauthorize_semantic_task(t,task,attempt,generation,worker,instance,'hydrate',clock_timestamp());
 IF outcome <> 'authorized' THEN
  IF outcome = 'policy_paused' THEN PERFORM memoriesql.relation_candidates_authorize(t,task); END IF;
  RAISE EXCEPTION 'source_revisiting_stale_attempt' USING ERRCODE='42501'; END IF;
 PERFORM memoriesql.source_revisiting_authorize(t,task,package);
 IF package IS NOT NULL AND memoriesql.worker_engine_packages_live_v1(
     t,task,attempt,package
 ) IS NOT TRUE THEN
  RAISE EXCEPTION 'source_revisiting_context_unavailable' USING ERRCODE='42501'; END IF;
 outcome := memoriesql.reauthorize_semantic_task(t,task,attempt,generation,worker,instance,'hydrate',clock_timestamp());
 IF outcome <> 'authorized' THEN
  IF outcome = 'policy_paused' THEN PERFORM memoriesql.relation_candidates_authorize(t,task); END IF;
  RAISE EXCEPTION 'source_revisiting_stale_attempt' USING ERRCODE='42501'; END IF;
 RETURN true;
END; $$;

-- M0026. The only change is the pre-intent recheck above the existing
-- prior-intent comparison. No replay permission or usage logic is added.
CREATE OR REPLACE FUNCTION memoriesql.record_model_provider_request_intent(
    requested_intent jsonb,
    requested_worker_id text,
    requested_worker_instance_id text
)
RETURNS uuid
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, memoriesql
AS $$
DECLARE
    context_record record;
    run_record memoriesql.semantic_task_runs%ROWTYPE;
    pricing_record memoriesql.model_pricing_revisions%ROWTYPE;
    request_uuid uuid;
    tenant_uuid uuid;
    workspace_uuid uuid;
    scope_uuid uuid;
    task_uuid uuid;
    attempt_uuid uuid;
    principal_uuid uuid;
    delegation_uuid uuid;
    pricing_uuid uuid;
    quality_policy_uuid uuid;
    database_now timestamp with time zone := clock_timestamp();
    existing_reserved numeric := 0;
    maximum_catalog_reservation bigint := 0;
    requested_reservation bigint;
    requested_ceiling bigint;
    prior_intent memoriesql.model_provider_request_intents%ROWTYPE;
    candidate_intent memoriesql.model_provider_request_intents%ROWTYPE;
BEGIN
    IF jsonb_typeof(requested_intent) <> 'object'
       OR octet_length(requested_intent::text) > 16384 THEN
        RAISE EXCEPTION 'invalid provider request intent';
    END IF;
    SELECT * INTO context_record
    FROM memoriesql.current_authorization_context();
    IF context_record.tenant_id IS NULL THEN
        RAISE EXCEPTION 'authorization context is unavailable';
    END IF;
    IF context_record.principal_kind <> 'service'
       OR btrim(requested_worker_id) = ''
       OR btrim(requested_worker_instance_id) = '' THEN
        RAISE EXCEPTION 'provider request requires an exact worker identity';
    END IF;

    request_uuid := (requested_intent->>'request_id')::uuid;
    tenant_uuid := (requested_intent->>'tenant_id')::uuid;
    workspace_uuid := (requested_intent->>'workspace_id')::uuid;
    scope_uuid := (requested_intent->>'access_scope_id')::uuid;
    task_uuid := (requested_intent->>'semantic_task_id')::uuid;
    attempt_uuid := (requested_intent->>'semantic_attempt_id')::uuid;
    principal_uuid := (requested_intent->>'origin_principal_id')::uuid;
    delegation_uuid := NULLIF(
        requested_intent->>'origin_delegation_id', ''
    )::uuid;
    pricing_uuid := NULLIF(
        requested_intent->'target'->>'pricing_revision_id', ''
    )::uuid;
    quality_policy_uuid := (
        requested_intent->'target'->>'quality_policy_revision_id'
    )::uuid;
    requested_reservation := (
        requested_intent->>'conservative_reservation_microunits'
    )::bigint;
    requested_ceiling := NULLIF(
        requested_intent->>'safety_ceiling_microunits', ''
    )::bigint;
    SELECT * INTO candidate_intent
    FROM jsonb_populate_record(
        NULL::memoriesql.model_provider_request_intents,
        jsonb_build_object(
            'tenant_id', tenant_uuid,
            'workspace_id', workspace_uuid,
            'access_scope_id', scope_uuid,
            'request_id', request_uuid,
            'task_id', task_uuid,
            'attempt_id', attempt_uuid,
            'run_id', requested_intent->>'run_id',
            'parent_run_id', NULLIF(requested_intent->>'parent_run_id', ''),
            'run_role', requested_intent->>'run_role',
            'module_key', requested_intent->>'module_key',
            'operation_key', requested_intent->>'operation_key',
            'task_kind', requested_intent->>'task_kind',
            'task_contract_revision',
                (requested_intent->>'task_contract_revision')::integer,
            'origin_principal_id', principal_uuid,
            'origin_delegation_id', delegation_uuid,
            'authorization_policy_revision',
                (requested_intent->>'policy_revision')::integer,
            'model_profile_key', requested_intent->>'model_profile_key',
            'model_profile_revision',
                (requested_intent->>'model_profile_revision')::integer,
            'request_sequence',
                (requested_intent->>'request_sequence')::integer,
            'provider_key', requested_intent->'target'->>'provider_key',
            'credential_id',
                (requested_intent->'target'->>'credential_id')::uuid,
            'model_id', requested_intent->'target'->>'model_id',
            'billing_basis', requested_intent->'target'->>'billing_basis',
            'allowance_state', requested_intent->'target'->>'allowance_state',
            'pricing_revision_id', pricing_uuid,
            'quality_policy_revision_id', quality_policy_uuid,
            'quality_tier', requested_intent->'target'->>'quality_tier',
            'request_boundary_revision',
                requested_intent->'target'->>'request_boundary_revision',
            'transport_retries_disabled',
                COALESCE((requested_intent->'target'->>'transport_retries_disabled')::boolean,(requested_intent->'target'->>'host_retries_disabled')::boolean),
            'usage_provenance_expected',
                requested_intent->'target'->>'usage_provenance',
            'safety_ceiling_microunits', requested_ceiling,
            'conservative_reservation_microunits', requested_reservation,
            'max_input_tokens',
                (requested_intent->>'max_input_tokens')::bigint,
            'max_output_tokens',
                (requested_intent->>'max_output_tokens')::bigint,
            'request_payload_hash', requested_intent->>'request_payload_hash',
            'dispatch_boundary',COALESCE(requested_intent->>'dispatch_boundary','single_inference'),
            'supervised_qualification_id',(requested_intent#>>'{supervision,qualification_id}')::uuid,
            'qualification_revision',requested_intent->>'qualification_revision',
            'supply_attestation','host_visible_only'
        )
    );

    IF tenant_uuid <> context_record.tenant_id
       OR workspace_uuid <> context_record.workspace_id
       OR NOT memoriesql.current_context_scope_authorized(
            scope_uuid, 'memory.maintain', 'write'
       ) THEN
        RAISE EXCEPTION 'provider request intent is outside authorization';
    END IF;
    IF requested_intent->>'retrieval_execution_id' IS NOT NULL THEN
        RAISE EXCEPTION 'PR-01G retrieval execution authority is not registered';
    END IF;
    IF COALESCE(requested_intent->'target'->>'transport_retries_disabled',requested_intent->'target'->>'host_retries_disabled','false') <> 'true' THEN
        RAISE EXCEPTION 'provider transport request boundary is not visible';
    END IF;
    IF requested_intent->'target'->>'billing_basis' = 'subscription'
       AND requested_intent->'target'->>'allowance_state' IN (
            'exhausted', 'unknown'
       ) THEN
        RAISE EXCEPTION
            'accounting.required_model_allowance_unavailable';
    END IF;
    IF COALESCE(requested_intent->>'dispatch_boundary','single_inference')='single_inference' AND ((requested_intent->>'max_input_tokens')::bigint <>
            (requested_intent->'target'->>'max_input_tokens_per_request')::bigint
       OR (requested_intent->>'max_output_tokens')::bigint >
            (requested_intent->'target'->>'max_output_tokens_per_request')::bigint
       OR (requested_intent->>'max_output_tokens')::bigint <= 0) THEN
        RAISE EXCEPTION 'provider request reservation bounds are invalid';
    END IF;
    IF requested_ceiling IS NOT NULL AND NOT (
        (requested_intent->'target'->>'billing_basis' = 'metered'
            AND pricing_uuid IS NOT NULL)
        OR (requested_intent->'target'->>'billing_basis' = 'subscription'
            AND requested_intent->'target'->>'allowance_state' = 'covered')
    ) THEN
        RAISE EXCEPTION 'dollar ceiling has no enforceable cash basis';
    END IF;

    SELECT * INTO run_record
    FROM memoriesql.semantic_task_runs AS run
    WHERE run.tenant_id = tenant_uuid
      AND run.workspace_id = workspace_uuid
      AND run.access_scope_id = scope_uuid
      AND run.task_id = task_uuid
      AND run.attempt_id = attempt_uuid
      AND run.run_id = requested_intent->>'run_id';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'provider request has no exact durable run';
    END IF;
    IF run_record.parent_run_id IS DISTINCT FROM
            NULLIF(requested_intent->>'parent_run_id', '')
       OR run_record.run_role <> requested_intent->>'run_role'
       OR run_record.model_profile_key <>
            requested_intent->>'model_profile_key'
       OR run_record.model_profile_revision <>
            (requested_intent->>'model_profile_revision')::integer
       OR run_record.run_status <> 'running'
       OR run_record.settled THEN
        RAISE EXCEPTION 'provider request run attribution is invalid';
    END IF;
    IF memoriesql.reauthorize_worker_use_v1(
        tenant_uuid, task_uuid, attempt_uuid, run_record.lease_generation,
        requested_worker_id, requested_worker_instance_id, 'hydrate',
        database_now, request_uuid
    ) <> 'authorized' THEN
        RAISE EXCEPTION 'provider request worker lease is not live';
    END IF;
    IF NOT EXISTS (
        SELECT 1
        FROM memoriesql.semantic_tasks AS task
        JOIN memoriesql.access_scopes AS scope
          ON scope.tenant_id = task.tenant_id
         AND scope.workspace_id = task.workspace_id
         AND scope.access_scope_id = task.access_scope_id
        JOIN memoriesql.access_policy_revisions AS policy
          ON policy.tenant_id = scope.tenant_id
         AND policy.workspace_id = scope.workspace_id
         AND policy.access_scope_id = scope.access_scope_id
         AND policy.policy_revision_id = scope.current_policy_revision_id
        WHERE task.tenant_id = tenant_uuid
          AND task.workspace_id = workspace_uuid
          AND task.access_scope_id = scope_uuid
          AND task.task_id = task_uuid
          AND task.owning_module = requested_intent->>'module_key'
          AND task.task_kind = requested_intent->>'task_kind'
          AND task.contract_revision =
              (requested_intent->>'task_contract_revision')::integer
          AND task.origin_principal_id = principal_uuid
          AND task.origin_pairing_grant_id IS NOT DISTINCT FROM delegation_uuid
          AND policy.revision =
              (requested_intent->>'policy_revision')::integer
    ) THEN
        RAISE EXCEPTION 'provider request origin attribution is invalid';
    END IF;

    PERFORM memoriesql.consume_supervised_dispatch(requested_intent);
    PERFORM pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtextextended('model-request:' || request_uuid::text, 0)
    );
    SELECT * INTO prior_intent
    FROM memoriesql.model_provider_request_intents AS prior
    WHERE prior.request_id = request_uuid;
    IF FOUND THEN
        candidate_intent.recorded_at := prior_intent.recorded_at;
        IF prior_intent IS DISTINCT FROM candidate_intent THEN
            RAISE EXCEPTION 'provider request idempotency collision';
        END IF;
        RETURN request_uuid;
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM memoriesql.model_quality_policy_revisions AS policy
        WHERE policy.quality_policy_revision_id = quality_policy_uuid
          AND policy.default_quality_first
    ) THEN
        RAISE EXCEPTION 'quality-first policy revision is unavailable';
    END IF;
    IF requested_intent->'target'->>'quality_tier' = 'qualified_lower'
       AND NOT EXISTS (
            SELECT 1
            FROM memoriesql.model_task_profile_qualifications AS qualification
            WHERE qualification.task_kind = requested_intent->>'task_kind'
              AND qualification.contract_revision =
                  (requested_intent->>'task_contract_revision')::integer
              AND qualification.model_profile_key =
                  requested_intent->>'model_profile_key'
              AND qualification.model_profile_revision =
                  (requested_intent->>'model_profile_revision')::integer
              AND qualification.quality_policy_revision_id =
                  quality_policy_uuid
       ) THEN
        RAISE EXCEPTION 'lower-tier profile lacks frozen qualification';
    END IF;

    IF COALESCE(requested_intent->>'dispatch_boundary','single_inference')='single_inference' AND requested_intent->'target'->>'billing_basis' = 'metered'
       AND pricing_uuid IS NOT NULL THEN
        SELECT * INTO pricing_record
        FROM memoriesql.model_pricing_revisions AS pricing
        WHERE pricing.pricing_revision_id = pricing_uuid
          AND pricing.provider_key =
              requested_intent->'target'->>'provider_key'
          AND pricing.model_id = requested_intent->'target'->>'model_id'
          AND pricing.effective_from <= database_now
          AND (pricing.effective_until IS NULL
              OR pricing.effective_until > database_now);
        IF NOT FOUND THEN
            RAISE EXCEPTION 'pinned pricing revision is unavailable';
        END IF;
        maximum_catalog_reservation :=
            memoriesql.catalog_model_cost_microunits(
                (requested_intent->>'max_input_tokens')::bigint,
                0,
                0,
                (requested_intent->>'max_output_tokens')::bigint,
                GREATEST(
                    pricing_record.input_microunits_per_million_tokens,
                    pricing_record.cached_input_microunits_per_million_tokens,
                    pricing_record.cache_write_microunits_per_million_tokens
                ),
                pricing_record.cached_input_microunits_per_million_tokens,
                pricing_record.cache_write_microunits_per_million_tokens,
                pricing_record.output_microunits_per_million_tokens
            );
        IF requested_reservation < maximum_catalog_reservation THEN
            RAISE EXCEPTION 'provider reservation is not conservative';
        END IF;
    END IF;

    PERFORM pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtextextended(
            tenant_uuid::text || ':' || attempt_uuid::text, 0
        )
    );
    IF requested_ceiling IS NOT NULL THEN
        IF EXISTS (
            SELECT 1
            FROM memoriesql.model_provider_request_intents AS prior
            WHERE prior.tenant_id = tenant_uuid
              AND prior.attempt_id = attempt_uuid
              AND NOT (
                  prior.billing_basis = 'subscription'
                  AND prior.allowance_state = 'covered'
              )
              AND NOT (
                  prior.billing_basis = 'metered'
                  AND prior.pricing_revision_id IS NOT NULL
              )
              AND NOT EXISTS (
                  SELECT 1
                  FROM memoriesql.model_usage_events AS event
                  WHERE event.tenant_id = prior.tenant_id
                    AND event.request_id = prior.request_id
                    AND event.provider_reported_cost_microunits IS NOT NULL
              )
        ) THEN
            RAISE EXCEPTION 'prior request has no enforceable cash basis';
        END IF;
        SELECT COALESCE(sum(
            CASE
                WHEN prior.billing_basis = 'subscription'
                     AND prior.allowance_state = 'covered' THEN 0
                ELSE COALESCE(
                    (
                        SELECT event.provider_reported_cost_microunits
                        FROM memoriesql.model_usage_events AS event
                        WHERE event.tenant_id = prior.tenant_id
                          AND event.request_id = prior.request_id
                          AND event.provider_reported_cost_microunits IS NOT NULL
                        ORDER BY event.recorded_at DESC, event.event_id DESC
                        LIMIT 1
                    ),
                    prior.conservative_reservation_microunits
                )
            END
        ), 0) INTO existing_reserved
        FROM memoriesql.model_provider_request_intents AS prior
        WHERE prior.tenant_id = tenant_uuid
          AND prior.attempt_id = attempt_uuid;
        IF existing_reserved + requested_reservation > requested_ceiling THEN
            RAISE EXCEPTION 'accounting.cost_safety_ceiling';
        END IF;
    END IF;

    INSERT INTO memoriesql.model_provider_request_intents (
        tenant_id, workspace_id, access_scope_id, request_id, task_id,
        attempt_id, run_id, parent_run_id, run_role, module_key,
        operation_key, task_kind, task_contract_revision, origin_principal_id,
        origin_delegation_id, authorization_policy_revision,
        model_profile_key, model_profile_revision, request_sequence,
        provider_key, credential_id, model_id, billing_basis,
        allowance_state, pricing_revision_id, quality_policy_revision_id,
        quality_tier, request_boundary_revision,
        transport_retries_disabled, usage_provenance_expected,
        safety_ceiling_microunits,
        conservative_reservation_microunits, max_input_tokens,
        max_output_tokens, request_payload_hash, recorded_at,dispatch_boundary,supervised_qualification_id,qualification_revision,supply_attestation
    ) VALUES (
        tenant_uuid, workspace_uuid, scope_uuid, request_uuid, task_uuid,
        attempt_uuid, requested_intent->>'run_id',
        NULLIF(requested_intent->>'parent_run_id', ''),
        requested_intent->>'run_role', requested_intent->>'module_key',
        requested_intent->>'operation_key', requested_intent->>'task_kind',
        (requested_intent->>'task_contract_revision')::integer,
        principal_uuid, delegation_uuid,
        (requested_intent->>'policy_revision')::integer,
        requested_intent->>'model_profile_key',
        (requested_intent->>'model_profile_revision')::integer,
        (requested_intent->>'request_sequence')::integer,
        requested_intent->'target'->>'provider_key',
        (requested_intent->'target'->>'credential_id')::uuid,
        requested_intent->'target'->>'model_id',
        requested_intent->'target'->>'billing_basis',
        requested_intent->'target'->>'allowance_state', pricing_uuid,
        quality_policy_uuid, requested_intent->'target'->>'quality_tier',
        requested_intent->'target'->>'request_boundary_revision',
        COALESCE((requested_intent->'target'->>'transport_retries_disabled')::boolean,(requested_intent->'target'->>'host_retries_disabled')::boolean),
        requested_intent->'target'->>'usage_provenance',
        requested_ceiling, requested_reservation,
        (requested_intent->>'max_input_tokens')::bigint,
        (requested_intent->>'max_output_tokens')::bigint,
        requested_intent->>'request_payload_hash', database_now,COALESCE(requested_intent->>'dispatch_boundary','single_inference'),(requested_intent#>>'{supervision,qualification_id}')::uuid,requested_intent->>'qualification_revision','host_visible_only'
    );
    RETURN request_uuid;
END;
$$;

-- Authorize the actual evidence of classification and context before inspection.
CREATE OR REPLACE FUNCTION memoriesql.inspect_stored_bead_v1(request jsonb) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path=pg_catalog,memoriesql SET row_security=off SET lock_timeout='500ms'
AS $$
DECLARE
 c memoriesql.authorization_contexts%ROWTYPE;
 b memoriesql.beads%ROWTYPE; v memoriesql.bead_versions%ROWTYPE;
 u memoriesql.source_units%ROWTYPE; ev memoriesql.source_events%ROWTYPE;
 r memoriesql.semantic_task_receipts%ROWTYPE; ir memoriesql.idempotency_receipts%ROWTYPE;
 binding memoriesql.logical_unit_materializations%ROWTYPE;
 execution memoriesql.complete_input_executions%ROWTYPE;
 intent memoriesql.model_provider_request_intents%ROWTYPE;
 m memoriesql.entity_mentions%ROWTYPE; resolution memoriesql.entity_mention_resolutions%ROWTYPE;
 s memoriesql.bead_semantic_statements%ROWTYPE;
 support memoriesql.bead_semantic_statement_evidence%ROWTYPE;
 p memoriesql.evidence_packages%ROWTYPE;
 item jsonb; mentions jsonb:=NULL; statements jsonb:='[]'; evidence jsonb;
 decision jsonb; entities jsonb; meaning jsonb:=NULL; provenance jsonb:=NULL;
 result jsonb; bead_type jsonb; status text; lifecycle text:='thin';
 sources uuid[]:='{}'; source uuid; watermark bigint; amount integer;
 candidate_id uuid; candidates_authorized boolean;
 started timestamptz:=clock_timestamp(); waited interval:=interval '0'; lock_at timestamptz;
 unavailable constant jsonb:='{"contract_version":1,"outcome":"unavailable","bead":null}';
 budget constant jsonb:='{"contract_version":1,"outcome":"budget_exhausted","bead":null}';
BEGIN
 IF jsonb_typeof(request) IS DISTINCT FROM 'object'
 OR request-ARRAY['contract_version','bead_id']<>'{}'::jsonb
 OR request->>'contract_version' IS DISTINCT FROM '1'
 OR octet_length(request::text)>1024 OR request->>'bead_id' IS NULL THEN
  RAISE EXCEPTION 'invalid_stored_bead_inspection' USING ERRCODE='22023';
 END IF;
 SELECT * INTO c FROM memoriesql.current_authorization_context();
 SELECT * INTO b FROM memoriesql.beads WHERE tenant_id=c.tenant_id
  AND workspace_id=c.workspace_id AND bead_id=(request->>'bead_id')::uuid;
 IF b.bead_id IS NULL OR NOT memoriesql.current_context_event_authorized(
  b.access_scope_id,b.event_id,'memory.query','read') THEN RAISE EXCEPTION 'stored_bead_unavailable' USING ERRCODE='42501'; END IF;
 SELECT * INTO ev FROM memoriesql.source_events WHERE tenant_id=b.tenant_id AND event_id=b.event_id;
 SELECT * INTO u FROM memoriesql.source_units WHERE tenant_id=b.tenant_id AND source_unit_id=b.source_unit_id;
 sources:=array_append(sources,ev.source_object_id);
 lock_at:=clock_timestamp(); PERFORM memoriesql.revisiting_source_authorize(ev.source_object_id); waited:=waited+(clock_timestamp()-lock_at);
 -- Immutable accepted identity, never newest visible version.
 SELECT bv.* INTO v FROM memoriesql.accepted_bead_semantics a
 JOIN memoriesql.bead_versions bv USING(tenant_id,bead_version_id)
 WHERE a.tenant_id=b.tenant_id AND a.bead_id=b.bead_id;
 -- Owner decision 8 of 2026-10-06: inspection withholds exactly what the query
 -- population withholds. An accepted note's family, the note and every
 -- supersession neighbour of its accepted version, must pass the population's
 -- own reads at this instant; otherwise the note reads as one that does not
 -- exist.
 IF v.bead_version_id IS NOT NULL THEN
  PERFORM memoriesql.query_bead_records_v1(b.tenant_id,b.bead_id,clock_timestamp());
  FOR candidate_id IN SELECT CASE WHEN n.bead_id=b.bead_id THEN n.superseded_bead_id ELSE n.bead_id END
    FROM memoriesql.bead_supersessions n
    JOIN memoriesql.bead_versions nv ON nv.tenant_id=n.tenant_id AND nv.bead_version_id=n.bead_version_id
    WHERE n.tenant_id=b.tenant_id AND nv.authored_at<=clock_timestamp()
     AND ((n.superseded_bead_id=b.bead_id AND n.superseded_bead_version_id=v.bead_version_id)
       OR (n.bead_id=b.bead_id AND n.bead_version_id=v.bead_version_id)) LOOP
   PERFORM memoriesql.query_bead_records_v1(b.tenant_id,candidate_id,clock_timestamp());
  END LOOP;
 END IF;
 SELECT * INTO binding FROM memoriesql.logical_unit_materializations
 WHERE tenant_id=b.tenant_id AND source_unit_id=b.source_unit_id;
 SELECT * INTO execution FROM memoriesql.complete_input_executions
 WHERE tenant_id=b.tenant_id AND binding_task_id=binding.task_id;
 IF execution.execution_task_id IS NOT NULL THEN
  SELECT q.status INTO status FROM memoriesql.semantic_tasks q
  WHERE q.tenant_id=b.tenant_id AND q.task_id=execution.execution_task_id;
  lifecycle:=CASE WHEN status IN ('failed_terminal','dead_letter','cancelled','policy_paused','superseded')
   THEN 'failed' ELSE 'pending' END;
 END IF;
 IF v.bead_version_id IS NOT NULL THEN
  IF NOT memoriesql.current_context_bead_version_authorized(v.tenant_id,v.workspace_id,v.access_scope_id,v.bead_version_id)
  THEN RAISE EXCEPTION 'stored_bead_unavailable' USING ERRCODE='42501'; END IF;
  SELECT * INTO r FROM memoriesql.semantic_task_receipts WHERE tenant_id=v.tenant_id AND semantic_task_receipt_id=v.semantic_task_receipt_id;
  SELECT * INTO ir FROM memoriesql.idempotency_receipts WHERE tenant_id=r.tenant_id AND idempotency_receipt_id=r.idempotency_receipt_id;
  IF r.semantic_task_receipt_id IS NULL OR ir.status IS DISTINCT FROM 'succeeded' THEN RAISE EXCEPTION 'stored_bead_unavailable' USING ERRCODE='42501'; END IF;
  -- Accepted provenance is bound to its own receipt, never the newest source task.
  SELECT * INTO execution FROM memoriesql.complete_input_executions
   WHERE tenant_id=r.tenant_id AND execution_task_id=ir.resource_id;
  IF ir.operation_kind IN ('complete_input.apply.v1','complete_input.apply.v2','complete_input.apply.v3','complete_input.apply.v4','complete_input.apply.v5','complete_input.apply.v6','complete_input.apply.v7')
   AND execution.execution_task_id IS NULL THEN RAISE EXCEPTION 'stored_bead_unavailable' USING ERRCODE='42501'; END IF;
  SELECT q.status INTO status FROM memoriesql.semantic_tasks q
   WHERE q.tenant_id=r.tenant_id AND q.task_id=execution.execution_task_id;
  -- Every accepted author can depend on optional context, including revisions 3/4
  -- without a classifier. Conservatively authorize every pinned source.
  FOR item IN SELECT value FROM jsonb_array_elements(execution.authorized_context) LOOP
   source:=(item->>'source_object_id')::uuid;
   lock_at:=clock_timestamp(); PERFORM memoriesql.revisiting_source_authorize(source); waited:=waited+(clock_timestamp()-lock_at); sources:=array_append(sources,source);
  END LOOP;
  SELECT statement_watermark INTO watermark FROM memoriesql.bead_statement_revisions WHERE tenant_id=v.tenant_id AND bead_version_id=v.bead_version_id;
  -- Owner decision 6 of 2026-10-06 (pair 4): authorize every statement under
  -- the watermark, and every source its evidence and context name, before any
  -- budget, so a note the reader cannot read never reports its size.
  IF EXISTS(SELECT 1 FROM memoriesql.bead_semantic_statements q WHERE q.tenant_id=v.tenant_id
    AND q.bead_id=v.bead_id AND q.statement_sequence<=watermark
    AND NOT memoriesql.current_context_semantic_statement_authorized(q.tenant_id,q.workspace_id,q.access_scope_id,q.statement_id))
   THEN RAISE EXCEPTION 'stored_bead_unavailable' USING ERRCODE='42501'; END IF;
  IF EXISTS(SELECT 1 FROM memoriesql.bead_semantic_statements q, unnest(q.context_source_ids) cs(unit_id)
    WHERE q.tenant_id=v.tenant_id AND q.bead_id=v.bead_id AND q.statement_sequence<=watermark
     AND NOT EXISTS(SELECT 1 FROM memoriesql.source_units cu WHERE cu.tenant_id=q.tenant_id AND cu.source_unit_id=cs.unit_id))
   THEN RAISE EXCEPTION 'stored_bead_unavailable' USING ERRCODE='42501'; END IF;
  FOR source IN SELECT DISTINCT o.source_object_id FROM memoriesql.bead_semantic_statements q
    JOIN LATERAL (
     SELECT e.source_object_id FROM memoriesql.bead_semantic_statement_evidence x
      JOIN memoriesql.source_events e ON e.tenant_id=x.tenant_id AND e.event_id=x.evidence_event_id
      WHERE x.tenant_id=q.tenant_id AND x.statement_id=q.statement_id
     UNION ALL
     SELECT e.source_object_id FROM unnest(q.context_source_ids) cs(unit_id)
      JOIN memoriesql.source_units cu ON cu.tenant_id=q.tenant_id AND cu.source_unit_id=cs.unit_id
      JOIN memoriesql.source_events e ON e.tenant_id=cu.tenant_id AND e.event_id=cu.event_id) o ON true
    WHERE q.tenant_id=v.tenant_id AND q.bead_id=v.bead_id AND q.statement_sequence<=watermark
    ORDER BY 1 LOOP
   lock_at:=clock_timestamp(); PERFORM memoriesql.revisiting_source_authorize(source); waited:=waited+(clock_timestamp()-lock_at);
  END LOOP;
  -- Owner decision 6 of 2026-10-06 (pair 4): the classification contribution's
  -- checks, moved unchanged from after the mentions, deny before any budget.
  IF v.classification_contribution IS NOT NULL THEN
   IF r.task_contract_version<>5 OR r.task_contract_key<>'memory.semantic.author-complete-unit'
    OR ir.operation_kind<>'complete_input.apply.v4' OR ir.resource_id IS DISTINCT FROM execution.execution_task_id THEN RAISE EXCEPTION 'stored_bead_unavailable' USING ERRCODE='42501'; END IF;
   SELECT * INTO intent FROM memoriesql.model_provider_request_intents WHERE tenant_id=v.tenant_id
    AND request_id=(v.classification_contribution->>'request_id')::uuid AND task_id=ir.resource_id;
   IF intent.request_id IS NULL OR intent.workspace_id<>c.workspace_id OR
    NOT memoriesql.current_context_scope_authorized(intent.access_scope_id,'memory.query','read') THEN RAISE EXCEPTION 'stored_bead_unavailable' USING ERRCODE='42501'; END IF;
   FOR item IN SELECT value FROM jsonb_array_elements(v.classification_contribution->'evidence') LOOP
    SELECT * INTO p FROM memoriesql.evidence_packages WHERE tenant_id=v.tenant_id AND package_id=(item#>>'{selection,package_id}')::uuid;
    IF p.package_id IS NULL OR p.inventory_hash IS DISTINCT FROM item#>>'{selection,inventory_sha256}' THEN RAISE EXCEPTION 'stored_bead_unavailable' USING ERRCODE='42501'; END IF;
    lock_at:=clock_timestamp(); PERFORM memoriesql.revisiting_source_authorize(p.source_object_id); waited:=waited+(clock_timestamp()-lock_at); sources:=array_append(sources,p.source_object_id);
    IF memoriesql.engine_copy_live_v1(
      p.tenant_id,p.workspace_id,p.source_object_id,p.declaration->>'source_revision_key',
      p.package_id,NULL,'source.raw.read'
    ) IS NOT TRUE THEN RAISE EXCEPTION 'stored_bead_unavailable' USING ERRCODE='42501'; END IF;
   END LOOP;
   provenance:=jsonb_build_object('request_id',intent.request_id,'task_id',intent.task_id,'attempt_id',intent.attempt_id,
    'model_id',intent.model_id,'model_profile_key',intent.model_profile_key,'model_profile_revision',intent.model_profile_revision,
    'authorization_policy_revision',intent.authorization_policy_revision,'quality_policy_revision_id',intent.quality_policy_revision_id,'pricing_revision_id',intent.pricing_revision_id);
  ELSIF r.task_contract_version=5 AND r.task_contract_key='memory.semantic.author-complete-unit' THEN RAISE EXCEPTION 'stored_bead_unavailable' USING ERRCODE='42501';
  END IF;
  SELECT count(*) INTO amount FROM (SELECT 1 FROM memoriesql.bead_semantic_statements
   WHERE tenant_id=v.tenant_id AND bead_id=v.bead_id AND statement_sequence<=watermark LIMIT 33) bounded;
  IF amount>32 THEN RAISE EXCEPTION 'stored_bead_budget' USING ERRCODE='54000'; END IF;
  FOR s IN SELECT * FROM memoriesql.bead_semantic_statements WHERE tenant_id=v.tenant_id
   AND bead_id=v.bead_id AND statement_sequence<=watermark ORDER BY statement_sequence LOOP
   IF NOT memoriesql.current_context_semantic_statement_authorized(s.tenant_id,s.workspace_id,s.access_scope_id,s.statement_id)
    THEN RAISE EXCEPTION 'stored_bead_unavailable' USING ERRCODE='42501'; END IF;
   -- Context is provenance, not support; still requires authorization before disclosure.
   FOREACH source IN ARRAY s.context_source_ids LOOP
    -- A context source is a unit of the statement's own evidence. Authorize
    -- its event's source object, as evidence is; missing or unreadable reads
    -- exactly as an unknown note.
    SELECT e.source_object_id INTO source FROM memoriesql.source_units cu
     JOIN memoriesql.source_events e ON e.tenant_id=cu.tenant_id AND e.event_id=cu.event_id
     WHERE cu.tenant_id=s.tenant_id AND cu.source_unit_id=source
       AND memoriesql.current_context_event_authorized(
          e.access_scope_id,e.event_id,'memory.query','read');
    IF NOT FOUND THEN RAISE EXCEPTION 'stored_bead_unavailable' USING ERRCODE='42501'; END IF;
    lock_at:=clock_timestamp(); PERFORM memoriesql.revisiting_source_authorize(source); waited:=waited+(clock_timestamp()-lock_at); sources:=array_append(sources,source);
   END LOOP;
   evidence:='[]';
   SELECT count(*) INTO amount FROM (SELECT 1 FROM memoriesql.bead_semantic_statement_evidence
    WHERE tenant_id=s.tenant_id AND statement_id=s.statement_id LIMIT 65) bounded;
   IF amount>64 THEN RAISE EXCEPTION 'stored_bead_budget' USING ERRCODE='54000'; END IF;
   FOR support IN SELECT * FROM memoriesql.bead_semantic_statement_evidence
    WHERE tenant_id=s.tenant_id AND statement_id=s.statement_id ORDER BY evidence_source_unit_id LOOP
    SELECT source_object_id INTO source FROM memoriesql.source_events WHERE tenant_id=s.tenant_id AND event_id=support.evidence_event_id;
    lock_at:=clock_timestamp(); PERFORM memoriesql.revisiting_source_authorize(source); waited:=waited+(clock_timestamp()-lock_at); sources:=array_append(sources,source);
    evidence:=evidence||jsonb_build_array(jsonb_build_object('event_id',support.evidence_event_id,
     'source_unit_id',support.evidence_source_unit_id,'content_sha256',support.evidence_content_hash));
   END LOOP;
   statements:=statements||jsonb_build_array(jsonb_build_object('statement_id',s.statement_id,
    'sequence',s.statement_sequence,'kind',s.statement_kind,'text',s.statement_text,
    'supersedes_statement_id',s.supersedes_statement_id,'correction_reason',s.correction_reason,'evidence',evidence));
  END LOOP;
  -- Capability derives ONLY from this accepted result's own successful apply receipt.
  IF r.task_contract_key='memory.semantic.author-complete-unit' AND
    ((r.task_contract_version=4 AND ir.operation_kind='complete_input.apply.v3') OR
     (r.task_contract_version=5 AND ir.operation_kind='complete_input.apply.v4') OR
     (r.task_contract_version=6 AND ir.operation_kind='complete_input.apply.v5') OR
     (r.task_contract_version=7 AND ir.operation_kind='complete_input.apply.v6')) THEN
   mentions:='[]';
   SELECT count(*) INTO amount FROM (SELECT 1 FROM memoriesql.entity_mentions WHERE tenant_id=v.tenant_id AND bead_version_id=v.bead_version_id LIMIT 33) bounded;
   IF amount>32 THEN RAISE EXCEPTION 'stored_bead_budget' USING ERRCODE='54000'; END IF;
   FOR m IN SELECT * FROM memoriesql.entity_mentions WHERE tenant_id=v.tenant_id AND bead_version_id=v.bead_version_id ORDER BY entity_mention_id LOOP
    SELECT * INTO resolution FROM memoriesql.entity_mention_resolutions WHERE tenant_id=m.tenant_id AND entity_mention_id=m.entity_mention_id
     ORDER BY decision_sequence DESC LIMIT 1;
    -- Both absent and protected global decisions are unavailable. Local authored identity is separate.
    decision:=jsonb_build_object('availability','unavailable','resolution_id',NULL,'status',NULL,'entity_ids',NULL);
    IF resolution.entity_mention_resolution_id IS NOT NULL AND
      memoriesql.current_context_bead_version_authorized(resolution.tenant_id,resolution.workspace_id,resolution.access_scope_id,resolution.evidence_bead_version_id)
      AND (resolution.resolved_entity_id IS NULL OR memoriesql.current_context_entity_authorized(resolution.tenant_id,resolution.workspace_id,resolution.access_scope_id,resolution.resolved_entity_id)) THEN
     -- Materialize at most 65 candidates once. Never invoke the unbounded aggregate
     -- predicate or re-query the full set after the bound (including under insert races).
     SELECT COALESCE(jsonb_agg(candidate_entity_id ORDER BY candidate_ordinal),'[]') INTO entities
      FROM (SELECT candidate_entity_id,candidate_ordinal FROM memoriesql.entity_resolution_candidates
       WHERE tenant_id=m.tenant_id AND entity_mention_resolution_id=resolution.entity_mention_resolution_id
       ORDER BY candidate_ordinal LIMIT 65) bounded;
     amount:=jsonb_array_length(entities);
     -- An oversized decision stays indistinguishable from a protected/absent decision.
     IF amount<=64 THEN
      candidates_authorized:=resolution.resolution_status<>'ambiguous' OR amount>=2;
      FOR candidate_id IN SELECT value::uuid FROM jsonb_array_elements_text(entities) LOOP
       IF NOT memoriesql.current_context_entity_authorized(resolution.tenant_id,resolution.workspace_id,resolution.access_scope_id,candidate_id) THEN
        candidates_authorized:=false; EXIT;
       END IF;
      END LOOP;
      IF candidates_authorized THEN
       IF resolution.resolved_entity_id IS NOT NULL THEN entities:=jsonb_build_array(resolution.resolved_entity_id); END IF;
       decision:=jsonb_build_object('availability','available','resolution_id',resolution.entity_mention_resolution_id,'status',resolution.resolution_status,'entity_ids',entities);
      END IF;
     END IF;
    END IF;
    mentions:=mentions||jsonb_build_array(jsonb_build_object('entity_mention_id',m.entity_mention_id,'surface_text',m.surface_text,
     'local_identity_state',m.local_identity_state,'local_identity_reason',m.local_identity_reason,'resolution',decision));
   END LOOP;
  END IF;
  SELECT jsonb_build_object('key',t.stable_key,'revision',tr.revision,'definition',tr.definition) INTO bead_type
   FROM memoriesql.bead_types t JOIN memoriesql.bead_type_revisions tr USING(bead_type_id) WHERE tr.bead_type_revision_id=v.bead_type_revision_id;
  meaning:=jsonb_build_object('bead_version_id',v.bead_version_id,'receipt_id',r.semantic_task_receipt_id,
   'task_contract_key',r.task_contract_key,'task_contract_version',r.task_contract_version,'bead_type',bead_type,
   'render_contract_revision',v.render_contract_revision,'render',CASE WHEN v.render_contract_revision=2 THEN v.render_payload END,'statements',statements,
   'mentions',mentions,'classification',v.classification_contribution,'classification_vocabulary',CASE WHEN v.classification_contribution IS NOT NULL THEN execution.classification_vocabulary END,'classification_provenance',provenance);
  lifecycle:='accepted';
 END IF;
 result:=jsonb_build_object('contract_version',1,'outcome','available','bead',jsonb_build_object(
  'bead_id',b.bead_id,'event_id',b.event_id,'source_object_id',ev.source_object_id,'source_unit_id',b.source_unit_id,
  'parent_source_unit_id',u.parent_unit_id,'parent_resolution',COALESCE(u.structure->>'parent_resolution','unknown'),
  'package',binding.package_pin,'binding_task_id',binding.task_id,'execution_task_id',execution.execution_task_id,
  'execution_status',status,'lifecycle',lifecycle,'meaning',meaning));
 -- Revalidate all disclosed dependencies at the return boundary; audit writes only.
 FOR source IN SELECT DISTINCT unnest(sources) ORDER BY 1 LOOP
  lock_at:=clock_timestamp(); PERFORM memoriesql.revisiting_source_authorize(source); waited:=waited+(clock_timestamp()-lock_at);
 END LOOP;
 -- Owner decision 6 of 2026-10-06 (pair 4): budgets only after every
 -- authorization.
 IF octet_length(memoriesql.canonical_semantic_json_text(result))>262144 THEN RAISE EXCEPTION 'stored_bead_budget' USING ERRCODE='54000'; END IF;
 IF clock_timestamp()-started-waited>interval '2 seconds' THEN RAISE EXCEPTION 'stored_bead_budget' USING ERRCODE='54000'; END IF;
 RETURN result;
EXCEPTION WHEN insufficient_privilege THEN RETURN unavailable;
 WHEN program_limit_exceeded THEN RETURN budget;
END;
$$;

-- Cached prompts may include several sources, their exact statements and
-- claim states. A grant on a queue's target cannot authorize the whole
-- packet. Keep the metadata used for maintenance and progress. Actual
-- hydration goes through the authorized attempt, as for the worker role.
REVOKE SELECT ON memoriesql.semantic_tasks FROM memoriesql_application;
GRANT SELECT (
    tenant_id, workspace_id, access_scope_id, task_id, owning_module,
    task_kind, contract_revision, task_contract_hash, semantic_registry_hash,
    target_kind, target_reference, expected_target_revision, input_hash,
    evidence_manifest_id, evidence_manifest_hash, origin_principal_id,
    origin_pairing_grant_id, required_capability, accepted_policy_revision_id,
    queue_name, base_priority, available_at, status, pause_reason_code,
    attempt_count, max_attempts, lease_owner, worker_instance_id,
    lease_generation, lease_expires_at, heartbeat_at, cancel_requested_at,
    result_attempt_id, result_ref, result_hash, rerun_of_task_id,
    superseded_by_task_id, concurrency_key, concurrency_limit,
    last_event_sequence, created_at, updated_at, started_at, completed_at
) ON memoriesql.semantic_tasks TO memoriesql_application;
