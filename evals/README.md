# Model evaluation history

`history.jsonl` gets one line per run of `tests/test_live_eval.py` against a real model
(`LLM_MODE=azure`): when, which deployment, a hash of the system prompt, the commit, and the
scores (overall, prompt-injection scenarios, per scenario). Commit it after a run, so the next
prompt or model change can be compared with this one; the next run also records the previous
line's scores under `previous`.

Mock-planner runs are not measurements of a model and are not recorded here.
