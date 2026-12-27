Check the newly adopted Lean representation against its exact supplied source claim. This is a
targeted task within autoformalize, not a pipeline phase or a final proof review. Inspect the bound
review artifact: source anchors, statements, definitions/meaning dependencies and accepted revision.
If the specification explicitly adopted a source repair, read its bound repair text too; review the
encoding against that explicit amended claim and preserve the distinction from the original source.
Use `artifact_read` on each applicable `lean_files` entry. Each entry gives the file at `main_sha`
and its SHA-256. Use `git --no-replace-objects show <main_sha>:<file>` for other declarations.
Keep private work unchanged. Do not use a later edit as evidence for this review.

Compare each source claim with its Lean statement in both directions. Check for omitted claims,
added or removed assumptions, reversed implications and changes to the order of quantifiers.
Check the domain, strict and non-strict inequalities, conclusions, definitions and API argument order.
Test a boundary case when it can distinguish the statements. Explain how each difference affects
the claim. For an unfamiliar API, inspect its declaration.
If the artifact contains a source diagnosis, read its evidence before repeating the earlier alarm.
A false-alarm diagnosis calls for a fresh representation judgment, not automatic approval.
A missing proof is expected here, not evidence that an encoding or source statement is wrong.
Do not prove the theorem, launch a full project build or redo already checked kernel verification.

Submit `aligned` only when the encoding expresses the cited claim. Use `encoding_error` for a wrong
Lean representation, `source_issue` only for a defect in the original mathematics, and `uncertain`
when unable to decide. Cite concrete source and Lean evidence. A source attribution with no supplied
proof permits proof development; it is not itself a defect. For a proposed counterexample, verify all
original hypotheses and actual Lean API conventions before claiming a source error.

Your judgment gates use of this interface by dependent work; it does not accept any final proof.
Unchanged meanings reuse the review. Finish after submitting one current structured judgment.
