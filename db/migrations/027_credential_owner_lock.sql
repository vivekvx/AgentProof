-- A row lock on project_memberships requires a write RLS policy. Keep the
-- membership table write-closed to the runtime role and expose only this
-- narrow owner check to the trusted API.
CREATE FUNCTION credential_owner_lock(resource uuid, developer uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
DECLARE membership_role text;
BEGIN
 SELECT m.role INTO membership_role FROM public.project_memberships m
 WHERE m.project_id=resource AND m.developer_id=developer FOR SHARE;
 RETURN coalesce(membership_role='owner',false);
END $$;
REVOKE ALL ON FUNCTION credential_owner_lock(uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION credential_owner_lock(uuid,uuid) TO agentproof_runtime;
