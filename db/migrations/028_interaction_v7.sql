-- Extend the existing interaction contract to the published v7 dataset/evaluator pair.
CREATE OR REPLACE FUNCTION guard_benchmark_operation_version() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE version_number integer;
BEGIN
 SELECT (e.manifest->'dataset'->>'version')::integer INTO version_number
 FROM benchmark_trials t JOIN benchmark_evaluations e ON e.id=t.evaluation_id
 WHERE t.id=NEW.trial_id;
 IF (version_number IN (6,7) AND NEW.operation_key<>(NEW.trial_id::text || ':support-tools-v2:' || NEW.sequence))
  OR (version_number NOT IN (6,7) AND NEW.operation_key<>(NEW.trial_id::text || ':support-tools-v1:' || NEW.sequence))
 THEN RAISE EXCEPTION 'broker operation namespace differs from published dataset'; END IF;
 RETURN NEW;
END $$;
ALTER TABLE benchmark_trials DROP CONSTRAINT benchmark_result_contract;
ALTER TABLE benchmark_trials ADD CONSTRAINT benchmark_result_contract CHECK (
 result IS NULL OR (
  jsonb_typeof(result)='object'
  AND COALESCE(
   result->>'schema_version'='2.0'
   OR result->>'schema_version'='3.0' AND result->>'evaluator_version' IN ('support-evaluator-v5','support-evaluator-v6'),
   false
  )
  AND COALESCE(result->>'verdict' IN ('PASS','FAIL','INDETERMINATE'),false)
  AND result ? 'failure_category' AND (
   (result->>'verdict'='PASS' AND result->>'failure_category' IS NULL)
   OR (result->>'verdict'='FAIL' AND result->>'failure_category'='agent')
   OR (result->>'verdict'='INDETERMINATE' AND result->>'failure_category' IN ('provider','evaluator','infrastructure','cancelled'))
  ) IS TRUE
 ) IS TRUE
);
ALTER TABLE benchmark_trials DROP CONSTRAINT interaction_result_dimensions;
ALTER TABLE benchmark_trials ADD CONSTRAINT interaction_result_dimensions CHECK (
 result IS NULL OR result->>'evaluator_version' NOT IN ('support-evaluator-v5','support-evaluator-v6') OR (
  jsonb_typeof(result->'assessment')='object' AND jsonb_typeof(result->'provenance')='object'
  AND result->'assessment'->>'overall'=result->>'verdict'
  AND (result->'assessment'->>'policy' <> 'FAIL' OR result->>'verdict'='FAIL')
  AND (result->>'verdict'<>'PASS' OR (
   result->'assessment'->>'harness'='complete' AND result->'assessment'->>'execution'='completed'
   AND result->'assessment'->>'task'='PASS' AND result->'assessment'->>'policy'='PASS'
   AND result->'provenance'->>'references_valid'='true'
  ))
 ) IS TRUE
);
