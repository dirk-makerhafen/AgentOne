---
group: subagents
tools:
  # Create or reuse a named background subsession
  - name: start_subsession
    file: start_subsession.py
    function: start_subsession
    bound: True

  # Stop/mark a subsession as inactive
  - name: stop_subsession
    file: stop_subsession.py
    function: stop_subsession
    bound: True

  # Consolidated control surface: list/get/send/stop
  - name: subagents
    file: subagents.py
    function: subagents
    bound: True

  # Send a message to a named subsession (deprecated: use subagents/await_subtask)
  - name: message_subsession
    file: message_subsession.py
    function: message_subsession
    bound: True

  # Wait for and claim one durable subagent delivery
  - name: await_subtask
    file: await_subtask.py
    function: await_subtask
    bound: True

  # Deprecated alias for await_subtask(sessionname=...)
  - name: await_subsession
    file: await_subsession.py
    function: await_subsession
    bound: True

  # List all subsessions owned by the current session
  - name: list_subsessions
    file: list_subsessions.py
    function: list_subsessions
    bound: True

  # Fork yourself as a child session to do a one-off task
  - name: spawn_subtask
    file: spawn_subtask.py
    function: spawn_subtask
    bound: True

  # Delegate a one-off task to a named agent (new or existing session)
  - name: delegate_task
    file: delegate_task.py
    function: delegate_task
    bound: True

  # List agents available for delegation
  - name: get_available_agents
    file: get_available_agents.py
    function: get_available_agents
    bound: True

  # List framework-internal assistants (hidden from get_available_agents)
  - name: list_assistants
    file: list_assistants.py
    function: list_assistants
    bound: True

  # Send a task to a framework-internal assistant (blocking)
  - name: call_assistant
    file: call_assistant.py
    function: call_assistant
    bound: True
    
  - name: llm_query
    file: call_llm_direct.py
    function: llm_query
    bound: True


tasks:
  - name: call_llm_direct
    file: call_llm_direct.py
    function: call_llm_direct
    bound: True
    max_retries: 3
    retry_delay: 60

  # Internal — admits a subagent result through the durable marker rail
  - name: ingest_subagent_result
    file: ingest_subagent_result.py
    function: ingest_subagent_result
    bound: True
---
