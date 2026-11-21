-- Qualify outer references: an unqualified project_id inside the subquery
-- resolves to the membership row, not the protected table.
ALTER POLICY membership_visible_to_self ON project_memberships
USING (developer_id=nullif(current_setting('app.developer_id',true),'')::uuid);
ALTER POLICY membership_create_owner ON project_memberships
WITH CHECK (developer_id=nullif(current_setting('app.developer_id',true),'')::uuid AND role='owner');
ALTER POLICY project_visible_to_member ON projects
USING (EXISTS (SELECT 1 FROM project_memberships m WHERE m.project_id=projects.id AND m.developer_id=nullif(current_setting('app.developer_id',true),'')::uuid));
ALTER POLICY project_create_by_self ON projects
WITH CHECK (created_by=nullif(current_setting('app.developer_id',true),'')::uuid);
CREATE FUNCTION project_created_by_self(resource uuid) RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
 SELECT EXISTS (SELECT 1 FROM public.projects p WHERE p.id=resource
 AND p.created_by=nullif(current_setting('app.developer_id',true),'')::uuid)
$$;
REVOKE ALL ON FUNCTION project_created_by_self(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION project_created_by_self(uuid) TO agentproof_runtime;
ALTER POLICY membership_create_owner ON project_memberships
WITH CHECK (developer_id=nullif(current_setting('app.developer_id',true),'')::uuid AND role='owner' AND project_created_by_self(project_id));
DROP POLICY evaluation_mapping_visible_to_member ON benchmark_evaluation_projects;
CREATE POLICY evaluation_mapping_visible_to_member ON benchmark_evaluation_projects FOR SELECT
USING (EXISTS (SELECT 1 FROM project_memberships m WHERE m.project_id=benchmark_evaluation_projects.project_id AND m.developer_id=nullif(current_setting('app.developer_id',true),'')::uuid));
DROP POLICY evaluation_mapping_create_by_member ON benchmark_evaluation_projects;
CREATE POLICY evaluation_mapping_create_by_member ON benchmark_evaluation_projects FOR INSERT
WITH CHECK (created_by=nullif(current_setting('app.developer_id',true),'')::uuid AND EXISTS (SELECT 1 FROM project_memberships m WHERE m.project_id=benchmark_evaluation_projects.project_id AND m.developer_id=nullif(current_setting('app.developer_id',true),'')::uuid AND m.role IN ('owner','member')));
DROP POLICY credential_visible_to_owner ON project_api_credentials;
CREATE POLICY credential_visible_to_owner ON project_api_credentials FOR ALL
USING (EXISTS (SELECT 1 FROM project_memberships m WHERE m.project_id=project_api_credentials.project_id AND m.developer_id=nullif(current_setting('app.developer_id',true),'')::uuid AND m.role='owner'));

CREATE FUNCTION protect_evaluation_project() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 RAISE EXCEPTION 'evaluation ownership is immutable';
END $$;
CREATE TRIGGER immutable_evaluation_project BEFORE UPDATE OR DELETE ON benchmark_evaluation_projects
FOR EACH ROW EXECUTE FUNCTION protect_evaluation_project();

-- Trusted service lookup. It exposes identity only, never evidence or credentials.
-- Legacy execution tables are NOT protected by RLS: API checks remain required.
CREATE FUNCTION execution_ownership(resource uuid, is_trial boolean)
RETURNS TABLE(evaluation_id uuid, project_id uuid)
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
 SELECT e.id, p.project_id FROM public.benchmark_evaluations e
 LEFT JOIN public.benchmark_evaluation_projects p ON p.evaluation_id=e.id
 WHERE e.id=CASE WHEN is_trial THEN
 (SELECT t.evaluation_id FROM public.benchmark_trials t WHERE t.id=resource)
 ELSE resource END
$$;
REVOKE ALL ON FUNCTION execution_ownership(uuid,boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION execution_ownership(uuid,boolean) TO agentproof_runtime;

ALTER TABLE benchmark_external_sessions ADD COLUMN issued_by uuid REFERENCES developer_identities(id);
CREATE FUNCTION external_membership_active(resource uuid) RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
 SELECT EXISTS (SELECT 1 FROM public.benchmark_external_sessions s
 WHERE s.trial_id=resource AND (s.issued_by IS NULL OR EXISTS (
 SELECT 1 FROM public.benchmark_evaluation_projects p
 JOIN public.project_memberships m ON m.project_id=p.project_id
 WHERE p.evaluation_id=s.evaluation_id AND m.developer_id=s.issued_by AND m.role IN ('owner','member'))))
$$;
REVOKE ALL ON FUNCTION external_membership_active(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION external_membership_active(uuid) TO agentproof_runtime;
