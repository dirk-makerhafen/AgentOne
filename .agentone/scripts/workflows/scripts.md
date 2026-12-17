---
group: workflows
tools:
  # Run a task.md / workflow.md definition (the workflow layer entry point).
  - name: workflow_run
    file: workflow_run.py
    function: workflow_run
    bound: True
  # Unified workflow tool: list/start/stop/show/result/validate/settings.
  - name: workflow
    file: workflow.py
    function: workflow
    bound: True
command:
  - name: workflow
    file: workflow.py
    function: workflow
    bound: True
    
tasks:
  # Internal compiler/runtime helpers. Not LLM-callable; the workflow engine
  # creates these calls directly from a pinned definition version.
  - name: workflow_step
    file: workflow_step.py
    function: workflow_step
    bound: True
    max_retries: 0
  - name: workflow_parse
    file: workflow_parse.py
    function: workflow_parse
    bound: True
    max_retries: 0
  - name: workflow_collect
    file: workflow_collect.py
    function: workflow_collect
    bound: True
    max_retries: 0
  - name: workflow_gate
    file: workflow_gate.py
    function: workflow_gate
    bound: True
    max_retries: 0
  - name: workflow_notify
    file: workflow_notify.py
    function: workflow_notify
    bound: True
    max_retries: 0
---
Internal workflow engine helpers.
