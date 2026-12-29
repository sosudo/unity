/- This model covers a deterministic check. It does not prove that a parser
   records every input. The implementation must establish 'sufficient' and
   'produced'. The result can include diagnostics and a fingerprint. -/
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

end Unity.Reuse
