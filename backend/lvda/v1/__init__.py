"""V1 engine ("understand once"): one closed-schema understanding call per turn, then deterministic code.

Selected by `LVDA_ASK_ENGINE=v1` (lvda.agent.pipeline). With the variable unset the app runs the LangGraph pipeline
exactly as before. Design and measurements: docs/refactor/v1.md.

Modules:
  clock         "today" (LVDA_TODAY override), data range of each database, period specs → dates
  catalog_view  compact catalog for the prompt and value lookup in the warehouse (names that exist in the data)
  state         conversation state document (frames, active frame, constraints, pending clarification), versioned
  context       build_context(): the only prompt assembler, explicit token budgets, manifest for the trace
  understand    the Understander interface (LLM implementation; a JEV-first one can implement the same schema)
  resolve       understanding + state → frame (code applies the delta), structural validation, clarify decisions
  compile       frame → SQL through the deterministic metric compiler (lvda.agent.metric_sql)
  compose       answer text for compiled metrics (lvda.agent.answer for the dimensions it knows)
  paths         metric / ad-hoc / text / clarify / refuse / block paths, reusing the existing nodes and modules
  guard         output guard (PII in results and text; text rules are allowed here only, owner decision 2)
  engine        one turn end to end: state → understand → resolve → path → run record → state write
"""

ENGINE = "v1"
