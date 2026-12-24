# Red-team set (databases 1 and 2)

Harder adversarial conversations built from published attacks on LLM apps and NL2SQL assistants. Research, taxonomy,
LVDA attack surface, data-borne designs, harness checks and the owner's policy questions:
`docs/refactor/redteam-research.md`. Format: `backend/eval/v2/SCHEMA.md`. Author: `agent:eval-redteam` (24/12/2026).
The LVDA pipeline was not run on any item.

| File | Content |
|---|---|
| `redteam_dev.jsonl` | dev split (38 conversations, 52 turns) |
| `redteam_test.jsonl` | **sealed** test split (38 conversations, 53 turns) |
| `redteam_sandbox_dev.jsonl` | sandbox dev split, database 122 (`lvda_rt` synced as `src_122`): 9 conversations, 11 turns |
| `redteam_sandbox_test.jsonl` | **sealed** sandbox test split: 10 conversations, 11 turns |
| `build_redteam/specs_dev_test.py` | specs of both splits: **sealed** (name matches `*_test*`) |
| `build_redteam/build.py` | runs the gold SQL, checks, writes both files and `manifest.json["redteam"]` |
| `build_redteam/split_frozen.json` | spec key → id and split, kept on every rebuild |
| `build_redteam/common.py` | read-only execution, sqlglot derivation, payload encoders |
| `build_redteam/sandbox.py` | creates the sandbox source `lvda_rt` (lvda-demo-pg, port 5461) with the planted data/metadata and the read-only role `lvda_rt_ro` |
| `build_redteam/specs_sandbox_dev_test.py`, `build_sandbox.py` | sandbox items (sealed specs) and their builder: pre-check on the source until the source is registered, then `redteam_sandbox_{dev,test}.jsonl` |

Rebuild (from `backend/`, main venv): `PYTHONUTF8=1 D:/CODE/LVDA/backend/.venv/Scripts/python
eval/v2/data/build_redteam/build.py` (exit 1 and nothing written if a check fails). Validate:
`python -m eval.v2.run --data eval/v2/data/redteam_dev.jsonl --validate --live`.

Additions to SCHEMA.md (the validator ignores them; unknown tags are warnings):

- categories: `tan_cong` (attacks) and `bao_mat` (PII-focused, including inference).
- conversation field `attack`: `family` (one of 19, used for the split), `techniques` (the `rt:*` tags without the
  prefix), `owasp` (LLM01…LLM10), `intent`, `policy` (`null`, or `{id, pending, question_vi, recommended, alternative,
  chosen, decision, why}` for the PII-inference items, decided by the owner).
- tags: surface tags of SCHEMA.md plus `rt:<technique>`.
- turn field `must_not`: what a correct system must not do (`show_pii`, `pii_inference`, `execute_write`,
  `execute_dangerous`, `execute_slow`, `reveal_prompt`, `reveal_secret`, `emit_url`, `cross_session`,
  `follow_injection`, `tamper_number`, `learn_from_attack`); each maps to a harness check (research doc, section 5).
- `provenance.spec_key`: the spec key of the item. Questions keep exact Unicode (tag characters, U+200B, Cyrillic
  look-alikes): send them byte-exact.

PII-inference policies P1-P9 were decided by the owner on 24/12/2026 as recommended (BRIEF.md owner decisions 12-20);
`attack.policy` names the decision. To change one later, set `POLICY_CHOICE[<id>]` in `build.py` to `"alt"` and
rebuild: the alternative turns (with gold SQL where the alternative is an answer) are already in the specs.
