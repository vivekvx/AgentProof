# AgentProof v0.1.0 developer preview

Owner-approved self-hosted developer preview. Distributed under the MIT License.

AgentProof runs tool-using customer-support agents against versioned synthetic
scenarios on a single trusted developer machine. Connect an HTTP/JSON agent,
run a scenario, and inspect the simulated business outcome and tool evidence.

## Included

- Stateful order status, cancellation, refund, and address-change scenarios.
- Trial-scoped external-agent sessions and checks for tool permissions,
  approval rules, and business side effects.
- Deterministic PASS, FAIL, and INDETERMINATE verdicts with trusted events,
  final state, and assertion results.
- Controlled faults, including a timeout after an order change commits.
- Paired evaluation comparisons, authorized trial and scorecard downloads,
  and offline verification and replay from a matching checkout.
- A Docker Compose workflow, dashboard, and an offline timeout-recovery
  demonstration with a defective and corrected agent.

## Scope and limits

Run the preview on loopback with synthetic data and a trusted operator.
The verdicts apply to the published scenarios and evaluator versions.
The preview covers local development. Public hosting, production operation,
independent developer validation, commercial adoption, and broad evaluator
accuracy remain outside its claims.

The release scope excludes the official matched live Groq study. T11, T14,
T18, and T19 remain open in the original roadmap.

## Install and try it

Follow the [README](README.md) for Compose setup, the external-agent protocol
example, and the end-to-end demo. The demo runs customer-support case
`cs-016`. Retrying cancellation after its simulated timeout created two
effects and failed. Reading the order after the timeout confirmed one
cancellation and passed. An unfinished session returned INDETERMINATE.
Both completed runs produced downloadable bundles that verified and replayed
offline. See the [acceptance checklist](PLAN.md#v010-developer-preview-acceptance)
for the recorded acceptance evidence.

The dashboard supports keyboard navigation between evaluation modes. If
configuration fails to load, retry it from the benchmark screen.

## License

First-party code, synthetic benchmark assets, examples, and documentation are
licensed under the [MIT License](LICENSE), copyright 2026 Vivek Sahu.
The adapted shadcn/ui Button retains its upstream MIT copyright and permission
notice in [third-party notices](THIRD-PARTY-NOTICES.md). Installed dependencies
retain their own license terms.

## Release engineering

This release includes concurrent dataset publication handling, clear catalog
load errors and retry controls, empty-selection guidance, and external-session
issuance controls that wait for a running trial. Compose reports missing
configuration bind mounts early. Local credentials and database artifacts are
excluded from build contexts. Dependency locks include the patched Go toolchain
and HTTP/2 dependency. See [Contributing](CONTRIBUTING.md) for isolated checks.
