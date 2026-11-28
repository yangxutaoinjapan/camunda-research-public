-- The snapshot of the 8.8 runtime data. Every table carries run_id (one snapshot per run) and api ('v1' = Operate v1
-- search, which reads Elasticsearch; 'v2' = the Orchestration Cluster v2 search) so the two reads sit side by side and
-- differences are queries. `raw` keeps every response unchanged. Nothing here is derived from the 8.9 side.
CREATE TABLE IF NOT EXISTS run (
  run_id text PRIMARY KEY, taken_at timestamptz NOT NULL DEFAULT now(), source_version text NOT NULL, note text);
CREATE TABLE IF NOT EXISTS definition (
  run_id text NOT NULL, definition_key text NOT NULL, bpmn_process_id text NOT NULL, version integer NOT NULL,
  name text, xml text NOT NULL, PRIMARY KEY (run_id, definition_key));
CREATE TABLE IF NOT EXISTS instance (
  run_id text NOT NULL, api text NOT NULL, instance_key text NOT NULL, definition_key text, bpmn_process_id text,
  version integer, state text, has_incident boolean, parent_instance_key text, parent_element_instance_key text,
  root_instance_key text, tags jsonb, start_date text, PRIMARY KEY (run_id, api, instance_key));
CREATE TABLE IF NOT EXISTS element_instance (
  run_id text NOT NULL, api text NOT NULL, element_instance_key text NOT NULL, instance_key text NOT NULL,
  element_id text NOT NULL, element_type text, state text, has_incident boolean, start_date text, end_date text,
  PRIMARY KEY (run_id, api, element_instance_key));
CREATE TABLE IF NOT EXISTS variable (
  run_id text NOT NULL, api text NOT NULL, variable_key text NOT NULL, instance_key text NOT NULL, scope_key text,
  name text NOT NULL, value text, truncated boolean, PRIMARY KEY (run_id, api, variable_key));
CREATE TABLE IF NOT EXISTS job (
  run_id text NOT NULL, job_key text NOT NULL, instance_key text NOT NULL, element_instance_key text, element_id text,
  type text, state text, retries integer, error_message text, worker text, PRIMARY KEY (run_id, job_key));
CREATE TABLE IF NOT EXISTS incident (
  run_id text NOT NULL, incident_key text NOT NULL, instance_key text NOT NULL, element_instance_key text,
  element_id text, job_key text, error_type text, error_message text, state text, PRIMARY KEY (run_id, incident_key));
CREATE TABLE IF NOT EXISTS raw (
  run_id text NOT NULL, seq serial, api text NOT NULL, endpoint text NOT NULL, request text, response text NOT NULL,
  PRIMARY KEY (run_id, seq));
-- One row per instance an auto migration run worked on: what happened to it (identical, different, failed, skipped).
CREATE TABLE IF NOT EXISTS auto_result (
  seq serial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(), batch text NOT NULL, root_key text NOT NULL,
  status text NOT NULL, reason text, notes text, copy_key text, instances integer, ms integer);
