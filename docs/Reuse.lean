/- This model covers two deterministic checks and the recovery of evidence.
   The inspector must supply the current records and correct identifiers.
   The model does not verify the inspector, the storage system or Lean itself. -/
namespace Unity.Reuse

variable {State Task Input Result : Type}

/-- The state includes the run, the checker and its policy. Return none if
    any input is uncertain or the command requires a fresh check. -/
def eligible (inputs : State → Task → Option Input) (passed : Result → Bool)
    (old now : State) (task : Task) (saved : Result) : Prop :=
  passed saved = true ∧ ∃ key, inputs old task = some key ∧ inputs now task = some key

/-- Use a saved result only if both complete input records are equal. -/
noncomputable def choose (check : State → Task → Result)
    (inputs : State → Task → Option Input) (passed : Result → Bool)
    (old now : State) (task : Task) (saved : Result) : Result := by
  classical
  exact if eligible inputs passed old now task saved then saved else check now task

variable (check : State → Task → Result) (inputs : State → Task → Option Input)
    (passed : Result → Bool)

/-- Unknown inputs force a fresh check, even if the old inputs are also unknown. -/
theorem uncertain (old now : State) (task : Task) (saved : Result)
    (missing : inputs now task = none) :
    choose check inputs passed old now task saved = check now task := by
  simp [choose, eligible, missing]

/-- A failed result cannot replace a fresh check. -/
theorem failed (old now : State) (task : Task) (saved : Result)
    (failure : passed saved = false) :
    choose check inputs passed old now task saved = check now task := by
  simp [choose, eligible, failure]

/-- The producer ran this check. Each complete record determines its entire result. -/
theorem sameResult
    (sufficient : ∀ a b task key, inputs a task = some key → inputs b task = some key →
      check a task = check b task)
    (old now : State) (task : Task) (saved : Result) (produced : saved = check old task) :
    choose check inputs passed old now task saved = check now task := by
  unfold choose
  split
  · rename_i accepted
    obtain ⟨_, key, previous, current⟩ := accepted
    exact produced.trans (sufficient old now task key previous current)
  · rfl

/-- A mixture of fresh and saved results gives the same decision for any
    list of tasks. Different tasks can have different previous states. -/
theorem sameDecision {Decision : Type}
    (sufficient : ∀ a b task key, inputs a task = some key → inputs b task = some key →
      check a task = check b task)
    (old : Task → State) (now : State) (saved : Task → Result)
    (produced : ∀ t, saved t = check (old t) t)
    (tasks : List Task) (decideAll : List Result → Decision) :
    decideAll (tasks.map fun t => choose check inputs passed (old t) now t (saved t)) =
      decideAll (tasks.map (check now)) := by
  have equal : (fun t => choose check inputs passed (old t) now t (saved t)) = check now :=
    funext fun t => sameResult check inputs passed sufficient (old t) now t (saved t) (produced t)
  rw [equal]

/- Declaration meaning. Assume that the inspector supplies the full task
   binding and the canonical semantic record. The record includes the name,
   module, kind, universe parameters, type and local definitions. The caller
   checks current axioms and proof dependencies separately. -/

structure Declaration where
  complete : Bool
  owner : String
  version : Nat
  expected : String
  semantic : String

def declarationInputs (d : Declaration) : Option (String × Nat × String × String) :=
  if d.complete then some (d.owner, d.version, d.expected, d.semantic) else none

/-- Return the decision, the computed fingerprint and the hole flag. -/
def meaning (fingerprint : Nat → String → String) (hole : String → Bool) (d : Declaration) :=
  let actual := fingerprint d.version d.semantic
  let missing := hole d.semantic
  (actual == d.expected && !missing, actual, missing)

