# Contributing to AgentProof

Start with the [local Compose installation](README.md#install-locally) and
run the [cancellation demo](README.md#reproduce-a-defect-and-its-correction).
The [architecture overview](README.md#architecture) shows where changes belong.
Use synthetic data, offline agents, and a trusted local machine.

## Develop and test

- Use the [technical reference](REFERENCE.md#run-application-processes-on-the-host)
  for host development and the [verification commands](REFERENCE.md#verify)
  for the isolated PostgreSQL and Temporal setup. Use a fresh test database
  and keep your normal development volumes.
- Add a regression test when changing a validated behavior. Keep provider
  requests disabled in deterministic tests. Use the existing
  [contract rules](packages/contracts/README.md) when changing public data
  or evaluator behavior.
- Run the focused tests, then run `make verify` with the dedicated test
  services. Include the commands, results, and any skips when sharing a change.
- Keep changes focused. Report fixture, migration, and contract changes
  explicitly so reviewers can check compatibility with stored evidence.

## Report a problem

For a regular bug, include the commit, host and Docker versions, the steps to
reproduce it, and the expected and actual outcome. Include relevant snippets
with secrets removed. Keep credentials, session envelopes, database dumps,
private bundles, and vulnerability details out of public issues and pull
requests.

The [roadmap](PLAN.md) records the release scope and the open validation gates.
