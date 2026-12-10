# Folder handling

Single source of truth for where AgentOne keeps things. Path logic lives in
`runtime/paths.py` — do not recompute `~/.agentone/...` paths elsewhere.

## Scopes (most-specific wins)

| Scope | Manifest dir | DB owner |
|---|---|---|
| `global` | `<repo>/.agentone/` (`settings.AGENTONE_ROOT`) | `parent_project=None` |
| `user` | `~/.agentone/{agents,skills,scripts}/` | `parent_project=None` (loads after global, user versions win) |
| `project` | `Project.agentone_dir` (legacy fallback `<path>/.agentone`) | `parent_project=<row>` |
| `workspace` | `Workspace.agentone_dir` | parent project's namespace (`parent_project=workspace.parent_project`) |

User manifests use the same layout as global (`agents/<n>/agent.md`,
`skills/<s>/skill.md`, `scripts/`). Missing dirs are skipped. Cron jobs
are DB-canonical (created/managed via the Web UI), not manifest files.
Workspace manifests require `parent_project` to be set, otherwise reload
warns and skips.

## Workflow definition folders

Workflow definitions (`task.md` / `workflow.md`) live under `workflows/` in the
scope's manifest dir by default. A project or workspace row may override that
with `workflow_dir`:

- an absolute path (or `~`) is used as-is;
- a relative path is anchored at the scope's working folder — the workspace
  `path`, or the project's primary workspace — so a folder committed to Git,
  such as `flows/`, travels with the checkout;
- a workspace with a blank `workflow_dir` inherits its project's folder, else
  uses `<workspace agentone_dir>/workflows`.

Resolution still walks workspace → project → user → global, so a definition in
a more specific folder shadows one with the same id in a broader scope.

## DB-canonical metadata (deprecated files)

- **No `project.md`, no `projects.yaml`, no `workspace.md`.**
  `Project` (`agentone_dir`, `git_url/ref`, `main_workspace FK`)
  and `WorkspaceModel` (`parent_project FK`, `agentone_dir`,
  `access`, `local_only`) are the source of truth, edited via UI/API. Existing
  rows were kept as-is; the new fields are nullable with legacy fallbacks.
  The scope-level `local_only` policy is DB-only (not a manifest key) and is
  inherited by sessions and their descendants through the routing resolver.
- Leftover `project.md` / `projects.yaml` files on disk are
  **warn-and-ignore**: reload emits a `warning` details entry and never
  creates/updates rows from them. Safe to delete.
- Only the resulting `agentone_dir` is stored — not the location type that
  produced it. The UI offers the usual defaults:
  - inline workspace: `<workspace>/.agentone/` (ignored by default; enable
    “Share/track `.agentone/` config in Git” to include it in the project repo).
  - project workspace: `<project agentone>/workspaces/<name>/`.
  - user workspace: `~/.agentone/workspaces/<name>/`.
  - project manifests live at `~/.agentone/projects/<name>/` when central.
  - git projects (future): row with `git_url/ref`, temp workspace on demand.
  - inline project manifests follow the same Git ignore/share choice as inline
    workspace manifests.

## Per-scope `var/`

Every scope directory is self-contained: manifests at the top level, runtime
state below `var/`.

```
<scope>/.agentone/                      # or ~/.agentone for global/user
├── agents/ skills/ scripts/ dashboard/ memory/
├── providers/                          # generated provider/model JSON (registry/catalog)
├── free/                               # final reviewed free dataset (merge_free_reviews)
└── var/
    ├── sessions/<agent>/<pk>/          # scope-only session scratch (0700)
    ├── log/                            # scope logs
    ├── run/                            # scope pids/locks
    └── cache/
        ├── runtime/<ver_pk>/           # version extracts (1h GC)
        ├── upstream/                   # upstream clones (global/user only)
        └── staging/                    # merged staging (global/user only)
```

The global manifest root is the repo's `.agentone/`, but its `var/` (like the
user scope's) is `~/.agentone/var`.

`var/` is never versioned: add `var/` to each scope's `.gitignore` and the
install sync excludes it automatically.

## Provider/model research cache (in the checkout)

The catalog and free-tier verification inputs are the one family kept inside
the checkout instead of `~/.agentone/var/cache`: verification task files are
run by agents working in the AgentOne source tree, so candidates and reviews
must be in their workspace. The canonical path is computed by
`runtime/paths.py::free_tier_var_dir()`; do not hard-code it elsewhere.

```
docs/free-tier-verification/var/       # re-creatable dev inputs, Git-ignored
├── provider-catalog/                  # raw upstream payloads + provider /models snapshots
└── free-tier/
    ├── candidates/                    # generated leads (refresh_free)
    ├── reviews/                       # curated agent verdicts (agent-written)
    └── leaderboard/                   # downloaded scores + generated leaderboard.csv (sync_model_ranks)
```

