1. Domain Definitions

Example:

Evidence Domain

Responsible for:

observed filesystem facts
metadata extraction
fingerprints
scan provenance

Cannot:

generate destructive operations automatically
2. Authority Definitions

Example:

Domain	Authority Type
Evidence	observed truth
Identity	derived reasoning
Operations	operator intent
Audit	historical truth
3. Recomputability Rules

This is critical.

Example:

Artifact	Recomputable
alias_pairs	yes
clusters	yes
actions	NO
export plans	maybe
migration history	NO

This distinction prevents future disasters.

4. Dependency Direction Rules

THIS IS MASSIVE.

Example:

Evidence → Identity
Evidence → Curation
Identity → Suggestions
Operations → Execution
Audit ← everything

Forbidden flows:

Identity X→ Operations
Evidence X→ Execution

This is constitutional architecture.

5. Stability Tiers

Example:

Tier	Meaning
Tier 1	sacred operational core
Tier 2	stable subsystem
Tier 3	recomputable derived
Tier 4	experimental

This helps future migrations enormously.

6. Naming Semantics

This is subtle but important.

Example:

“analyze” vs “scan”
“plan” vs “apply”
“quarantine” vs “delete”

Pedro already has strong vocabulary discipline.

Formalize it.

Vocabulary shapes architecture.