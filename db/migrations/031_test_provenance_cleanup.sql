-- Match the existing test-target guard while keeping production provenance immutable.
CREATE OR REPLACE FUNCTION guard_execution_provenance() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='DELETE' THEN
  IF current_database() ~ '^agentproof_test(_[a-z0-9]+)*$'
     AND current_setting('agentproof.test_cleanup', true)='on' THEN RETURN OLD; END IF;
  RAISE EXCEPTION 'immutable execution provenance';
 END IF;
 IF TG_OP='UPDATE' AND (OLD.manifest IS DISTINCT FROM NEW.manifest OR OLD.sha256 IS DISTINCT FROM NEW.sha256 OR OLD.source_sha256 IS DISTINCT FROM NEW.source_sha256 OR OLD.result_sha256 IS NOT NULL OR NEW.result_sha256 IS NULL) THEN
  RAISE EXCEPTION 'immutable execution provenance';
 END IF;
 RETURN NEW;
END $$;
