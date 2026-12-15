"""``python3 -m efficiency`` — score a cohort of sessions on cost against outcome.

This is the on-demand half of the cost-efficiency evaluator. The evaluator itself is a
code-based AgentCore custom evaluator (``tools/cost_efficiency/handler.py``, created by
``python3 -m deploy apply``); this package is what drives it:

1. ``spans.py``    read the cohort's spans out of CloudWatch, one explicit window;
2. ``outcomes.py`` read each session's ``Builtin.GoalSuccessRate`` result;
3. ``metric.py``   derive the cohort baseline and the cohort's cost per successful session;
4. one ``Evaluate`` call per session, carrying that session's outcome and the baseline;
5. ``report.py``   print the table, and the ruler the labels were measured with.

Why on demand rather than attached to an online evaluation config, which the API also
supports: Runtime compute is written after the agent's machine stops and arrives about 15
to 35 minutes after the session ends, so a score fired at the session timeout sees an
inference-only figure; only online evaluations count toward agent cost; and the outcome
score has to be final before efficiency can be judged, which only on demand can order.
The measured figures behind those three reasons are in ``deploy/efficiency.py``.

Every module here is a pure function of the records it is given except ``spans.py`` and
``outcomes.py``, which are the only two that talk to AWS — and both take an injectable
reader, so the whole report is reproducible offline from a saved window.
"""
