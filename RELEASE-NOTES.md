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
example, and the end-to-end demo. See the
[acceptance checklist](PLAN.md#v010-developer-preview-acceptance) for evidence
and approval status.

## Owner approval

Approve the proposed scope and these notes before creating a release tag or
publishing a GitHub Release. The repository currently has no license file or
GitHub license metadata. Confirm the intended use and distribution terms
before publication.
