# User guide

## Getting started

Open AgentOne in your browser at the URL where it's hosted (default: `http://localhost:8000`). If authentication is enabled, log in with your credentials. On first visit, the onboarding overlay may guide you through initial setup.

### Interface layout

```
┌──────────────────────────────────────────────────────────────┐
│  Title Bar                                                    │
├────┬──────────┬───────────────────────────────┬───────────────┤
│    │ Project  │                               │               │
│ R  │ Selector │     Main Panel (tabs)         │  Right Panel  │
│ a  ├──────────┤                               │  (session,    │
│ i  │ Sidebar  │  Chat / Settings / Agent /    │   tasks,      │
│ l  │ Panels   │  Project / Workspace / ...    │   workspace,  │
│    │          │                               │   subagents,  │
│    │          │                               │   terminals)  │
│    │ Chats    │                               │               │
│    │ Agents   │                               │               │
│    │ Skills   │                               │               │
│    │ ...      │                               │               │
├────┴──────────┴───────────────────────────────┴───────────────┤
│  Status Bar (optional)                                         │
└──────────────────────────────────────────────────────────────┘
```

The interface has four main zones:

| Zone | Purpose |
|---|---|
| **Rail** (left icon strip) | Switch between sidebar panels: Chats, Cron, Data Flows, Work Items, Agents, Projects, Workspaces, Skills, Memory, Todos, Insights, Logs, Settings |
| **Sidebar** | Lists items for the selected panel: sessions, agents, skills, cron jobs, etc. |
| **Main panel** | Primary workspace — opens tabs for chatting, editing settings, viewing agent details, etc. |
| **Right panel** | Contextual details about the active selection: session info, task calls, workspace files, subagents, terminals |

---

## Chat

The chat panel is the primary interface for interacting with AI agents.

### Starting a conversation