/-- Equal full inputs give equal results for any deterministic fingerprint and hole check. -/
theorem declarationSufficient (fingerprint : Nat → String → String) (hole : String → Bool)
    (a b : Declaration) (key) (left : declarationInputs a = some key)
    (right : declarationInputs b = some key) :
    meaning fingerprint hole a = meaning fingerprint hole b := by
  unfold declarationInputs at left right
  split at left <;> try contradiction
  split at right <;> try contradiction
  have eq := Option.some.inj (left.trans right.symm)
  simp only [Prod.mk.injEq] at eq
  rw [meaning, meaning, eq.2.1, eq.2.2.1, eq.2.2.2]

/- Proof dependencies. Assume that each identifier resolves to its current
   module and that the inspector supplies every direct dependency. A missing
   or incomplete row has the value none. -/

structure Node where
  name : String
  owner : String
  kind : String
  hole : Bool
  deps : List String

abbrev Graph := String → Option Node

/-- Use finite paths. The graph can contain cycles. -/
inductive Reach (g : Graph) (root : String) : String → Prop where
  | start : Reach g root root
  | step {x y : String} {node : Node} :
      Reach g root x → g x = some node → y ∈ node.deps → Reach g root y

noncomputable def project (g : Graph) (root x : String) : Option Node := by
  classical
  exact if Reach g root x then g x else none

/-- Reject a partial graph. Keep every row on a path from the target. -/
noncomputable def proofInputs (g : Graph) (root : String) : Option Graph := by
  classical
  exact if ∀ x, Reach g root x → g x ≠ none then some (project g root) else none

theorem incompleteGraph (g : Graph) (root x : String)
    (path : Reach g root x) (absent : g x = none) : proofInputs g root = none := by
  unfold proofInputs
  split
  · rename_i complete
    exact False.elim (complete x path absent)
  · rfl

/-- Projection preserves every path and cannot add a path. -/
theorem projectedReach (g : Graph) (root x : String) :
    Reach (project g root) root x ↔ Reach g root x := by
  constructor
  · intro path
    induction path with
    | start => exact .start
    | step _ row edge prior =>
      exact .step prior (by simpa [project, prior] using row) edge
  · intro path
    induction path with
    | start => exact .start
    | step prev row edge prior =>
      exact .step prior (by simp [project, prev, row]) edge

/-- Record each unsafe dependency with its identity and row. Check the target separately. -/
def warning (g : Graph) (root x : String) (row : Option Node) : Prop :=
  x ≠ root ∧ Reach g root x ∧ g x = row ∧
    match row with
    | none => True
    | some node => node.hole = true ∨ node.kind = "axiom"

theorem projectedWarnings (g : Graph) (root : String) :
    warning (project g root) root = warning g root := by
  funext x row
  by_cases path : Reach g root x <;> simp [warning, projectedReach, project, path]

/-- Equal complete projections give the same warnings, including the empty result. -/
theorem proofSufficient (a b : Graph) (root : String) (key : Graph)
    (left : proofInputs a root = some key) (right : proofInputs b root = some key) :
    warning a root = warning b root := by
  unfold proofInputs at left right
  split at left <;> try contradiction
  split at right <;> try contradiction
  rw [← projectedWarnings a, ← projectedWarnings b, Option.some.inj (left.trans right.symm)]

/- Evidence recovery. The scope identifies the study, project, run, task,
   checker and policy. A published record passed the storage checks.
   Its revision can differ from the current revision. The producer must
   have compared the projection with the full inspection. -/

variable {Scope : Type}

structure Evidence (Scope Input Result : Type) where
  published : Bool
  projectionMatches : Bool
  scope : Scope
  key : Option Input
  value : Result

noncomputable def recover (scope : Scope) (key : Option Input) (entry : Evidence Scope Input Result) :
    Option Result := by
  classical
  exact if entry.published = true ∧ entry.projectionMatches = true ∧
      entry.scope = scope ∧ passed entry.value = true ∧
      ∃ k, entry.key = some k ∧ key = some k then some entry.value else none