Only the reviewed dataset (`<root>/free/`) and the curated rank table
(`docs/model-ranks.md`) are versioned. The whole research `var/` tree can be
deleted and rebuilt with `refresh_catalog`, `refresh_free` and
`sync_model_ranks` (reviews must be re-curated).

## Machine-wide state under `~/.agentone/`

| Dir | Lifecycle |
|---|---|
| `var/sessions/<agent>/<pk>/` | Global/user-scope session scratch, lazy, `0700`. Own=allow, other/base=deny. Folders with files are kept forever (incl. archived); hard-deleted orphans and empty folders of ended (`is_active=False`) sessions are swept at startup and every ~10 min from the tick scheduler. Project/workspace sessions live in their own `<scope>/var/sessions/` and are swept too. |
| `var/cache/runtime/<ver_pk>/` | Global/user-scope version extracts + `.last_used`. GC after 1h idle, re-extracted on demand. Project/workspace extracts live in their own `var/cache/runtime/`. |
| `var/install/global\|user\|projects/<pk>\|workspaces/<pk>/` | Machine-wide git repos synced from scope source (`rsync --delete`), versioned by tree SHA. Keyed by stable scope identity (pk), not name. Re-syncable. |
| `var/browser/` | Daemon token (`0600`), profiles, audit log. **Durable — back up.** Outside runtime GC. Machine-wide: named profiles are shared across scopes. |
| `var/log/`, `var/run/` | Terminal logs (`var/log/terminals/`) and the sleep-guard pid + status sidecar (`var/run/`). Disposable. |
| `var/cache/upstream/*`, `var/cache/staging/*` | Upstream clones + merged staging (upstream first, local overlays; `sources.yaml` + `skills.yaml` are config-only, excluded; staging uses `--delete`). Re-syncable. |
| `memory/` | One local Git repo per global/project/workspace memory root. Legacy nested `.git` directories under that root are deleted during the next memory walk; memory files are retained, but their nested Git histories are discarded. |
| `workspaces/_assistant_scopes/<source path>/assistant_scope/` | Central data for **explicit** source-bound chats (e.g. `call_assistant` with a `context_path`). Rightbar assistant panels no longer create these — they bind AgentOne home, the project's primary workspace, or the selected workspace. Existing scope data is preserved. |
| `projects/<n>/`, `workspaces/<n>/` | Central manifest dirs (DB content). Back up with the DB. |
| `secrets/` | `django_secret_key`, `agent_server_secret_key` (`0600`). Never synced or versioned. |

## Reload (`run_reload_all`)

1. Global scope from the local `.agentone/` tree → install repo
2. User scope (`~/.agentone/...`) into the global namespace.
3. DB loop: every `Project` row → `load_scope_dir(agentone_dir)`; every
    `WorkspaceModel` with `agentone_dir` → load under its `parent_project`.
   Missing dirs warn-and-skip; rows are never deleted (crons archive).
4. Orphan warnings (no autoscan/import by design):
   `~/.agentone/projects/*/` or `~/.agentone/workspaces/*/` with no matching
    `agentone_dir` row → `warning` entry ("create it in the UI or delete").
5. `projects.yaml` present → deprecation warning. `project.md` present →
   deprecation warning per file.

## Overrides

| Knob | Default | Via |
|---|---|---|
| `AGENTONE_SESSIONS_DIR` | `~/.agentone/var/sessions` | Django setting (`settings_local.py`) |
| `AGENTONE_ROOT` | `<repo>/.agentone` | Django setting |
| `AGENTONE_HOME` | `~/.agentone` | env |
| `AGENTONE_BROWSER_DIR` | `~/.agentone/var/browser` | env |

## Migration (`migrate_layout`)

`python3 manage.py migrate_layout` moves the pre-`var/` home containers into
`var/`, moves each scope's `sessions/` into `<scope>/var/sessions/`, and
re-keys install repos from `project_<name>` / `workspace_<name>` to
`projects/<pk>` / `workspaces/<pk>` (preserving `.git`, so stored tree SHAs
keep resolving). It is idempotent and supports `--dry-run`.

Path helpers in `runtime/paths.py` also read the legacy locations until the
new ones exist (sessions, browser profiles, install repos), so the upgrade
keeps working even if the command has not run yet.

## Backup

DB dump + `~/.agentone/{var/sessions,var/browser,secrets,projects,workspaces}/`
+ inline `.agentone/` manifest dirs. `var/install`, `var/cache`, `var/log` and
`docs/free-tier-verification/var/` are re-creatable (install history is keyed
by tree SHA but can be rebuilt from the current manifests) and need no backup;
back up the curated review files under that tree if they have not yet been
merged into `.agentone/free/`. Back up memory roots if their contents need to
be preserved.