1. Click the **Chats** icon in the rail (or ensure it's selected in the sidebar)
2. Click **+ New conversation** at the top of the sidebar
3. A new chat tab opens in the main panel

### Sending messages

Type your message in the composer box at the bottom of the chat panel and press **Enter** or click the send button. The agent processes your message and responds. Each response may include:
- **Text response** — the agent's reply
- **Reasoning** — the agent's internal thought process (collapsible, hidden by default)
- **Tool calls** — expandable cards showing tool execution details

### Tool approval

When a tool or command requires human approval, an **Approval Card** slides up over the composer:

- **Approve** — allow the tool/command to execute
- **Deny** — reject the tool/command
- **Review details** — expand the card to see the function, arguments, and description

Approval can be triggered in two ways:

- **Static** — the tool's `scripts.md` manifest has `requires_approval: true`
- **Dynamic (guardrails)** — before a shell, Python, or terminal command runs, it is scanned by safety guardrails. Shell commands are classified by **sh-guard** (AST-based risk scoring); Python code is analyzed by **bandit** (PyCQA security linter). A recognized external agent CLI outside the terminal allowlist (see [docs/terminals.md](terminals.md)) also halts for approval. If the guardrail deems a command risky (score ≥ 80), the call enters `HALTED_APPROVAL` state and an approval card is shown even if the tool itself does not require approval. Execution-time guardrails use a higher threshold (score ≥ 90) for a second line of defense.

### Filesystem access control

A workspace or agent can declare a **filesystem access policy** (`access:` in
`project.md` / `agent.md` — see [docs/manifest-format.md](manifest-format.md)).
It controls which paths filesystem, shell, and Python tools may read or write,
both inside and outside the workspace.

- Paths matching an `ask:` pattern (or an `ask` default) trigger an approval
  card before execution.
- Paths matching a `deny:` pattern (or a `deny` default) are **hard-blocked** —
  no approval can override them; the tool returns an error immediately.
- An explicit `allow:` pattern or `allow` default permits execution with no
  approval.
- `deny` always wins over `ask` and `allow`; `write` implies `read` on
  allowed/asked paths.

By default (no policy configured) all filesystem access inside the workspace is
allowed; access outside the workspace defaults to **deny** unless an agent
`external:` rule grants it.

Each session also has a **private session folder** at
`~/.agentone/var/sessions/<agent>/<session_pk>/` (subsessions get their own). It is for
scratch files, temporary memory, ad-hoc prompts/tools, intermediate results,
and other session-specific artifacts. The agent is told its folder and uses
the normal filesystem tools with it — no `access:` configuration needed:
reads and writes to your own folder are always allowed, while other
sessions' folders are always denied. Folders holding scratch files are kept
forever, including archived sessions; empty folders of ended sessions are
pruned automatically.

### Queue

If the agent is busy processing, a **Queue Card** shows the pending messages. You can cancel queued messages or wait for them to process.

### Clarification

When the AI needs clarification, a **Clarify Card** presents choices. Select an option to continue.

### User questions (`ask_user`)

When the agent hits a decision only you can make, it calls the `ask_user`
tool and a **question card** slides up over the composer showing 1-4
questions, each with clickable options, checkboxes for multi-select
questions, and a free-text "Other" field:

- **Click an option** (or Submit checked boxes / Send free text) — your
  answer is recorded; once every question is answered the agent resumes
  automatically with your answers.
- **Decline** — skip answering; the agent proceeds with its best judgment.
  You can leave a note explaining why.

The agent asks sparingly — only for genuine forks (ambiguous requirements,
architecture trade-offs), never for routine confirmations or secrets.

### Session management

In the chat sidebar, each conversation has a context menu (three dots icon) with actions:

| Action | Description |
|---|---|
| **Pin** | Pin the conversation to the top of the list |
| **Move to project** | Reassign the session to a different project |
| **Archive** | Hide the conversation from the main list |
| **Duplicate** | Create a copy of the session |
| **Delete** | Permanently remove the session |

Use the search bar at the top of the chat sidebar to filter conversations by name.

### Project filtering

Use the **project selector** dropdown at the top of the sidebar to filter all panels (chats, agents, skills) by project. Selecting **All** shows everything; **Unassigned** shows items without a project.

---

## Agents

The Agents panel manages AI agent profiles.

### Viewing agents

1. Click the **Agents** icon in the rail
2. The sidebar lists all agent profiles
3. Click a profile to open its detail view in the main panel

### Creating an agent

1. Click **+ New** at the top of the agents sidebar
2. A create form opens in the main panel with fields: name, extends (parent agent), model, reasoning effort, max turns, max unattended turns, and description / system prompt
3. On save, an `agent.md` file is written to `.agentone/agents/<name>/`, the manifest loader reloads all agents, and the new agent detail view opens
4. Agent definitions can also be created by placing `agent.md` files directly in `.agentone/agents/`

### Agent details

The agent detail view shows:
- **Name** — unique identifier
- **Model** — the LLM model assigned (e.g., `gemma4:26b`)
- **Tools** — tool groups available to this agent
- **Skills** — skills the agent has loaded
- **Subagents** — agents this agent can delegate to
- **Settings** — reasoning effort, scheduler strategy, token limits, etc.
- **Versions** — history of agent definition changes

### Agent hierarchy

Agents can inherit from other agents. The **baseagent** provides core task capabilities. Custom agents extend it to add tools, skills, and subagents. Settings cascade through the inheritance chain — a child agent inherits its parent's settings unless overridden.

---

## Skills

The Skills panel lists installed skill definitions.

### Viewing skills

1. Click the **Skills** icon in the rail
2. The sidebar shows all skills with a search bar
3. Click a skill to view its details: name, slug, description, tool description, and auth requirements

### Loading skills

Skills are loaded from skill definitions in the system. They can be installed from repositories or defined locally in `.agentone/skills/`.

---

## Projects

Projects group agents, skills, and sessions together.

### Viewing projects

1. Click the **Projects** icon in the rail
2. The sidebar lists all projects
3. Click a project to view its details

### Creating a project

1. Click **+ New** at the top of the projects sidebar
2. A create form opens: enter a name, description, and optional filesystem path
3. On save, the project row is created in the DB (no `project.md` / `projects.yaml` — see `docs/folders.md`), its `.agentone/` manifest dir and default workspace are set up, the scope loader syncs, and the project detail view opens
4. The project immediately appears in the project selector dropdown

Tick **Local only — never use cloud models in this project** to keep every
session in the project (including subsessions and forks) on non-cloud model
offerings. The checkbox is also available in **Edit project**; see
[Local-only scopes](#local-only-scopes-no-cloud).

### Project filtering

Once projects exist, use the **project selector** at the top of the sidebar to filter all panels. This is useful when working with multiple independent agent configurations.

---

## Workspaces

Workspaces provide file system context for sessions.

### Viewing workspaces

1. Click the **Workspaces** icon in the rail (it may be under the "Spaces" icon)
2. The sidebar lists all workspaces
3. Click a workspace to view its path and details

### Creating a workspace

1. Click **+ New** at the top of the workspaces sidebar
2. Enter a name, description, and filesystem path
3. Optionally tick **Local only — never use cloud models in this workspace**

### Workspace in sessions

When a session is bound to a workspace, the right panel's **Workspace** tab shows the workspace files and structure.

---

## Local-only scopes (no cloud)

Projects, workspaces and individual sessions can be marked **local only**. When enabled, the session never routes to a cloud model offering: composer picks, strict model pins, provider pins and failover chains are all filtered to non-cloud offerings, and a call fails rather than silently using a cloud fallback.

The setting is additive. A project or workspace restriction applies to every session in that scope and to all subsessions/forks, even when they do not carry the project or workspace directly. A session may turn local-only on for itself, but setting it to false cannot clear a restriction inherited from a wider scope. The chat composer and the rate-limit card show a **local only** note while the policy is active; the Settings tab lists which scope enabled it.

The check is per model *offering* (`AiModelOffering.is_cloud`), so a model served by both a local and a cloud provider remains usable through its local provider.

---

## Terminals

Agents can keep **named persistent shells** (e.g. `default`, `dev`, `agent`)
for long-running commands, interactive programs, and external CLI agents
such as Claude Code. Open the session's right panel and switch to the
**Terminals** tab to see each terminal (status, cwd, last activity), view
the tail of its output log, refresh the list, or kill a terminal. The view
is read-only — only the agent can type into a terminal.

Recognized external agent CLIs outside the allowlist halt for your
approval before they ever run. See [docs/terminals.md](terminals.md) for details.

---

## Work Items

Work items are durable units of work — "a thing someone wants done" that may
take days and many agent turns, as opposed to a chat turn that ends when you
close the tab. They are listed in the sidebar and shown as a board in the main
panel. See [work-items.md](work-items.md) for the full design.

### Opening the board

1. Click the **Work items** icon in the rail (the three-column board icon)
2. The board opens in the main panel, scoped to the project selected in the
   project selector; the sidebar lists the same items compactly

### The board

Each column is a status in the work-item lifecycle, in pipeline order:

| Column | Meaning |
|---|---|
| **Backlog** | Captured, not yet eligible for the queue |
| **Ready** | Queued — the scheduler will dispatch it to its assigned agent |
| **In Progress** | An agent is working on it right now |
| **In Review** | A reviewer agent is judging the result against the requirement |
| **Blocked** | Waiting on a human, or deferred after a failed attempt |
| **Done** | Complete |
| **Cancelled** | Abandoned |

By default the board hides **Done** and **Cancelled** so it opens on live
work. Tick *Show done & cancelled* to bring them back. The other toggles
filter by assignee, by verification state, and to *only needs a human*
(Ready, In Review and Blocked).

### Acting on an item

Click a card to open its detail pane below the board. The buttons offered
depend on the item's current status — for example an item in review offers
**Approve**, **Reject**, **Send back to agent** and **Cancel**, while a
blocked item offers **Requeue** and **Cancel**. The optional reason box is
recorded on the item and shown on the card.

You are not steering execution: dispatch and verification are done by the
scheduler. These buttons only record a human decision, and they are refused
if the item has already moved on.

---

## Cron jobs

Schedule automated tasks for agents.

### Viewing cron jobs

1. Click the **Cron** icon in the rail
2. The sidebar lists all scheduled jobs with their status and next run time

### Creating a cron job

1. Click **+ New** in the cron sidebar
2. Configure:
   - **Name** — job identifier
   - **Schedule** — cron expression (e.g., `0 * * * *` for hourly)
   - **Agent** — target agent
   - **Session mode** — `new` (create a fresh session each run) or `existing`
   - **Message** — the message to send to the agent

### Job status

Each cron job shows:
- **Status** — last run result
- **Next run** — scheduled time
- **Total runs** — execution count

---

## Query templates

Reusable prompts with typed variables. Each template is a database row scoped
to one session: an immutable, content-addressed version plus a per-session
link to the current version. Every save mints a new version (old ones are
kept as history); forks inherit the parent's templates and diverge on first
edit; deleting removes the link only. Templates belong to one session;
archived sessions keep theirs forever.

### Running a template

1. Open any chat session and switch the right panel to the **Templates** tab
2. Click a template — a form is generated from its variable schema, with
   defaults prefilled and required fields marked `*`
3. Fill in the values and click **Preview** to render locally, or **Run** to
   execute: the rendered prompt is sent to the LLM in an isolated call (same
   pipeline as `llm_query`, no chat history attached) and the result streams
   back into the panel. **Check result** re-polls if the live update was missed

### Writing a template

```
---
name: summarize
description: Summarize text into N bullet points
variables:
  - name: text
    type: string
    required: true
    description: Text to summarize
  - name: max_points
    type: integer
    required: false
    default: 5
---
Summarize the following in {{ max_points }} bullet points:

{{ text }}
```

The same frontmatter is stored inside each version row (body + schema
together, content-addressed); the `name` is also kept as a column so
template lineage never requires parsing stored text.

Variable types are `string`, `integer`, `number` (`float` is an alias) and
`boolean`. Values are coerced leniently: `"5"` becomes `5` for numeric types,
and `"true"`/`"1"`/`"yes"` (case-insensitive) count as true. Missing or blank
required variables — and misspelled `{{ names }}` in the body — fail with an
error instead of rendering silently. A plain string entry (`variables: [text]`)
means a required string.

Agents manage templates with the `core` tools: `template_list`,
`template_get`, `template_save`, `template_delete`, `template_render` and
`template_execute` (render + run in one step, auto-awaited). Pass `variables`
as an object (`{"text": "..."}`), never as a bare string.

---

## Data flows (streams &amp; sets)

Data flows replace the legacy named-pipe system. A flow is a `DataCollection`
that collects outputs from agent task calls (via a *query* source) and optionally
chains them through downstream flows (via *stream* or *set* sources).

**Streams** are append-only logs — every matching call produces an item.
**Ordered sets** are mutable collections with deduplication — if a call produces
the same *member* as an existing item, the item is updated rather than duplicated.

### Viewing data flows

1. Click the **Data flows** icon in the rail
2. The sidebar lists all data flows, showing type (Stream / Ordered Set) and item count

### Creating a data flow

1. Click **+ New** in the data flows sidebar
2. Give it a **Name** and select the **Type** (Stream or Ordered Set)
3. Configure **Sources** — see below
4. Configure **Processor** — the agent and function that transforms incoming data into items
5. For ordered sets: configure **Member/Score fields** and optional **On-removed handler**
6. Set **Reprocess** limits if desired

### Source configuration

Each flow can have multiple sources. Click **Add source** to add one, then choose the type:

**Query source** — matches completed `AgentTaskCall` records:

| Field | Description |
|---|---|
| Project | Filter by project (optional) |
| Agent | Agent name(s) — one or more, glob patterns supported |
| Function | Task function name(s) — one or more, glob patterns supported |
| Session | Session name(s) — one or more (optional) |

**Stream source** — sources items from another stream by name.

**Set source** — sources items from another ordered set by name.

Multi-value fields (agent, function, session) use tag chips — type or select from the dropdown to add values, click the ✕ on a chip to remove. The dropdown hides already-selected options.

### Processor configuration

| Field | Description |
|---|---|
| Agent | The agent whose task will process incoming data |
| Function | The task function to run — filtered to show only tasks available on the selected agent |
| Session | Optional session name template (`{source_agent.name}` is substituted) |

Each matching source call triggers the processor function with the call's result as input. The processor's return value becomes the collection item.

### Ordered set fields

Shown only when **Type = Ordered Set**:

| Field | Description |
|---|---|
| Member field | Python expression to extract the dedup key (e.g., `result.id`) |
| Score field | Python expression for the ordering score (e.g., `result.priority`) |
| On-removed agent | Agent for the removal handler task |
| On-removed function | Task function to fire when an item is removed from the set |

### Reprocess settings

| Field | Description |
|---|---|
| Retroactive on source change | Max items to reprocess when source filters are edited (0 = off) |
| Max reprocess | Max items to reprocess when the processor is updated (0 = off) |

### Derived flows

In the data flow detail view, a **Derived flows** card lists any flows that source from this one (via stream or set source). This makes it easy to see the cascade: changing a source flow affects everything downstream.

### Recent items

The detail view also shows the most recent items in the flow (caller, member, score, value, and timestamp) for quick inspection.

---

## Settings

The Settings panel has six sub-panels, accessible from the gear icon in the rail.

### Conversation

Configure conversation defaults:
- Model selection
- Reasoning effort (none to xhigh)
- Precision/temperature (precise to experimental)
- Max turns, retries, history messages
- Auto-compact limit (token threshold triggering automatic context compaction; 0 = disabled)
- Compact size limit (target token count after compaction)
- Scheduler strategy (interrupt, queue, merge, parallel)
- Tool call syntax

### Appearance

Choose a color skin:
- **Default** — gold/warm tones
- **Ares** — red
- **Mono** — gray
- **Slate** — blue-gray
- **Poseidon** — ocean blue
- **Sisyphus** — purple
- **Charizard** — orange
- **Sienna** — warm clay/sand

Toggle between **light** and **dark** mode. Adjust **font size** (small, default, large).

### Preferences

Configure:
- Send key (Enter or Ctrl/⌘ + Enter) and the default model
- Sleep prevention while local AI is running, with battery thresholds and release delay

### Account

Available to every signed-in user (admin or not) from the **Account** tab in the Settings sidebar. It lets you rename your own account in place, change your password (you must enter the current one), and log out of the current session. Changing your password keeps the current browser signed in but invalidates other sessions.

### Providers

Manage LLM provider connections:

1. **API Providers** — add provider URLs (e.g., OpenAI, Ollama, custom endpoints)
2. **AI Models** — configure models per provider (name, context length, vision support, rate limits)
3. **API Keys** — add API keys per provider with per-key rate limits

For an endpoint that is not in the generated catalog (for example a local OMLX
installation), use **Add a custom provider** on the Providers page. Enter a name,
the OpenAI-compatible base URL (e.g. `http://127.0.0.1:8000/v1`), an optional
API key, and select **Runs locally** / **No API key required** as appropriate.
Leave **LiteLLM prefix** empty for OpenAI-compatible endpoints; only fill it with
an exact native LiteLLM provider key when the service is not OpenAI-compatible.
Then select the new provider in the table and, in the right panel, either choose
**Load models from API** (`GET {base URL}/models`) or **Add model manually** with
the exact provider-side model id. Both create routable offering rows; custom
providers and their models are left alone when the provider catalog reloads.
The load button disables itself and shows “Loading models…” while the request
runs; the result (found/added counts or an error) appears directly below it.

The provider right panel has a **Hide non-free models** checkbox (on both the
Settings and Insights pages). It starts checked when the provider has no usable
API key or every enabled key has a budget of `0` or less; a positive-budget key
starts it unchecked. The current choice is kept when you add keys or models
from that panel.

The same panel has a **Show disabled models** checkbox, off by default. With it
off, the model list only shows routable offerings; manifest-disabled offerings
and ones currently health-blocked (for example `unavailable` after the provider
rejects a model id, or `auth error`) are hidden. Turn it on to inspect or test
those rows again — the current choice is kept across panel actions just like
**Hide non-free models**.

Rate limits can be set at three levels:
- **Provider** — parallel call limit
- **Model** — requests/day, requests/min, tokens/day, tokens/min, parallel calls
- **API Key** — requests/day, requests/min, tokens/day, tokens/min

### System

View system information and, for staff users, check and apply AgentOne updates. Account password and username changes live in **Settings → Account**.

Times are stored in UTC (shown as **Storage timezone**) but the webui renders every timestamp in your browser's local timezone (shown as **Display timezone**). The timezone is detected automatically on first load and remembered in a cookie; no configuration is needed. Relative times ("4m", "2h") are unaffected.

### Plugins

Manage plugin integrations (if any are installed).

---

## Insights

The Insights panel opens a **Dashboard** showing system health and metrics:
- Agent counts and status
- Active sessions
- Recent activity
- System resource usage

---

## Log viewer

The Logs panel provides a log viewer:

1. Click the **Logs** icon in the rail
2. Select a log file from the dropdown (agent logs, errors, gateway)
3. Configure:
   - **Tail count** — number of recent lines to show
   - **Auto-refresh** — periodically fetch new lines
   - **Wrap** — toggle line wrapping
   - **Copy all** — copy entire log to clipboard

---

## Memory

The Memory section is a read-only browser of the synthesized memory tree. Its
sidebar has three links:

- **Overview** — a compact status strip and one row per memory node. Filter the
  tree by *Needs attention* (the default), *All nodes*, or *Has proposals*.
- **Playbook** — the effective rules a session sees, deduplicated across layers
  (task → agent → workspace → project → global). Candidates and retired rules
  are kept separate; `harness`/`memory` routings are not injected.
- **Improvements** — proposals waiting for a decision, filterable by kind,
  status, scope and text.

Open a node from the Overview table to inspect it in tabs: **Overview** (paths
and counts), **Facts** (`memory.md`), **Rules** (`reflection.md`), **Proposals**
(`improvements.md`) and **Sources** (freshness snapshot plus raw files). Filing
a proposal creates a *backlog* work item; it does not implement anything and
the UI never runs the memory walker.

---

## Todos

The Todos panel shows the current task list for the active session.

---

## Drag-to-resize panels

The sidebar and right panel can be resized by dragging their edges:

1. Hover over the right edge of the sidebar or the left edge of the right panel
2. When the cursor changes to a resize cursor, click and drag
3. Release to set the new width

---

## Keyboard shortcuts

| Shortcut | Action |
|---|---|
| `Enter` | Send message (in chat composer) |
| `Shift+Enter` | New line (in chat composer) |

---

## Troubleshooting

### Chat is not responding

1. Check that the Celery worker is running (`celery -A config worker -l INFO`)
2. Check that the Celery beat scheduler is running (`celery -A config beat -l INFO`)
3. Verify Redis is running at `localhost:6379`
4. Check the browser console for WebSocket errors
5. If the WebSocket disconnects, it will auto-reconnect within 2 seconds

### No agents appear

Agent definitions are loaded from `.agentone/agents/` directory. Ensure:
- The manifest files exist with valid YAML frontmatter
- The loader has been run (save an agent in the admin or restart the server)
- The database and Redis are accessible

### Settings changes have no effect

Some settings only apply to new sessions, not existing ones. Check if the setting supports live updates or requires a new session version.

### Sidebar panel is empty

1. Check the project selector — it may be filtering items
2. Try switching to **All** in the project selector
3. Check if the selected panel has any data (agents, sessions, etc.)

---

**See also:** [Architecture](architecture.md) · [Development guide](development.md) · [Manifest format](manifest-format.md)