/-- A proposal requires a published success and two complete, matching records. -/
theorem recovered (scope : Scope) (key : Option Input) (entry : Evidence Scope Input Result)
    (value : Result) :
    recover passed scope key entry = some value ↔
      entry.published = true ∧ entry.projectionMatches = true ∧
      entry.scope = scope ∧ passed entry.value = true ∧
      (∃ k, entry.key = some k ∧ key = some k) ∧ entry.value = value := by
  unfold recover
  split
  · rename_i h
    obtain ⟨pub, matched, bound, ok, keys⟩ := h
    simp [pub, matched, bound, ok, keys]
  · rename_i h
    apply iff_of_false (by simp)
    rintro ⟨pub, matched, bound, ok, keys, _⟩
    exact h ⟨pub, matched, bound, ok, keys⟩

/-- Reject an interrupted publication or a change to the scope or inputs. -/
theorem invalidated (scope : Scope) (key : Option Input) (entry : Evidence Scope Input Result)
    (invalid : entry.published = false ∨ entry.projectionMatches = false ∨
      entry.scope ≠ scope ∨ entry.key ≠ key) :
    recover passed scope key entry = none := by
  unfold recover
  split
  · rename_i h
    obtain ⟨pub, matched, bound, _, k, old, now⟩ := h
    rcases invalid with stop | mismatch | changed | stale
    · rw [pub] at stop
      contradiction
    · rw [matched] at mismatch
      contradiction
    · exact False.elim (changed bound)
    · exact False.elim (stale (old.trans now.symm))
  · rfl

/-- For exact inputs, recovery or a fresh check gives the same result.
    Only published entries need a verified producer. -/
theorem recoveredResult
    (sufficient : ∀ a b task key, inputs a task = some key → inputs b task = some key →
      check a task = check b task)
    (old now : State) (task : Task) (scope : Scope) (entry : Evidence Scope Input Result)
    (producer : entry.published = true →
      entry.key = inputs old task ∧ entry.value = check old task) :
    (recover passed scope (inputs now task) entry).getD (check now task) = check now task := by
  cases h : recover passed scope (inputs now task) entry with
  | none => rfl
  | some value =>
    obtain ⟨pub, _, _, _, ⟨key, before, current⟩, equal⟩ := (recovered passed _ _ _ _).mp h
    obtain ⟨source, produced⟩ := producer pub
    exact equal.symm.trans (produced.trans (sufficient old now task key (source.symm.trans before) current))

/- Prepared studies store identifiers. The identifiers can collide.
   The fresh result controls each decision, even if a proposal is wrong. -/

variable {Identifier : Type} [DecidableEq Identifier]

def compareFresh (identify : Result → Identifier) (proposal : Option Identifier) (fresh : Result) :=
  (fresh, proposal.map fun saved => passed fresh && decide (saved = identify fresh))

/-- A match requires a fresh success and the same result identifier. -/
theorem agreement (identify : Result → Identifier) (saved : Identifier) (fresh : Result) :
    (compareFresh passed identify (some saved) fresh).2 = some true ↔
      passed fresh = true ∧ saved = identify fresh := by
  simp [compareFresh]

theorem disagreement (identify : Result → Identifier) (saved : Identifier) (fresh : Result)
    (different : saved ≠ identify fresh ∨ passed fresh = false) :
    compareFresh passed identify (some saved) fresh = (fresh, some false) := by
  rcases different with changed | failure
  · simp [compareFresh, changed]
  · simp [compareFresh, failure]

/-- No assumption about the proposals or the identifier function is necessary. -/
theorem studyDecision {Decision : Type} (identify : Result → Identifier)
    (propose : Task → Option Identifier) (now : State) (tasks : List Task)
    (decideAll : List Result → Decision) :
    decideAll (tasks.map fun t => (compareFresh passed identify (propose t) (check now t)).1) =
      decideAll (tasks.map (check now)) := by
  rfl

end Unity.Reuse
