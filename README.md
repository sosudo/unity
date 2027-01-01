# Unity

A multi-agentic harness for Lean 4.

Unity uses a roster of heterogeneous agents (different models) to work on Lean projects collaboratively.

If you have any issues/concerns or contributions, please make a GitHub issue or reach out to me at [shivansg@andrew.cmu.edu](mailto:shivansg@andrew.cmu.edu). A technical writeup detailing exactly how Unity works will be put out soon!

## License and citation

Unity is distributed under the [Unity Citation License 1.0](LICENSE). Any use of
Unity, including derivative works and outputs materially produced with Unity,
must cite the project. Ready-to-use citation metadata is provided in
[`CITATION.cff`](CITATION.cff).

## Prerequisites

- Python 3.13+ and [uv](https://docs.astral.sh/uv/)
- [Lean 4](https://lean-lang.org/) with `lake` (and `elan`)
- API credentials for the models you want to run (Anthropic, OpenRouter, OpenAI, ...)

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/sosudo/unity/main/install.sh | sh
```

or manually:

```bash
git clone https://github.com/sosudo/unity && cd unity
uv tool install .
```

## Quick start

```bash
# Create and enter a new Lean project (with Mathlib) with Unity setup:
unity new [project] --math    # --version <toolchain> to pin a Lean version
cd [project]
# ...or set up an existing Lean project to work with Unity (from inside it):
cd [project]
unity init

# Then, from inside the project, open the control center:
unity serve        # → http://localhost:8080
```

`unity serve` will launch the dashboard, where you will be able to do anything you'd want to do with Unity! Alternatively, there is a `unity` cli tool, the commands of which are described in the table in the [CLI Commands](#cli-commands) section.

Unity has 8 core commands: 
- [`autoformalize`](#autoformalize) to automatically formalize a whole paper/book into a newly created or empty Lean project
- [`formalize`](#formalize) to formalize natural language content into missing sections of an existing Lean project
- [`prove`](#prove) to fill in target `sorry`s and `axiom`s automatically
- [`solve`](#solve) to solve a natural language problem first and then formalize the solution in Lean
- [`create`](#create) to build a Lean library from a natural language description
- [`verify`](#verify) for program verification of some source code
- [`bump`](#bump) to migrate a Lean project to a different version
- [`optimize`](#optimize) to improve Lean code with respect to some metric (re: [ImProver](https://github.com/riyazahuja/ImProver))

The below subsections will get you quickly started with using any of the commands, so you can hit the ground running with Unity! (You can also click on the command you want to run above...)

### Autoformalize

Use exact excerpts for text sources. Include a distinct excerpt for each labeled claim.
Unity checks UTF-8 text, explicit line ranges, numbered claims and common LaTeX environments.
The critic checks the complete inventory, including unnumbered claims and binary documents.
An older approval without this evidence can require a new run.

First, go to the sources tab and add the documents you want formalized.

Next, go to the agents tab and set up your agent roster. There are some presets you can use to quickly add common agents (e.g. Claude via your Claude Code subscription, GPT via your Codex subscription, OpenRouter API models); if you want to use a model without a preset, you can press the `new` button and fill the fields in yourself. Check [Roster Configuration](#roster-configuration) for more information on how to fill them in yourself.
Make sure to save your agents before continuing!

Then, go to the prompt tab, and type in any specialized instructions you want (such as telling specific agents of stuff they may not be allowed to do or if you have a specific file structure in mind). No need to tell the agents that they're autoformalizing anything, Unity's pipeline will handle that for you. Again, remember to save before continuing!

Finally, press the settings icon in the top right, and set your max attempts (how many iterations of the autoformalization loop are allowed, the default of 5 typically works well), the port for your Lean LSP MCP (default 8888), your [Axle](https://axle.axiommath.ai/) API Key (optional), and your [Aristotle Agent](https://aristotle.harmonic.fun/) API key (also optional). Your Unity agents can call out to both Axle and Aristotle Agent using tool calls to help with autoformalization.

Once you're ready, hover over the `run` button, press `autoformalize`, and press the `start` button!

From the CLI, add files or folders with `unity source add <path>`, put the scope and instructions in `.unity/UNITY.md`, then run `unity autoformalize`. The pipeline snapshots the supplied documents, prepares Lean, chunks and scaffolds the formalization, runs collaborative formalizers, verifies and merges candidates, and runs the final critic. `unity autoformalize --continue` resumes that state; changed source documents or scope require a fresh run. `RETROSPECTIVE=false` skips the optional retrospective.

Autoformalize has its own runtime, agent launcher, verifier, prompts, and Forum interface. Its discussions and structured state live under `.unity/forum/autoformalize/`, separate from solve and prove. It does not run the English-solving phase or generate or rewrite a source paper. The existing project setup, roster, dependency cache, and generic worktree utilities are unchanged.

Autoformalize workers use Codex's workspace-write sandbox or Claude's required Bash sandbox plus editor path checks. Source edits are confined to the assigned worktree; shared Git metadata, `.unity`, dependency packages, and the existing uv cache remain accessible to Unity tools. These are source-write restrictions, not isolation from trusted MCP servers or shared runtime state. Claude requires native sandbox support (including its platform prerequisites) and refuses unsandboxed fallback; arbitrary research URLs should use WebFetch rather than shell networking. Antigravity enables its terminal sandbox and receives the same worktree policy, but editor isolation is best effort. Solve formalization has its own copy of these restrictions; informal solving and prove keep their existing launchers.

### Formalize

First, go to the sources tab and add the documents you want formalized.

Next, go to the agents tab and set up your agent roster. There are some presets you can use to quickly add common agents (e.g. Claude via your Claude Code subscription, GPT via your Codex subscription, OpenRouter API models); if you want to use a model without a preset, you can press the `new` button and fill the fields in yourself. Check [Roster Configuration](#roster-configuration) for more information on how to fill them in yourself.
Make sure to save your agents before continuing!

Then, go to the prompt tab, and type in any specialized instructions you want (such as telling specific agents of stuff they may not be allowed to do or if you have a specific file structure in mind). No need to tell the agents that they're formalizing anything, Unity's pipeline will handle that for you. Again, remember to save before continuing!

Finally, press the settings icon in the top right, and set your max attempts (how many iterations of the formalization loop are allowed, the default of 5 typically works well), the port for your Lean LSP MCP (default 8888), your [Axle](https://axle.axiommath.ai/) API Key (optional), and your [Aristotle Agent](https://aristotle.harmonic.fun/) API key (also optional). Your Unity agents can call out to both Axle and Aristotle Agent using tool calls to help with formalization.

When you're ready, hover over the `run` button, press `formalize`, and press the `start` button. In the `targets` box, put specific Lean declarations to complete or theorems/lemmas/definitions/sections from your sources to formalize. Leaving it blank requests the supplied source within the existing project's instructions, not repair of every unrelated project hole.

From the CLI, add the supplied documents with `unity source add <path>`, put your
scope and instructions in `.unity/UNITY.md`, and run
`unity formalize --targets "<existing declaration names or target description>"`. The
`--targets` flag is optional; it narrows the source obligations and existing
project gaps to address. `unity formalize --continue` resumes the same saved
source, scope, and project baseline. To change sources, instructions, or targets,
start in a separate project copy with fresh Unity run state, keeping the original
run and its evidence intact; existing Formalize history is not overwritten.

`--project-scope changes` is the fresh-run default. Unity records the original
files, configuration and dependencies and checks the project's normal build;
it does not import every library into one Lean environment. Candidate checks
then validate the agent's complete diff, inspect submitted outputs in their real
module/import contexts, and compare affected original declarations in the normal
build or submitted import closure against the immutable snapshot on demand.
Unrelated original files remain frozen, including broken optional tools.
New results must not depend on old proof holes or forbidden axioms. Final review
rechecks the merged changes and normal build, with exact coverage in the report.
Changes mode currently requires default Lake targets whose Lean modules can be
identified (libraries/executables); an opaque custom default target is reported
as unsupported, not silently treated as checked. Original commands are protected
with conservative source-edit checks plus native declaration comparison; unusual
edits may be rejected rather than guessed safe. This is a preservation check,
not a sandbox for hostile Lean metaprograms.

`--project-scope all` retains the legacy whole-project audit policy.
`--project-scope libraries` checks the project's declared Lean library roots and
their project import closure; auxiliary modules outside that closure stay frozen
byte-for-byte, without claiming those modules were compiled or kernel-verified.
This is independent of `--targets`, which selects the mathematical work.
Library-scoped workers cannot edit frozen auxiliary modules or add imports of
previously excluded project modules. The saved report names the exact coverage.
Auxiliary modules already imported by a library are verified but remain read-only.
On `--continue`, omitting `--project-scope` reuses its saved value; changing it is
rejected before any Lean build. Use a fresh separate project copy for a different
verification scope.

Start from an existing project whose normal build (or explicit legacy verification scope) builds with its
pinned toolchain and dependencies, on a clean named Git branch. Project source/configuration inputs
must be tracked so private worktrees can preserve them; Unity will not stash,
discard, or commit dirty user work to make the baseline pass. Supplied documents
under `.unity/source/` are snapshotted separately. On resume, source documents,
targets, and instructions remain frozen. Only the exact `## State` section in
`.unity/UNITY.md` (outside a code fence, ending before the next level-one or
level-two heading) is mutable progress text and excluded from the instruction identity.

Formalize identifies an existing declaration by its full name, module and
source location. If the verifier changes, `--continue` checks a separate
copy of the original Git revision. Unity compares the protected files,
dependencies and declarations. If these checks fail, Unity stops.
After a successful check, Unity keeps the earlier record in
`formalize-before-refresh-*.json` in the Formalize forum. It repeats
the applicable checks and requests new reviews.

Formalize and Autoformalize give each statement reviewer a clean Git
worktree at the recorded candidate revision. The reviewer must keep the
files unchanged. Unity preserves changed copies for inspection.

Formalize preserves the existing project's declarations and interfaces while
filling the selected gaps or adding the requested missing source material. It
does not run the Architect/bootstrap phase or automatically change dependencies,
the toolchain, or project configuration. Out-of-scope holes remain untouched,
but completed targets and their project-owned dependency closure must be clean:
an unrelated existing `sorry` is not a reason to rewrite the whole project, and
a target that depends on one is not complete.

For change-focused runs, use bounded existing targets or a source description;
the old `--targets All` whole-project hole enumeration is not the default and
requires an explicit legacy audit mode. Selected holes in any mode cannot include
compiler-generated/internal auxiliary declarations, such as a
structure-field proof moved into `foo._proof_1`. Explicit auxiliary targets and
ordinary targets depending on such holes also stop because reliable source
ownership is not yet available. Explicit ordinary targets independent of those
holes remain supported; unrelated original holes stay protected.

Formalize has its own source-bound chunking, private-worktree formalizers,
representation and machine checks, independent faithfulness critic, repair
loop, and final report. Its Forum, state, DAG, and telemetry live under
`.unity/forum/formalize/`, separate from Autoformalize, Solve, and Prove. The
dashboard shows this workspace and its separate verification/faithfulness
statuses. Safe stop requests preserve work and stop Formalize's registered
verification jobs; compilation alone does not mean the requested source has
been faithfully formalized.

Autoformalize and Formalize review statements with more unfinished dependents
first. If a new statement has at least two dependents, Unity asks the writer
to submit it for early review. The writer can still submit a complete proof.
The review record lists the exact Git revision. Its `lean_files` entries
identify copies of the output files by artifact ID and hash. Reviewers use
these files to check the quantifiers, assumptions, implications, boundary
conditions, domains and definitions. They also check for omitted claims.

Current validation covers offline regressions and native Lean fixtures; a full
provider-backed Formalize run has not yet been validated.

### Prove

For contract inspection, Unity builds the project modules together.
It runs Lean separately for each module and combines the results.
This keeps each check in the import environment of the owning module.

Unity checks the original statements and the project definitions that give them meaning.
It checks the final proofs again, including dependencies that the task list hides.
Prove saves the selection, files and contracts in `.unity/prove-targets.json`.
Keep this file with `.unity/dag.json` and `.unity/forum/prove-state.json`.
On continuation, omit `--targets` or use the original selection. Unity requires
every original target at completion. If Unity cannot verify the original scope,
it stops. Restore the matching files. If an older run lacks the records or the
original definitions, save your work and start from the original problem revision.

First, go to the agents tab and set up your agent roster. There are some presets you can use to quickly add common agents (e.g. Claude via your Claude Code subscription, GPT via your Codex subscription, OpenRouter API models); if you want to use a model without a preset, you can press the `new` button and fill the fields in yourself. Check [Roster Configuration](#roster-configuration) for more information on how to fill them in yourself.
Make sure to save your agents before continuing!

Then, go to the prompt tab, and type in any specialized instructions you want (such as telling specific agents of stuff they may not be allowed to do or if you have a specific file structure in mind). No need to tell the agents that they're proving anything, Unity's pipeline will handle that for you. Again, remember to save before continuing!

Finally, press the settings icon in the top right, and set your max attempts (how many iterations of the proving loop are allowed, the default of 5 typically works well), the port for your Lean LSP MCP (default 8888), your [Axle](https://axle.axiommath.ai/) API Key (optional), and your [Aristotle Agent](https://aristotle.harmonic.fun/) API key (also optional). Your Unity agents can call out to both Axle and Aristotle Agent using tool calls to help with proving.

When you're ready, hover over the `run` button, press `prove`, and press the `start` button. In the `targets` box, you can put in any specific Lean declarations you want proven (you can also leave it blank and the agents will treat every `sorry` and `axiom` as a target).

### Solve

Keep supplied documents separate from the generated `PROOF.tex` and agent drafts.
Solve stops if an output path contains an unknown file or a changed copy of an earlier output.
It checks the supplied documents on continuation. If publication stopped after approval,
Solve can restore the missing paper from the checked artifacts.

First, go to the sources tab and add any documents with the problem you're trying to solve or any auxiliary information. If you don't have any documents, it's ok to skip this step!

Then, go to the prompt tab, and type in an overview of your problem and any specialized instructions you want (such as telling specific agents of stuff they may not be allowed to do or if you have a specific file structure in mind). Also, if you added sources in the previous step, make sure you add something in the prompt saying there are resources in the sources for the agents to use. No need to tell the agents that they're solving anything, Unity's pipeline will handle that for you. Remember to save before continuing!

Next, go to the agents tab and set up your agent roster. There are some presets you can use to quickly add common agents (e.g. Claude via your Claude Code subscription, GPT via your Codex subscription, OpenRouter API models); if you want to use a model without a preset, you can press the `new` button and fill the fields in yourself. Check [Roster Configuration](#roster-configuration) for more information on how to fill them in yourself.
Again, make sure to save your agents before continuing!

Finally, press the settings icon in the top right, and set your max attempts (how many iterations of the solving and formalization loops are allowed, the default of 5 typically works well), the port for your Lean LSP MCP (default 8888), your [Axle](https://axle.axiommath.ai/) API Key (optional), and your [Aristotle Agent](https://aristotle.harmonic.fun/) API key (also optional). Your Unity agents can call out to both Axle and Aristotle Agent using tool calls to help with formalization.

When you're ready, hover over the `run` button, press `solve`, and press the `start` button. During
informal solving the whole roster coordinates through a solve-specific Forum and submits immutable
argument and paper components. Dependency-aware informal tasks let agents divide lemmas, checks,
sections, and synthesis while preserving direct full-solution attempts. Paper candidates record the
exact component revisions they incorporate and receive independent review. The accepted paper is then
chunked into a source-linked informal DAG, without writing Lean scaffolds. Chunkers correct ordinary
validation feedback in the same session; only failed executions consume their attempt budget.
Solve-owned formalizers refine this graph and implement ready Lean tasks in private worktrees,
with separate statement/proof dependencies, immutable candidates, targeted representation review,
and cached verification of exact source and dependency revisions. The same solve Forum spans both
loops; standalone autoformalize and prove remain independent. A final critic can reopen individual
Lean tasks or the informal solution. Paper corrections require new independent paper review and
checkpoint old private work before reassignment. Runs finish only after both gates are accepted.
Legacy solve runs with a version-1 formal contract cannot reuse their old verification evidence;
their files remain preserved, but continuing requires a fresh solve run.

During discovery, workers use the existing Lean tools to check critical claims.
`record_claim_check` saves the claim, assumptions, Lean text, tool, evidence,
limitations and result. The result is a worker report. It cannot approve the
paper. A compiler failure alone is inconclusive. The Solve brief shows recent
reports for the same problem and solution revision.

Each paper reviewer searches for counterexamples and reconstructs the argument.
Reviewers alternate which check they do first. While the decision is pending,
the review interface withholds peer decisions, discussion and metrics. It gives
access to the submitted paper. Unity retains the reviews in the local state for
continuation. This interface does not isolate the underlying file system.

### Create

Create and Verify save the original instructions and source file hashes in
`.unity/create-input.json` or `.unity/verify-input.json`. Use the `## State`
section of `.unity/UNITY.md` for progress. Keep the original requirements
and supplied files unchanged for `--continue`.

Each contributor prepares a separate proposal. Only the primary agent
publishes the Create specification and the task graph for either command.
Use unique task IDs. Put mutually dependent declarations in one task.
Unity rejects missing dependencies and cycles. The primary agent checks
consensus and makes a squash commit with the subject
`UNITY: merge chunk <id>`. A claim for a dependent task requires all its
prerequisite commits on the project branch. Each task must have a
matching nonempty commit. This includes the last task and a task with
no dependents. Unity checks the commits before acceptance and again
after the retrospective. A direct edit cannot replace the commit.

Read `.unity/create-result.json` or `.unity/verify-result.json` after the run.
Only `accepted` sets the phase to `done`. A final negative critic decision
gives `rejected`. The attempt limit gives `exhausted`. A stop gives
`stopped`. A provider limit gives `blocked`. Other errors give `failed`.
The saved phase identifies the point of continuation.

Create requires a final specification, a task graph, Lean sources, critic approval and
a successful build. A stop, a worker error or an exhausted attempt limit leaves the run
incomplete. The controller checks that the retrospective preserves the reviewed files.

First, go to the agents tab and set up your agent roster. There are some presets you can use to quickly add common agents (e.g. Claude via your Claude Code subscription, GPT via your Codex subscription, OpenRouter API models); if you want to use a model without a preset, you can press the `new` button and fill the fields in yourself. Check [Roster Configuration](#roster-configuration) for more information on how to fill them in yourself.
Make sure to save your agents before continuing!

Then, go to the prompt tab, and type in a description of the library you want created and any other specialized instructions you want (such as telling specific agents of stuff they may not be allowed to do or if you have a specific file structure in mind). No need to tell the agents that they're creating anything, Unity's pipeline will handle that for you. Again, remember to save before continuing!

Finally, press the settings icon in the top right, and set your max attempts (how many iterations of the creating loop are allowed, the default of 5 typically works well), the port for your Lean LSP MCP (default 8888), your [Axle](https://axle.axiommath.ai/) API Key (optional), and your [Aristotle Agent](https://aristotle.harmonic.fun/) API key (also optional). Your Unity agents can call out to both Axle and Aristotle Agent using tool calls to help with creating.

When you're ready, hover over the `run` button, press `create`, and press the `start` button.

### Verify

Verify saves the selected targets, input file hashes and property list in
`.unity/verify-input.json`. Keep these inputs unchanged when you use `--continue`.
Each property must identify the source operation and the planned assumptions.
For a specific target, use a name, file or `file:name`. For a description,
include its exact text in the property’s `targets` list. If the saved plan
lacks this information, start Verify again without `--continue`.

Read `.unity/verify-diagnostics.json` for the evidence levels. A weak result
stays visible there. Approval requires V2 for `model_proof`, V3 for `tested`
and V4 or V5 for `proved`. Read `.unity/verify-approval.json` for the
approved report. A counterexample is a separate negative finding.

| Result | Evidence |
|---|---|
| `model_proof` | Lean checked a theorem about the model. |
| `tested` | A model proof and matching results for the recorded test inputs. |
| `proved` | A model proof and a separate correspondence theorem that the critic reviewed. |
| `counterexample` | The critic reviewed a witness that contradicts the property. |

Unity does not run the supplied program to obtain these results. It builds the Lean project
and checks the cited theorems. The critic assesses the connection to the original program.
Test agreement applies only to the recorded inputs.

The `levels` field gives the scope of the evidence for each property. This
assessment is separate from the critic's result. A counterexample has no
positive level. V0 means that a model exists. A final report requires a build.

| Level | Evidence |
|---|---|
| V1 | The project builds. The exact operation or theorem form is unconfirmed. |
| V2 | The Lean theorem has the planned precondition, postcondition and model application. |
| V3 | A supplied test record for this operation, source hash and assumptions agrees with the cases that the critic cited. |
| V4 | A separate theorem equates the model to the stated program semantics on the same inputs. |
| V5 | The equality uses the exact text of one source file and the stated assumptions as arguments to the semantics function. |

For V2 and above, the plan identifies the source file, line, operation name,
Lean definitions and assumptions in `operation`. Unity compares the checked
Lean type with `∀ x, pre x → post x (model x)`. For V2 through V5, the theorem
must also prove `pre sample ∧ ¬ post sample bad` for one input. This establishes
that a valid input exists and the postcondition rejects one incorrect result.
V4 and V5 use a bridge proof. They do not require test records.

For V3, supply a JSON file under `.unity/source/` before the run. Its fields
are `program` (operation name), `model` (Lean name), `source_sha256`,
`assumptions` and `cases`. Each case contains `input`, `program` and `model`.
An optional `category` identifies typical, boundary, exception or random cases.
The critic cites the file in `trace`. Unity checks the record without running it.
The critic must assess the test harness, the specification and the semantics
of the language. Even V5 does not certify a compiled binary.

First, go to the sources tab and add the code sources you want verified.

Next, go to the agents tab and set up your agent roster. There are some presets you can use to quickly add common agents (e.g. Claude via your Claude Code subscription, GPT via your Codex subscription, OpenRouter API models); if you want to use a model without a preset, you can press the `new` button and fill the fields in yourself. Check [Roster Configuration](#roster-configuration) for more information on how to fill them in yourself.
Make sure to save your agents before continuing!

Then, go to the prompt tab, and type in any specialized instructions you want (such as telling specific agents of stuff they may not be allowed to do or if you have a specific file structure in mind). No need to tell the agents that they're verifying anything, Unity's pipeline will handle that for you. Again, remember to save before continuing!

Finally, press the settings icon in the top right, and set your max attempts (how many iterations of the verification loop are allowed, the default of 5 typically works well), the port for your Lean LSP MCP (default 8888), your [Axle](https://axle.axiommath.ai/) API Key (optional), and your [Aristotle Agent](https://aristotle.harmonic.fun/) API key (also optional). Your Unity agents can call out to both Axle and Aristotle Agent using tool calls to help with verifying.

Once you're ready, hover over the `run` button, press `verify`, and press the `start` button! In the `targets` box, you can put in specific functions/files from your source code you want verified (you can also leave it blank and the agents will treat everything as a target).

### Bump

During the first build, Bump reads new compiler messages as complete lines
become available. It can start repairs from these preliminary diagnostics.
The full build result determines the final list of errors.

Bump saves the migration request in `.unity/bump/active.json` before Git
creates the worktree. If setup stops, use `unity bump --continue`. Unity
checks the request, revision and existing files before it completes the
checkout. It checks active jobs before it repeats incomplete setup.
If Unity cannot identify the work, it stops. Keep the files for inspection.

First, go to the agents tab and set up your agent roster. There are some presets you can use to quickly add common agents (e.g. Claude via your Claude Code subscription, GPT via your Codex subscription, OpenRouter API models); if you want to use a model without a preset, you can press the `new` button and fill the fields in yourself. Check [Roster Configuration](#roster-configuration) for more information on how to fill them in yourself.
Make sure to save your agents before continuing!

Then, go to the prompt tab, and type in any other specialized instructions you want (such as telling specific agents of stuff they may not be allowed to do or if you have a specific file structure in mind). No need to tell the agents that they're bumping anything, Unity's pipeline will handle that for you. Again, remember to save before continuing!

Finally, press the settings icon in the top right, and set your max attempts (persistent repair-attempt limits; default 5), the port for your Lean LSP MCP (default 8888), your [Axle](https://axle.axiommath.ai/) API Key (optional), and your [Aristotle Agent](https://aristotle.harmonic.fun/) API key (also optional). Workers use the configured tools through Bump's own Forum and tool profiles. All configured agents participate in repairs, including the primary. The configured primary performs final review even if it contributed repairs; critic is a temporary read-only phase, not a separate roster role. A single-agent roster is supported.

When you're ready, hover over the `run` button, press `bump`, put in your exact target Lean version, and press the `start` button. Bump uses a compiler-driven migration controller with its own Forum, workers, builds, and integration queue. Discussions and compact coordination state live in `.unity/forum/bump/`. Provider retries retain the existing backend behavior; there is no run-long transport blacklist.

Bump starts from a clean Git snapshot, changes an isolated target's toolchain, checks the actual Lean and Lake executables, and runs `lake update --keep-toolchain` before building. No original-toolchain build or declaration-equivalence ledger is required. It selects matching dependency releases where available, accepts their transitive resolution changes, and recursively migrates needed dependencies without matching releases using the same workflow. Reviewed child migrations can be vendored with relative paths, license, and provenance; no upstream push is required. The requested compiler must already be installed.

Every source declaration is inventoried as a chunk, including clean declarations and explicitly excluded/skipped regions. Compiler failures activate repair assignments; import and configuration failures get separate tasks. Import dependencies and conservative source order guide scheduling, while the compiler remains authoritative. Mutual declarations and coordinated module/API edits may be grouped through the Forum. Each active writer leases its files; helpers contribute findings without racing another writer. Workers may begin from streamed initial diagnostics, but main integration waits for the build boundary.

Useful partial repairs can merge while unrelated or newly exposed declarations still fail. Integration refreshes current diagnostics and releases leases only after the owning worker has stopped. Configuration edits, dependency resolution, and their checks are controller-serialized; workers cannot run shared `lake update` or `lake clean`. Lake `-K` options are consistent across controller and worker checks.

Final acceptance requires fresh project outputs, successful default and supplemental builds, an explicit source-hole/`#exit` audit, portable patch replay, and the configured primary's review of the current migration diff. Compilation and critic judgment are reported separately; neither is claimed as a cross-version semantic-equivalence certificate. Existing holes are disclosed, not newly proved. Two separate artifact records describe project changes and evidence-backed workflow changes.

After an accepted migration, you can compare selected modules in the original
project. Use this command only for a trusted Lean project. Replace the example
names with local modules in dependency order.

```sh
python -m unity.measure bump --check python -m unity.check_bump Base Example
```

The check compiles the committed sources in temporary directories. It uses
the installed toolchains and their libraries. It compares declarations,
elaborated types, definition data and transitive axioms separately. Missing
toolchains, unavailable packages and failed builds can give unknown results.
The report includes examples of merged repairs and their parent revisions.
Unity does not apply these patches. The independent result identifies the
file `preservation-<digest>.json` in the run's measurement directory. A match
does not establish equivalence of imported definitions or downstream projects.

By default, `--project-scope build` covers Lake's current default modules and their local import closure. Add `--module MyProject.Example` for supplemental modules or use `--project-scope all`. Exclusions and uncompiled drafts are explicit; the Forum can request documented coverage/configuration changes. Optional `--dependency NAME=REV` flags constrain resolution rather than freezing every transitive package. Use `--lake-option=-Kenv=dev` when needed. Bump no longer automatically adds LeanArchitect. `unity bump --continue` resumes the saved compiler-driven target without resetting attempts; old preservation-workflow checkpoints are rejected rather than silently reinterpreted.

### Optimize

First, go to the agents tab and set up your agent roster. There are some presets you can use to quickly add common agents (e.g. Claude via your Claude Code subscription, GPT via your Codex subscription, OpenRouter API models); if you want to use a model without a preset, you can press the `new` button and fill the fields in yourself. Check [Roster Configuration](#roster-configuration) for more information on how to fill them in yourself.
Make sure to save your agents before continuing!

Then, go to the prompt tab, and type in any specialized instructions you want (such as telling specific agents of stuff they may not be allowed to do or if you have a specific file structure in mind). No need to tell the agents that they're optimizing anything, Unity's pipeline will handle that for you. Again, remember to save before continuing!

Finally, press the settings icon in the top right, and set your max attempts (how many iterations of the optimizing loop are allowed, the default of 5 typically works well), the port for your Lean LSP MCP (default 8888), your [Axle](https://axle.axiommath.ai/) API Key (optional), and your [Aristotle Agent](https://aristotle.harmonic.fun/) API key (also optional). Your Unity agents can call out to both Axle and Aristotle Agent using tool calls to help with optimizing.

When you're ready, hover over the `run` button, press `optimize`, set the metric you want to optimize for, and press the `start` button. In the `targets` box, you can put in any specific Lean declarations you want optimized (you can also leave it blank and the agents will treat all declarations as targets). If you want to edit the existing metrics or add new metrics, go to the metrics tab!

Optimize records its original source/metric baseline separately from current measurements in `.unity/forum/optimize/optimize-workflow.json`. All agents may optimize, including the configured primary. Distinct approaches can compete in private worktrees; the team discusses candidates, the primary chooses winners, and the controller verifies and serializes publication. After changes, affected tasks and measurements are refreshed. Final review is read-only and belongs to that same configured primary, not a reserved reviewer.

`MAX_ATTEMPTS` counts optimization/review rounds. `--continue` resumes the same project's saved round, candidates and budget without replacing its baseline. Old generic DAG/critic files cannot establish the new baseline and are not silently converted. Stop, exhaustion, blocked verification and no improvement found are distinct from accepted improvement. A finite search never proves global optimality. Set `RETROSPECTIVE=false` to skip optional lessons.

Metric Markdown and custom helper files remain supported; they are not automatically executable scorers. Reports distinguish tool-measured values from agent judgments and do not substitute lines of code for tactic counts. Length/modularity retain statements and add no holes; completion may start with errors or holes but does not claim completion while they remain. Compilation/lexical checks are not a proof of semantic equivalence. Existing fresh-run, version-matched LeanArchitect setup remains separate from optimization improvement; Optimize does not inherit Bump's toolchain migration or dependency recursion.

#### Optional limits on project growth

To set limits, append this section to the metric file. Use a JSON object
with one nonnegative integer for each limit. Omit a key to omit its limit.

```markdown
## Secondary limits
{"source_bytes": 512, "declarations": 1, "imports": 0}
```

This example permits an increase of 512 bytes and one declaration. The
number of imports must not increase. Unity counts all project Lean source
files, including helpers outside the selected tasks. It excludes the root
`lakefile.lean` and build and runtime directories. Bytes include comments
and whitespace. The source scanner counts declaration commands and imported
module names. Unusual syntax and generated declarations can escape this
count. Keep the compiler and review checks.

Candidate review and integration compare the changes with the current
accepted source. Final review compares total growth with the initial project.
The `secondary` report gives both counts, the changes, the limits and the
downstream modules from both import graphs. Check `unresolved_import_files`
for incomplete import data. A metric without this section keeps its original
rules. Each score must identify the task that requested it.

## CLI Commands

If Unity must recover work before it removes an agent worktree, it saves a Git reference
under `refs/unity/recovery/`. Use `git for-each-ref refs/unity/recovery/` to list these
references. If recovery fails, keep the worktree and inspect the reported error.

After a Prove merge, continue independent work on your active claim.
Unity saves affected work before synchronization. An explicit
`sync_from_main` also saves private work. It releases claims after the
update. The result gives the Git reference for tracked changes and the
path under `.unity/prove-workspaces/` for other saved files.

Use distinct agent names. For example, `a.b` and `A_b` can select the
same directory. Unity rejects this combination.

After confirmation, `unity complete` checks each worktree before removal.
It keeps branches and the project's `.gitignore`. It keeps `.unity` and
reports locations to inspect if it finds private work, Bump data, saved
files or worktrees with uncertain ownership. This can include worktrees
from an earlier Unity version.

Solve and Autoformalize run an optional retrospective in a separate
worktree. After the attempt, Unity checks the accepted inputs and report
again before it marks the run complete.

| Command | Flags | What it does |
|---|---|---|
| `unity autoformalize` | `--continue` | whole paper/book (in `.unity/source/`) → Lean, faithfully |
| `unity formalize` | `--targets <scope>`, `--continue` | formalize source material into an existing project's gaps |
| `unity prove` | `--targets <scope>`, `--continue` | fill in the project's `sorry`s and `axiom`s |
| `unity solve` | `--continue` | solve a natural-language problem from `UNITY.md`, then formalize the proof |
| `unity create` | `--continue` | build a Lean library from a natural-language description in `UNITY.md` |
| `unity verify` | `--targets <scope>`, `--continue` | program verification: model code from `.unity/source/`, prove properties |
| `unity bump [version]` | `--dependency NAME=REV`, `--project-scope build\|all`, `--module NAME`, `--lake-option=-Kkey=value`, `--continue` | compiler-driven migration to an exact Lean version; version is required for a fresh run |
| `unity optimize <metric>` | `--targets <scope>`, `--continue` | improve Lean code w.r.t. a metric (`length`, `modularity`, ...) |
| `unity new <project>` / `unity init` | `new` accepts `--version` and `--math` | Select Lean before project creation or initialize an existing project. |
| `unity agent` / `unity doctor` | `doctor` accepts `--check-only` | Start the primary agent or check the local installation. |
| `unity capture -- <command>` | — | Save large output in `.unity/artifacts/`. |
| `unity version` / `unity help` | `version` accepts `--json` | Show the revision and verification formats or show command limits and recovery steps. |
| `unity serve` | `--port <n>` (default 8080) | **the control center** (see Quick start) |
| `unity mcp <server> <tool> [json]` | — | call any agent MCP tool from the shell (e.g. `unity mcp unity-forum forum_stats '{}'`) |
| `unity source add <path>` / `remove <name>` / `list` | `add` accepts `--replace` | manage source material in `.unity/source/` |
| `unity metric add\|modify\|remove <name>` / `move <file>` / `list` | — | manage optimization metrics in `.unity/metrics/` |
| `unity reset` / `unity clean` | `reset` accepts `--restore ID` | List and back up the global library or its malformed entries before removal. |
| `unity complete` | — | remove Unity artifacts from a finished project |
| `unity update` / `unity uninstall` | — | manage the installation |

`--targets` narrows a run's scope (default: everything in scope). For `prove`, pass exact unresolved declaration names or Lean file paths, separated by commas or newlines; its target DAG is extracted mechanically rather than interpreted by a model. `--continue` re-orients from the previous run's state before continuing. The dashboard selects the saved run for this command. Open the run dialog again if the checkpoint changes. Except for `formalize`, fresh (non-`--continue`) runs start with a bootstrap step that adds LeanArchitect when a toolchain-matching release exists. Formalize keeps the existing project's dependencies and configuration unchanged.

### Local checks and recovery

Use `unity doctor --check-only` to inspect the roster, toolchain, Git worktrees,
project records and verification tools without a provider call. Interactive
sessions require a Claude Code or Codex primary agent. Automated Codex
sessions deny requests for additional permissions. A confirmed quota limit
stops the run. Check the account before you continue. A provider failure
does not count as a failed mathematical attempt. The run log distinguishes
empty success from an invalid response.

Keep a project with saved work intact. Use `unity <command> --continue`
to resume it. Unity stops incompatible initialization. The source names
`SPEC.md`, `PROOF.tex` and `drafts/` are for generated files. Use
`unity source add <path> --replace` to replace a supplied entry. Unity saves
the old entry under `.unity/source-backups/` and prints a recovery command.
Replacement of a folder removes obsolete entries from the active copy.
Metric moves require a new destination. Optimize records the metric version
in `metric_sha256`.

Check the removal list before you confirm `unity clean` or `unity reset`.
Use `unity reset --restore ID` with the printed ID. Unity checks the copy
under `~/.unity/library-backups/` and stops if a destination has different
content. The copy remains available. Uninstall keeps project and library data.
After an update, check saved results again if the verification inputs changed
or compatibility is unknown.

Use the original JSON types for Unity tool arguments. For example, send an
integer offset as `1`. Unity rejects `true` and `"1"` for that argument.
Capture records omit command arguments. Captured output can still contain
sensitive text if the command prints it.

The dashboard uses compiled declarations for the main tree when the local
build files are current. It marks a text scan as provisional. Bump and
Optimize use source ranges to assign work. Their existing build and review
checks still apply.

## Run measurements

Each of the eight pipelines writes a local record in
`.unity/logs/measure/<command>/<run-id>/`. A fresh command starts a new record.
`--continue` adds an invocation to the latest run of that command. If Unity
rejects a fresh start before work begins, its record stays separate from the
run that you can continue. Use the Python environment that
contains Unity. Run the following commands in the project.

```bash
python -m unity.measure prove
python -m unity.measure prove --run-id "$RUN_ID"
```

The JSON report lists each invocation, worker call and provider attempt.
It gives the model, elapsed seconds, outcome, reported token counts and
charges. A retry starts another attempt. A new cumulative reading for the
same provider session replaces the previous reading. The run time is the
sum of invocation times. It excludes the interval between invocations.

- `cost_usd` is the total reported charge in dollars. `null` means unknown.
  `known_cost_usd` is the sum of available charges. A subtotal of zero does
  not establish that the run was free. Unity does not estimate missing prices.
- `history_complete` is false if the original run record is missing or an
  invocation or attempt did not finish. The report keeps the available data.
- `initial` and `final` identify the Git revisions, project inputs and saved
  decisions when available. Bump also identifies the source and owned target.
  Each invocation includes a hash of the installed Unity code and prompts.
- Measurement is separate from the budget record. A log error does not stop a
  pipeline. A missing or damaged record can prevent a complete report.

### Task selection and repair

Prove, Bump, Optimize, Solve, Formalize and Autoformalize order eligible
tasks before they assign new work. Create and Verify keep their existing
Forum assignments. A directed repair, review, claim or private workspace
keeps its existing protection.

Unity first compares the number of active workers on each task and the
priority group for the command. It then estimates the benefit of a task
from its checked results, the number of downstream tasks and, for Bump,
current compiler errors. It compares reported charges, worker time and
verification time separately. Missing data has neutral weight. Each
assignment since the first consideration or last selection increases
the waiting score. Equal scores retain the previous order.

The `scheduling` list in a measurement invocation records each ranked
selection and the available check times. A selection includes a task
hash, the agent, the number of eligible tasks and the reasons for the
score. Continuation uses the records from the same run. The score
estimates priority only. It cannot change a budget or approve work.

Unity gives repair instructions for recognized failures. For example,
an unknown identifier calls for a library search. Repeated tactic
failures call for a different proof method. A provider failure leaves
the work available for recovery. It does not count as a failed proof.
The existing provider retry limits and verification checks still apply.

### Verification evidence

When a command saves a decision, the report includes `evidence`. This record
identifies the original request, input files, Git revisions, dependencies,
Lean toolchain, package manifest and Unity implementation. It links the
decision to the checks, review and measurement record for that invocation.
Unity stores hashes in this record. It keeps the source text and proof
text out of the record. A missing value is `null`.

The report compares the record with the current project and Unity files.
The value of `evidence_status` is `current` for a match, `stale` for a
difference and `unknown` if the original record is unavailable. Check
`outcome` and `decision` separately. A stopped invocation can still have
a matching record from a previous decision. The comparison cannot approve
a result or replace a check.

### Changes after a merge

Prove keeps a worker and its claims active if the merge does not affect
its assignment. Unity checks the worker's base revision, private changes,
Lean imports and target dependencies. If the inputs changed or the scope
is uncertain, Unity saves the work before it updates the checkout.
Read the `worker_refreshed` event in the Prove state. The `recovery_ref`
field identifies saved commits and tracked changes. The `recovery_files`
field gives the path under `.unity/` for other saved files.

Optimize can keep an independent patch or receive it from a worker after
a merge. Unity checks the original commit and patch. It applies the patch
in a separate worktree at the current revision. It repeats the checks and
measurements. The new candidate identifies the previous candidate in
`replay_of`. The primary must select the new candidate before integration.
The original baseline, budgets and final review still apply.

### Dependency reports

For all eight commands, `python -m unity.measure` includes an `impact`
section. Each completed invocation can supply a dependency record.
`current` compares the last record with the project. The scope is
`unchanged`, `affected` or `full`. The report uses hashes for the task
identifiers and inputs. A change can affect a task through an old or a
new dependency. If the dependency data is incomplete, use a full check.
Create and Verify have project reviews only. They require a full check.

Each entry in `impact.current.checks` maps a task hash to checks and their
reasons. An empty task entry means that Unity detected no change for that
task. Checks cover statements, proofs, definition bodies (`computation`),
elaboration, builds, source material, review and Optimize measurements.
The prefix `dependency.` identifies an effect through another file or task.
The Lean source classification is an estimate. If there is no reliable
task list, Unity reports a full check with an empty map.

`comparisons` compares consecutive invocations of the same run. For tasks
that the prediction identifies as unaffected, Unity compares available
results from fresh checks. A `match` applies only to the compared tasks
and results. A `disagreement` identifies a different result. The value
is `unavailable` if there is no comparable result. A prediction cannot
skip a check or change the command decision.

### Reuse of successful checks

In an ordinary run, Unity can reuse two deterministic results within one invocation. For an
adopted declaration, Unity can reuse the type and definition check. It
checks the current proof dependencies and axioms separately. For a Prove
candidate, Unity can reuse a successful dependency check if every reachable
dependency, owner, edge and trust flag is the same.

Unity compares the full inputs from the current Lean inspection. Missing
inputs, failed checks and `--continue` require a new result. This rule
does not remove a build, Lean inspection, review, measurement or final
acceptance check. At the end of the invocation, Unity repeats each reused
check once. See `invocations[].reuse` for counts, input hashes and comparisons.
The value of `matches` is `true` for agreement, `false` for disagreement
and `null` if the check could not finish. The [Lean proof](docs/Reuse.lean)
states the assumptions for the rule. It covers the recorded declaration
inputs, reachable dependencies, invalidation and recovery. It assumes that
the inspector reports the current declarations and their dependencies.
It does not certify the inspector or the storage system.

In a prepared `reuse` study, the fresh check always determines the result.
Both conditions also check the proposed input record against the full
current inspection. The `fresh` condition makes no reuse proposals.
The `reuse` condition compares each eligible result with the last confirmed
success for the same check, task and input. If only the input changed,
Unity compares the new result with the last success for the task.
An incomplete input or an unknown revision cannot supply a proposal.

Unity identifies each candidate by its base commit and staged Git tree.
On continuation, Unity reads completed observation records for the same
project, run, trial, selection and implementation. An interruption before
publication cannot supply a new record. A failed check or a disagreement
between the recorded inputs and the current inspection cannot supply
new evidence. Unity stores hashes and outcomes in `invocations[].reuse_study`.
It does not store the inspected declarations in this record.

Read `reuse_study` in the captured result and in each condition's
`analysis` summary. A false acceptance is a proposed success that fails
the fresh check. A changed successful result is a separate disagreement.
An unnecessary invalidation means the input changed but the fresh result
still matched. It does not authorize Unity to skip a future check.
Rates use only completed comparisons. Missing evidence stays unknown.
The report measures lookup, fresh checking and comparison time separately.
Estimated gross savings sum the fresh check times for confirmed matches.
The estimate excludes builds, inspections, logging and other overhead.
The study performs all checks, so it cannot establish actual time savings.

During idle worker polls, Autoformalize and Formalize compare file details
and the Forum revision. They read the complete source after a change, on
the first poll after one second, and before an acceptance decision.

### Recovery after an interrupted merge

Prove, Solve, Autoformalize, Formalize, Bump and Optimize save a local
merge journal in their Forum directory. If an interruption occurs,
use `--continue` in the same project. Unity checks the saved candidate,
verification code, Git branch, commit, index and tracked files. It can
finish a verified merge without a second commit. It can also restore
an identified staged change and let the command retry the candidate.
If the evidence or checkout differs, Unity stops for inspection. Preserve
the journal and local changes until you identify the difference.

Create and Verify keep the primary agent in control of merges. Their
evidence identifies the review decision and its approval record.
Use `--continue` after an interruption during publication of a plan,
an approval or a result. Unity checks the saved files and the project
revision before it completes the interrupted operation.

Bump also checks the saved migration request, dependency changes and
initial plan during setup. Before Unity creates a worker directory, it
records the intended location, branch and starting revision. On
continuation, Unity checks ownership and the contents of the directory.
If a check cannot identify the work, Unity stops. Keep the files and
Git records for inspection.

### Optional independent check

The normal command and report never start a checker. To check a completed
result, put a trusted program and its arguments after `--check`. The checker
runs with your permissions in the project directory. It can execute project
code. Its result does not change Unity's decision or resume the pipeline.

```bash
python -m unity.measure prove --check python /path/to/unity/docs/check-lean.py /path/to/reference.json
```

For this [Prove example](docs/check-lean.py), prepare the reference outside
the project before the run. Include the original Git commit, the exact target
selection and each expected theorem. The example compiles the listed modules
from the recorded commit in a temporary directory. It checks theorem types
and their axiom dependencies with the same Lean kernel. It cannot establish
that the target list is complete. The script gives the reference format and
the limits on supported Lean declarations.

For any pipeline, the checker receives one JSON object on standard input
with `command`, `run_id`, `invocation_id`, `selection`, `initial`, `final` and
`outcome`. Hash the exact input bytes with SHA-256. Exit with code zero and
return one JSON object on standard output with exactly these three fields.

| Field | Value |
|---|---|
| `request_sha256` | Lowercase hexadecimal digest of the input bytes |
| `status` | `pass`, `fail` or `unknown` |
| `scope` | A description of the check in 1 to 160 printable characters |

Unity compares the current project and decision with the recorded result
before and after the check. A change invalidates the check. Only a pass
gives exit code zero for `--check`. The next report shows the last check
for that invocation under `independent`. A missing check or a stale result
has status `unknown`. The local records are not signed.

### Controlled trials

Leave `UNITY_TRIAL` unset for ordinary runs. To record a trial, save a JSON
file outside the project. Use the same study name, repository name, task
name and repetition number for each condition in a pair.

```json
{"study":"example","repository":"Lib","task":"Example.target","trial":1,"condition":"A"}
```

Start each trial with the same project inputs and initial Unity library.
Use the normal command and the roster for the condition. For example, run
the following command in a prepared project.

```sh
UNITY_TRIAL=/absolute/path/trial.json unity prove --targets All
```

Set the same variable for `--continue`. The trial uses a copy of
`~/.unity/library`, including learned strengths, skills and subagents.
Unity keeps the initial copy and a separate working copy for each
invocation in the run directory. Continuation starts from the initial
copy. It checks the original labels, settings, code and library digest.
Keep these private files out of public reports. The trial does not isolate
the process from the host file system or provider history.

To limit worker calls, add `"worker_call_limit": 40` to the trial file.
Use a positive integer. All roles and all continuations share this limit.
Unity reserves one call before dispatch. Failed and interrupted calls
use one reservation each. Provider retries within a call use the same
reservation. The provider limits stay in force. `quota` identifies a
provider limit. `allowance` identifies a local call or spending limit.
`accounting` means that Unity cannot confirm a count or a charge.
Check `provider_outcome` for the provider response. For example, the
provider can report a quota limit and omit the charge. Earlier records
can use `quota` for all three cases. Create and Verify also save their
decision in `terminal_outcome`. For example, `blocked` can occur with
`allowance`. The analysis counts these decisions per invocation.

For Bump, the trial records digests of the dependency pins, Lake options
and required checks. On continuation, omit these options or repeat the
original values. The report counts distinct source diagnostics from
current full builds in `distinct_diagnostics`. The earlier field
`root_errors` keeps this meaning. A repeated diagnostic counts once
across the trial. A clean build gives zero if there were no earlier errors.
For `probable_root_causes`, Unity groups errors that explicitly identify
the same missing module, package or qualified declaration. Check
`ungrouped_diagnostics`. If a diagnostic has no clear group or the
evidence is incomplete, the cause count stays unknown.

| Prove condition | Workers | Assignment | Discussion | After a merge |
|---|---:|---|---|---|
| A | 1 | Independent | Off | Save work and synchronize all |
| B | 4 | Independent | Off | Save work and synchronize all |
| C | 4 | Shared | Off | Save work and synchronize all |
| D | 4 | Shared | On | Save work and synchronize all |
| E | 4 | Shared | On | Keep independent work active |

The worker count includes the primary. Independent workers can start on
the same target and use the same method. Each sees its own proof records.
Shared assignment uses the scheduler and shared claims. In A through C,
the Forum tools and worker instructions omit discussion. The primary
can still inspect proof records for review. Project files, Git history
and the critic report remain accessible. The other seven commands use
the condition as a label. All commands keep their acceptance checks,
provider rules and budgets.

Collect a result before you change the project. Supply the number of
human edits if you know it. Only an explicit `--check` runs a checker.
Use a trusted program and reference. The capture command saves
`publication-<digest>.json` in the run directory and prints the same
record. Use `--run-id` to select a run. A successful export can contain a
failed or unknown check. Read `independent` and `alerts`.

```sh
python -m unity.publish capture prove --human-edits 0 --check python /path/to/unity/docs/check-lean.py /path/to/reference.json
```

The record identifies the original inputs, code, tools, prompts, roster,
settings and library. It includes the final revision, reported costs and
tokens, elapsed time, failed calls, interruptions and available resource
observations. The memory peak covers the controller process during its
lifetime. Build times include the Prove inspection build and the
controller builds for Bump and Optimize. Formalize, Autoformalize and
Solve use the times of new candidate checks. A check can include a
build. Do not add these times to estimate elapsed time. Missing values
stay unknown. The checker receives a digest of the trial
history, its own identity and the edit count. The record has a digest
for error detection. It has no signature.

Before a comparison, list all planned tasks, conditions and repetitions
in a separate file. For example, this plan requires ten results.

```json
{"study":"example","command":"prove","conditions":["A","B","C","D","E"],
 "tasks":[{"repository":"Lib","task":"Example.target"}],"trials":2}
```

```sh
python -m unity.publish compare plan.json results/publication-*.json
```

The report lists missing trials and check disagreements. A confirmed
autonomous result requires a current approval, a passing independent
check, a complete record and zero reported edits. The lower and upper
bounds count all unknown results as failures and successes respectively.
The denominator includes the missing trials.

Each paired difference is the right condition minus the left condition.
The comparison requires the same inputs, Unity build, checker and settings.
The report separates pairs with equal worker call limits (`equal_calls`)
from pairs with equal total Claude dollar limits (`equal_dollars`).
Equal call limits can give different costs. A missing cost stays unknown.
For Prove A, use the same model and reasoning settings as the other
condition. For a mixed team, use the name and settings of one team member.
The report marks these pairs with `mixed_team` and estimates the differences
separately. Other pairs require identical rosters. The report lists the
reasons for excluded pairs. Each measure uses only pairs with both
observations. Check the pair counts before you interpret the means.

Unity averages repetitions for each task, then tasks for each repository.
Each repository has equal weight. The 95 percent interval uses 2,000
bootstrap samples with a fixed random seed. For a study of one repository,
Unity samples the matched task means and reports `interval_unit` as
`task`. For a study of multiple repositories, Unity samples repository
means. Each measure requires at least two units for an interval. Repeated
trials of one task cannot supply a second task. Small samples can give
unstable estimates. The report does not change a pipeline decision.

To run the ten local change and recovery checks from a source checkout,
use the following command. The JSON report gives the scope of each check.
A missing test or toolchain gives an unknown result.

```sh
PYTHONPATH="$PWD:$PWD/tests" python tests/test_publication_changes.py
```

### Prepare a benchmark study

Use this optional procedure to fix the trial inputs before you start a
study. Existing trial files and comparison plans keep their previous
rules. Keep the study files outside the project. Use a new output
directory. Preparation reads local inputs. It does not start workers,
compile a project or contact a provider.

The example uses one Prove task, two conditions and three repetitions.
Each condition uses a roster file in the same format as `agents.yaml`.
Paths in the study file are relative to that file.

```json
{
  "study": "discussion", "command": "prove", "seed": 13,
  "conditions": ["C", "D"], "trials": 3, "worker_call_limit": 40,
  "rosters": {"C": "team.yaml", "D": "team.yaml"},
  "tasks": [{"repository": "Lib", "task": "goal", "project": "../Lib",
             "reference": "goal.json"}]
}
```

Supply exactly one allowance. Use `worker_call_limit` for equal calls.
For equal dollars use `budget_usd`. Each worker must then have a positive
Claude allowance and the sum must equal the study allowance. Only set
`"provider_comparison": true` for a planned change of provider or model.
The comparison marks this change. It can also include a change of Prove
condition. It cannot isolate the provider effect in that case.

For prepared Prove trials, C and D have the same proof instructions, tools
for proof work, assignments and synchronization rules. D also permits
discussion. Prepared D and E use the same instructions, discussion tools
and review steps. Only E keeps independent workers active after a merge.
Files on the host remain accessible. For Bump, supply any
nondefault inputs under `bump_options` in the task. Use lists of argument
values for `dependency_values`, `lake_options` and `required_checks`.
Each required check is a JSON string.

To compare one factor, set `comparison` in the study file. Use the two
labels in the specified order for `conditions`. Use the same labels as
keys in `rosters`. Give both conditions the same workers, strengths,
settings and allowance. Omit `provider_comparison`. Prove uses E for
both conditions.

| `comparison` | `conditions` | Commands | Difference |
|---|---|---|---|
| `scheduling` | `["fixed", "ranked"]` | All except Create and Verify | Use the controller order or rank tasks by progress, dependencies, resources and wait time. Both keep the load and priority rules. |
| `reuse` | `["fresh", "reuse"]` | Prove, Solve, Formalize, Autoformalize | Run fresh checks alone or compare reuse proposals with fresh checks. Both keep the final checks. |
| `learning` | `["frozen", "learned"]` | All eight | Use the original library or a library saved after earlier tasks. |

For `learning`, also set `"learned_library": "history"` to the directory
of the saved library. A relative path starts at the study file directory.
Preparation copies the original `~/.unity/library` and the saved library
into the private study directory. The contents must differ. Set explicit
worker strengths if the saved strengths differ. Keep both copies with
the plan. Unity checks both copies at each start and continuation.
Each invocation gets a separate working copy. The comparison records
which library was available. It cannot show which files a worker read.

Prepare one reference for each task. Use the exact original Git revision
and the selection from the command. Give each item a unique identifier.
Use opaque identifiers if a name could disclose a hidden test.

```json
{
  "command": "prove", "revision": "<full original Git commit>",
  "selection": {"targets": "All"},
  "items": [{"id": "t1", "kind": "theorem", "module": "Goal",
             "name": "goal", "type": "True"}]
}
```

| Command | Required item kinds | Additional fields |
|---|---|---|
| Prove | `theorem` | Give the module, full declaration name and proposition in `module`, `name` and `type`. |
| Formalize | `theorem`, `protected` | Give the original module and name for each protected declaration. |
| Solve and Autoformalize | `theorem`, `expert` | Describe the independent solution or source claim in `description`. Supply the expert finding separately. |
| Bump | `module`, `downstream` | List the required modules in build order. Give the module name in `module`. Supply a downstream Lean test or a separate finding. |
| Optimize | `protected`, `score` | Give a numeric `baseline` and a `direction` of `lower` or `higher`. Supply each independent candidate score separately. |
| Create | `consumer` | Give the absolute external Lean file `path` and its raw `sha256`. List the project `modules` in the reference. |
| Verify | `property`, `correspondence` | Use the theorem fields for each property. Supply the check of the program and model separately. |

For Lean checks, list any additional project `modules` in build order.
Use `imports` for the separate reference propositions. Use `libraries`
for trusted prebuilt library directories. Give each absolute `path` and
the `sha256` from `unity.core.validation._tree`. The Lean checker tests ownership,
kernel equality and axioms for the listed declarations. Give universe
names in order in the optional `level_params` list. To check a definition,
add an item with `kind` set to `definition`. Give its `id`, `module`,
`name`, expected `type` and expected `value`. The separate
`docs/check-lean.py` checker uses a `definitions` list. Keep all required
theorem targets.

For Bump, use separate `original` and `target` lists in `libraries`.
Identify each local library by its absolute path and hash. To request
a build, give the absolute external `path` and raw `sha256` of a trusted
Lean file in a `downstream` item. The file must import a project module.
Unity checks it against both revisions. If the original passes and the
migration breaks the test, the result is `fail`. Missing dependencies
or an inconclusive original check give `unknown`. A finding cannot
replace a requested build.

For Autoformalize, add a `claim` item for each independent source claim.
Include claims without labels. Keep the required expert check.

```json
{"id":"c1","kind":"claim","source_ref":"source:paper.md","sha256":"<file hash>","location":"L2-L3","excerpt":"Every finite set is bounded.","scope":"target"}
```

Use `target`, `reference` or `excluded` for the scope. The excerpt must
occur once in the specified lines. Unity compares the claim with the
final plan. For a figure, set `nontext` to `true`. Give the location
and description from the plan and an expert finding for the claim ID.

```sh
python -m unity.publish prepare study.json prepared
```

Keep the original `prepared/plan.json` and its numbered trial files.
Use the printed order. Unity checks each number against its place in the
plan. It does not start or schedule the trials. For each trial, restore
the specified initial inputs, learning state and roster. Run the ordinary
command with the numbered file. Use the same file for continuation.
With `--continue`, Unity restores omitted selection options from the first
invocation. It rejects an explicit change, even if you give the default value.
For Optimize, supply the original metric name.
Collect the result before you change the project.

```sh
UNITY_TRIAL=/study/prepared/trial-00001.json unity prove --targets All
python -m unity.publish capture prove --plan /study/prepared/plan.json --human-edits 0 --check-reference /study/goal.json
python -m unity.publish compare /study/prepared/plan.json /study/results/publication-*.json
```

Collect the saved publication records in the results directory before
comparison. Only use `--check-reference` for trusted Lean inputs. This
explicit check can execute Lean code. It builds in temporary directories
with the installed compiler. It does not run the target software for
Verify. Unity binds the reference bytes and the item results to the
study and the final revision. An independent result cannot change
pipeline acceptance. Local hashes detect changes. They are unsigned.

For separate findings, add `--evidence /study/findings.json` to capture.
Use the SHA-256 of the original reference bytes and the final Git revision.
For each external item, give `id`, `kind` and `status` (`pass`, `fail` or
`unknown`). Add `reviewer` and `reason` for expert, downstream and
correspondence findings. Add a numeric `candidate` for a score. These are
reported observations. Unity cannot authenticate their author.

```json
{"reference_sha256":"<reference digest>", "revision":"<full final Git commit>",
 "items":[{"id":"e1","kind":"expert","status":"pass","reviewer":"reviewer-2",
           "reason":"The argument covers the listed claim and all assumptions."}]}
```

To compare two versions of a statement, add a private reference item.

```json
{"id":"r1","kind":"review_pair","prompt":"Check the claim for natural numbers.","original":"n + 0 = n","changed":"n + 1 = n"}
```

Give the reviewer only the numbered `reviews-00001.json` file for the
task. Keep the reference and plan private. Use each exact case ID in
a `review` finding. Include the reviewer, reason and decision in
`reviewer`, `reason` and `status`. The report shows missed changes,
false rejections and missing decisions in `paired_reviews`.

To test reviewer accuracy, include optional `review` items with an
`expected` decision of `pass` or `fail` in the reference. Supply actual
decisions in the findings. The report separates detection of invalid
claims, false rejections and missing decisions. Calibration does not
change the independent decision. Cost per confirmed theorem includes
failed runs. It stays unknown if a cost or outcome is missing, or if
there is no confirmed theorem.

A prepared trial samples the memory of the controller and visible child
processes. The sum of resident sizes can count shared pages more than
once. Short processes can escape sampling. Check the coverage and sample
counts. Build and verification times can overlap. Recovery time measures
controller work after an interruption. Interrupted worker time includes
work that the worker might recover. The retained success rate uses only
checked candidates. See each invocation for the observation scope,
incomplete operations and unchecked candidates.

For repeated Optimize measurements, set a task field such as
`"timing":{"pairs":4,"program":["/absolute/path/to/trusted-timer"]}`.
Use at least two pairs. Append `--time-command /absolute/path/to/trusted-timer`
as the last capture option to run that exact program. Use absolute paths
for file arguments. The timer must return zero for a valid measurement.
Unity measures elapsed seconds in a fresh Git archive and then in the
same directory with the build products. The baseline and candidate run
first in alternate pairs. The report gives the samples and separate
cold and warm differences, candidate minus baseline. Failed or missing
measurements do not enter the median. Host caches and system load remain
shared. Only use this option for trusted projects and programs.

### Analyze a controlled study

Use the original plan and the saved publication records. The command
reads these files only. It does not start workers, run a checker or
change a pipeline decision.

```sh
python -m unity.publish analyze /study/prepared/plan.json /study/results/publication-*.json
```

The report keeps the fields from `compare`. It adds an `analysis` section
to each condition in `summary` and to each pair of conditions in `contrasts`.

- Start with `missing`, `alerts` and the reasons in `excluded`. An absent
  trial, a failed check and an unknown check have different meanings.
  The independent decision is separate from completion and from the
  count of confirmed results without human edits.
- The condition summary describes all supplied records, including records
  excluded from a comparison. Each measurement gives the number observed,
  the number missing and the median. The retained success rate in
  `retained.pass_rate` uses all checked candidates with known results.
  A trial with no checked candidate has no rate.
- Use the contrasts to compare conditions. Each contrast uses only
  matched trials and keeps the original allowance and team groups.
  `analysis.matched` counts matched pairs before the measurement checks.
  `analysis.missing` counts otherwise eligible pairs with an unavailable
  observation for each measure. Check `pairs` for each estimate. Differences
  are the right condition minus the left condition. The report uses the
  same task and repository weights and the same uncertainty calculation
  as `compare`.
- A failed provider attempt can be followed by a successful call. Check
  the separate counts. The report excludes incomplete operation times
  and partial memory samples from the corresponding estimates. It uses
  the largest simultaneous memory sample across invocations. Do not add
  the separate controller and child process peaks.
- For Optimize, `timing` lists the observed differences in seconds and the
  missing pair counts for cold and warm tests separately. Each difference
  is the final time minus the initial time. The contrast compares the
  median differences for each matched trial. Only tasks with planned
  timing contribute to timing coverage.

The command accepts earlier comparison plans. Fields absent from earlier
records remain unknown. A report cannot establish the accuracy of the
original observations or the identity of an external reviewer.

## Roster Configuration

Your roster lives in `.unity/agents.yaml` — one entry per agent. The easiest way to build it is the agents tab in the webview (presets + a form), but here's what the fields mean if you're filling them in yourself:

| Field | What it is |
|---|---|
| `name` | the agent's name (each agent needs a unique one) |
| `model` | the model this agent runs (e.g. `claude-opus-4-6`, `gpt-5.5-codex`, `qwen/qwen3-coder:free`) |
| `backend` | which API the agent speaks: `anthropic` (Claude Code runtime) or `openai` (Codex runtime) |
| `primary` | `true` marks this agent as the primary (defaults to the first agent) |
| `budget` | Optional USD limit for each named Claude agent in a pipeline run (`anthropic` or `claude_code`). |
| `base_url` | a custom endpoint, for providers like OpenRouter, FreeInference, or a self-hosted vLLM server (optional) |
| `api_key` / `auth_token` | credentials for the model (optional — see below); `${VAR}` references resolve from your environment or `.unity/.env` |

Unity gives each Claude session the remaining allowance for that agent. It uses the costs that the SDK reports, including costs for failed turns. The SDK can finish a turn above the limit. Unity blocks further calls when the agent uses its allowance.

Keep `.unity/logs/<command>-budget.json`, its lock file and the measurement
directory for the run. The first call with a budget starts a cost record.
The file `.unity/logs/measure/<command>/<run-id>/claude-budget.json` records
each agent's original limit and charges. A higher limit in the roster cannot
increase that allowance on continuation.

If totals are missing or differ, Unity can restore them from complete
measurements that agree with the run record. If Unity cannot verify a charge
or the original limit, it blocks the next paid call. This can affect older
runs. Check the provider account before you start a new run.

The **primary** agent leads the run: it prepares context on continuations, acts as the critic, merges consensus results, and writes the retrospective — so make it your strongest model.

A few rules of thumb for credentials:
- **No credentials at all?** The agent rides your local subscription login — `claude` login for `anthropic` agents, `codex login` for `openai` agents. This is the cheapest way to get started!
- **`openai` agents with a custom `base_url`** (OpenRouter, FreeInference, vLLM, ...) need an `api_key`, and the endpoint must speak the OpenAI Responses API (all three of those do).
- **`anthropic` agents** take `api_key`/`auth_token`/`base_url` (they map to the `ANTHROPIC_*` env vars) — notably, Claude models through OpenRouter go on the `anthropic` backend with your OpenRouter key as the `auth_token`.

You may also set `strength` (a capability tier used for chunk allocation) on any agent, but you usually shouldn't: Unity learns per-model strengths automatically across runs (autostrength) and an explicit value just overrides the learned one.

Here's a full example showing every setup the presets cover:

```yaml
agents:
- name: Ada                    # Claude via your Claude Code subscription
  model: claude-opus-4-6
  backend: anthropic
  primary: true
  budget: 10

- name: Grace                  # Claude via an Anthropic API key
  model: claude-sonnet-5
  backend: anthropic
  api_key: ${ANTHROPIC_API_KEY}
  budget: 5

- name: Kurt                   # Codex via your ChatGPT/Codex subscription
  model: gpt-5.5-codex
  backend: openai

- name: Nova                   # Google Antigravity subscription (`agy` login;
  model: gemini-3.1-pro-high   #  Gemini pool and Claude/GPT pool — see `agy models`)
  backend: antigravity

- name: Karl                   # Codex via an OpenAI API key
  model: gpt-5.5-codex
  backend: openai
  api_key: ${OPENAI_API_KEY}

- name: Emmy                   # Claude through OpenRouter
  model: anthropic/claude-sonnet-5
  backend: anthropic
  base_url: https://openrouter.ai/api
  auth_token: ${OPENROUTER_API_KEY}

- name: Alan                   # any non-Claude OpenRouter model
  model: qwen/qwen3-coder:free
  backend: openai
  base_url: https://openrouter.ai/api/v1
  api_key: ${OPENROUTER_API_KEY}

- name: Sophie                 # FreeInference
  model: deepseek-v4-flash
  backend: openai
  base_url: https://freeinference.org/v1
  api_key: ${FREEINFERENCE_API_KEY}

- name: Henri                  # a self-hosted vLLM server
  model: leanstral-24b
  backend: openai
  base_url: http://localhost:8004/v1
  api_key: unity
```

Mixed rosters are the point: mark your strongest model as the primary and fill the swarm out with cheap or free workers!

## Webview Page Descriptions

- **overview** — the home page: the current run status (idle, or the running command and its phase), your agents with what each one is working on right now, open obstacles & questions, and recent decisions. It auto-refreshes while a run is going, so this is the page to sit on.
- **blueprint** — the actual Lean structure of your project: every declaration with its proof status (green = verified, yellow = complete but resting on a `sorry`, red = `sorry`, orange = `axiom`), filterable, with a list view and a dependency-graph view. Click any declaration to see its signature, source, and the chunk it belongs to. Statuses are kernel-verified when the project builds (you'll see a `kernel-verified` chip) and fall back to a textual approximation when it doesn't.
- **forum** — the agents' shared workspace, as threads: claims, results, obstacles, questions, decisions, endorsements. The `graph view` button shows the same posts as a reply graph.
- **chunks** — the run's chunk DAG (how the agents split up the work), colored by status: merged, active, pending, blocked. Click a node for its details.
- **agents** — your roster (see [Roster Configuration](#roster-configuration)). Add agents from presets or the `new` button, set one as primary, and edit the raw yaml directly if you prefer — the form and the yaml stay in sync.
- **prompt** — `UNITY.md`, the specialized instructions that go to every agent. State your goal or any constraints here.
- **sources** — the documents your agents work from (papers to formalize, code to verify, reference material). Upload, edit, or remove them here; they land in `.unity/source/`.
- **metrics** — the optimization metrics for `optimize` runs. Edit the built-ins, create your own, and set one as active.
- **logs** — every run's timestamped log, with phase delimiters. The live run's log tails automatically.
- **⚙ (settings)** — max attempts, the Lean LSP port, and your Axle / Aristotle Agent API keys.
- **run** — hover to pick a command, fill in the options (targets, metric, version — whatever that command takes), and start. While a run is going the button becomes a `stop` button: one press asks the agents to finish their current turn and wind down safely; a second press force-kills the run.

## Configuration

- `.unity/.env` — run flags: `MAX_ATTEMPTS` (cap on solving, formalization, and critic loop retries;
  blank/unset = indefinite),
  `RETROSPECTIVE=false` (skip prove/solve retrospectives), `UNITY_SOLVE_REVIEW_QUORUM` (independent
  approvals required for an informal solution), `UNITY_FORUM_BRIEF=off` (disable workspace-brief
  injection), and optional service keys (`AXLE_API_KEY`,
  `ARISTOTLE_API_KEY`) that unlock extra agent tools.
- `.unity/agents.yaml` — the roster (see [Roster Configuration](#roster-configuration)). Per-agent
  credentials (`api_key` / `auth_token` / `base_url`) live here, not in `.env`; `${VAR}` references
  are resolved from the environment. Only `openai` agents with a custom `base_url` require an
  `api_key` — with no credentials, an agent rides your subscription login.
- `~/.unity/library/` — the global library (tactics, lemmas, references, skills, subagents) that
  every agent sees and the retrospective phase grows across runs.
