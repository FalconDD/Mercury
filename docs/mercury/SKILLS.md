# Mercury procedural learning (skills)

**Status:** implemented and verified in the isolated Mercury environment on 2026-12-17 (JST); not cut over.

## Capability

Mercury owns its own procedural skill library under
`~/.local/share/mercury/skills` (separate from Mycelium experiential memory and
from the live Hermes skill tree). `mercury/skills.py::SkillLibrary` implements:

- **Discover:** `skills_list` / `/skills` lists active skills only; `.archive`,
  `.curator_backups`, `.hub`, `.locks`, `.git` and other dot-directories are
  excluded (Hermes live active count 39; Mercury 40 after the deliberate
  rollback procedure below).
- **Retrieve:** `skill_view` / `/skill <name> <request>` loads a skill's
  `SKILL.md` or a supporting file with path containment checks.
- **Execute:** `/skill <name> <request>` injects the skill text into an
  ordinary Mercury chat turn (explicit invocation). The model may also call
  `skill_view` during chat when relevant; invocation itself is read-only.
- **Create / improve:** one explicit model tool, `skill_manage`
  (`create`, `update`, `patch`, `write_file`, `remove_file`). Every mutation
  validates name/frontmatter/size/scope, rejects credential-like content,
  requires a concrete `rationale`, `evidence` and `authorization_reference`,
  writes to the Mercury skill tree, and records a reversible before/after
  snapshot plus unified diff in
  `~/.local/share/mercury/skill-history/<revision>/` (0600/0700). `update`
  rejects a no-op; `patch` demands an exact match unless `replace_all`.
- **Deliberately improve / rollback:** `python -m mercury.skills history|show|rollback <revision>`;
  rollback itself is snapshotted.

## Where decisions are made, and what is removed

- The only automatic decision point is the model choosing `skill_manage` in a
  commissioned turn; the operator can call the CLI rollback. There is **no**
  curator, background review, usage counter, creation nudge or automatic
  hook that edits skills. For the Mercury gateway,
  `gateway/run.py::_housekeeping_curator` and
  `gateway/run_bootstrap.py::_sync_skills` are explicitly inert when
  `MERCURY_CHAT_ENABLED=1`; `hermes_cli/config.py::_ensure_default_soul_md`
  does not seed a persona file in Mercury's runtime home.
- The system prompt states the criterion: a successful skill invocation
  **never** requires a skill edit; learning from an experience belongs in
  Mycelium with no procedural change. Editing is reserved for a demonstrated
  procedural defect, missing capability, recurring obstacle, obsolete
  instruction or verified reliability improvement, with explicit user
  authorization. Skill text is procedural guidance, not scope-expanding
  authorization.

## Verification evidence

- Unit/integration suite: `tests.test_mercury_skills` (discovery excludes
  archive/curator backups; read-only view leaves bytes and history untouched;
  missing rationale/evidence/authorization rejected; create/update/patch/
  support-file changes produce diffs and reversible rollback; secret-like
  content rejected; prompt criterion and tool schema checked; gateway
  `/skills` and `/skill` commands checked).
- **Invocation without mutation (live):** `/skills` returned 39 active skills;
  `/skill mind-reading Search Ninereeds project memories for anything about
  helmet bases...` returned a sourced Ninereeds answer; after the turn the
  skill tree had **zero** changed files and **zero** new history revisions.
- **Justified procedural improvement (live, via `skill_manage`):**
  - `mercury` patch revision `20261217T134415Z-5b874c1a` replaced the obsolete
    per-card conversation mapping instruction with verified UID continuation
    semantics and added the skill-lifecycle criterion.
  - `mercury` reference update revision `20261217T134421Z-2bcb567d` updated
    `references/core-cards.md` to the same UID semantics.
  - New skill `mercury-cutover-rollback` created revision
    `20261217T134741Z-1aa2fa11` after the rollback script was tested.
  - All three require rationale/evidence/authorization and are reversible
    from the history snapshots.

## Limits

- Skill bodies are loaded into the current chat turn; there is no hot
  mid-turn reloading of a skill file after an edit in the same turn.
- Skill history is local to Mercury; syncing a manual copy from live Hermes
  is an operator action and is not itself a `skill_manage` revision.
- `archive`/hard-delete is intentionally not exposed to the model; the only
  cross-skill deletion path is operator-side filesystem management
  (Hermes' archive semantics remain available in the preserved Hermes tree).
