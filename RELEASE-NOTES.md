# AgentProof v0.1.0 developer preview

Proposed for owner review.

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

The proposed scope excludes the official matched live Groq study. T11, T14,
T18, and T19 remain open in the original roadmap.

## Install and try it

Follow the [README](README.md) for Compose setup, the external-agent protocol
example, and the end-to-end demo. The demo runs customer-support case
`cs-016`. Retrying cancellation after its simulated timeout created two
effects and failed. Reading the order after the timeout confirmed one
cancellation and passed. An unfinished session returned INDETERMINATE.
Both completed runs produced downloadable bundles that verified and replayed
offline. See the [acceptance checklist](PLAN.md#v010-developer-preview-acceptance)
for the recorded evidence and approval status.

The dashboard supports keyboard navigation between evaluation modes. If
configuration fails to load, retry it from the benchmark screen.

## Owner approval

Before tagging or publishing, approve the scope, license, release notes, and
publication. The repository has no license file or GitHub license metadata.
Apache License 2.0 is recommended for project-owned code and assets, subject
to confirmation of ownership and distribution rights. Its express patent
grant makes the terms clearer for contributors and recipients.

Verify third-party provenance and preserve applicable notices. In particular,
the local Button source identifies shadcn/ui as its basis. Review its
[upstream MIT notice](https://github.com/shadcn-ui/ui/blob/main/LICENSE.md)
and retain the applicable terms in any distribution. The benchmark fixtures
are documented as synthetic and first appear as project assets in Git. Git
history alone cannot establish redistribution rights.
