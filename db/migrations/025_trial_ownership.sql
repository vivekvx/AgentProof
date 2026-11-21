-- Trial evidence must never migrate between evaluations, including before
-- terminalization. Existing terminal/manifest guards remain unchanged.
CREATE FUNCTION protect_trial_ownership() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.id IS DISTINCT FROM OLD.id OR NEW.evaluation_id IS DISTINCT FROM OLD.evaluation_id THEN
   RAISE EXCEPTION 'trial ownership is immutable';
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER immutable_trial_ownership BEFORE UPDATE ON benchmark_trials
FOR EACH ROW EXECUTE FUNCTION protect_trial_ownership();
