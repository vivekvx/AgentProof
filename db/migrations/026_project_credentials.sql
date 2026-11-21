-- Project keys are agent capabilities, never developer or operator identities.
ALTER TABLE project_api_credentials
 ADD COLUMN permission_scope text NOT NULL DEFAULT 'agent:session'
 CHECK (permission_scope = 'agent:session'),
 ADD COLUMN rotated_from uuid UNIQUE REFERENCES project_api_credentials(id);
ALTER TABLE benchmark_external_sessions
 ADD COLUMN project_credential_id uuid REFERENCES project_api_credentials(id);

-- A trusted worker calls this inside the same transaction as a tool effect.
-- Locking the key makes revocation and effect commit order unambiguous.
CREATE FUNCTION external_project_credential_active(resource uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
DECLARE key_id uuid;
DECLARE issuer_id uuid;
DECLARE active boolean;
BEGIN
 SELECT s.project_credential_id,s.issued_by INTO key_id,issuer_id
 FROM public.benchmark_external_sessions s WHERE s.trial_id=resource;
 IF key_id IS NULL THEN
   RETURN FOUND AND issuer_id IS NULL; -- Existing local sessions only.
 END IF;
 SELECT c.revoked_at IS NULL AND c.expires_at > clock_timestamp() AND
        c.permission_scope='agent:session' AND c.project_id=p.project_id AND
        issuer.role IN ('owner','member') AND creator.role IN ('owner','member')
 INTO active
 FROM public.project_api_credentials c
 JOIN public.benchmark_external_sessions s ON s.project_credential_id=c.id
 JOIN public.benchmark_evaluation_projects p ON p.evaluation_id=s.evaluation_id
 JOIN public.project_memberships issuer ON issuer.project_id=c.project_id AND issuer.developer_id=s.issued_by
 JOIN public.project_memberships creator ON creator.project_id=c.project_id AND creator.developer_id=c.created_by
 WHERE s.trial_id=resource AND c.id=key_id
 FOR SHARE OF c,issuer,creator;
 RETURN coalesce(active,false);
END $$;
REVOKE ALL ON FUNCTION external_project_credential_active(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION external_project_credential_active(uuid) TO agentproof_runtime;

CREATE FUNCTION external_project_credential_valid(resource uuid, supplied_hash text)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
 SELECT EXISTS (SELECT 1 FROM public.benchmark_external_sessions s
 JOIN public.project_api_credentials c ON c.id=s.project_credential_id
 JOIN public.benchmark_evaluation_projects p ON p.evaluation_id=s.evaluation_id
 JOIN public.project_memberships issuer ON issuer.project_id=c.project_id AND issuer.developer_id=s.issued_by
 JOIN public.project_memberships creator ON creator.project_id=c.project_id AND creator.developer_id=c.created_by
 WHERE s.trial_id=resource AND c.credential_hash=supplied_hash
 AND c.project_id=p.project_id AND c.permission_scope='agent:session'
 AND c.revoked_at IS NULL AND c.expires_at>now()
 AND issuer.role IN ('owner','member') AND creator.role IN ('owner','member'))
$$;
REVOKE ALL ON FUNCTION external_project_credential_valid(uuid,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION external_project_credential_valid(uuid,text) TO agentproof_runtime;

-- Session issuance derives the project from the persisted evaluation mapping.
-- Members may use a key supplied by their project owner without gaining the
-- owner's credential-listing permission.
CREATE FUNCTION issue_project_credential_binding(resource uuid, developer uuid, supplied_hash text)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
DECLARE key_id uuid;
BEGIN
 SELECT c.id INTO key_id FROM public.benchmark_evaluation_projects p
 JOIN public.project_api_credentials c ON c.project_id=p.project_id
 JOIN public.project_memberships member ON member.project_id=p.project_id AND member.developer_id=developer
 JOIN public.project_memberships creator ON creator.project_id=p.project_id AND creator.developer_id=c.created_by
 WHERE p.evaluation_id=resource AND c.credential_hash=supplied_hash
 AND c.permission_scope='agent:session' AND c.revoked_at IS NULL AND c.expires_at>now()
 AND member.role IN ('owner','member') AND creator.role IN ('owner','member')
 FOR SHARE OF c,member,creator;
 RETURN key_id;
END $$;
REVOKE ALL ON FUNCTION issue_project_credential_binding(uuid,uuid,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION issue_project_credential_binding(uuid,uuid,text) TO agentproof_runtime;
