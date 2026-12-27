# Available tools for `unity solve` — solution review

Start with `solve_brief(author)`. Review only the candidate artifact and SHA-256 recorded there.

- `artifact_info(artifact_id)` and `artifact_read(artifact_id, offset?, limit?)` inspect exact bytes.
- `review_solution_candidate(candidate_id, author, verdict, review, evidence?, issues?)` records one
  independent `approve` or `object` verdict. On objection, `issues` may contain objects with `kind`,
  `description`, and optional `component_ids`; each becomes a repair task automatically.
- `solve_status()` shows the problem and paper identifiers while the decision is pending.
- During review, read only the paper artifact. Unity withholds discussion, other artifacts, metrics
  and peer decisions until the paper decision. Include your findings in your verdict.

Reviewers cannot mutate strategies, formal tasks, or candidate bytes.
