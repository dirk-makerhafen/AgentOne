"""Catalog of workflow definitions for the Flows UI (files only, no database)."""
from __future__ import annotations

import pytest

from runtime.workflows import catalog
from runtime.workflows.errors import WorkflowValidationError


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTONE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGENTONE_ROOT", str(tmp_path / "repo" / ".agentone"))
    (tmp_path / "repo" / ".agentone").mkdir(parents=True)
    return tmp_path / "home"


GATE_WORKFLOW = """---
type: workflow
title: Approve things
outputs:
  decision:
    type: str
    description: decision
    from: "{{ steps.review.outputs.decision }}"
---

```yaml
steps:
  - id: review
    gate:
      title: Review
      instructions: Decide.
      actions:
        - id: approve
          label: Approve
        - id: reject
          label: Reject
```
"""


def test_create_workflow_writes_a_valid_definition(home):
    definition_id = catalog.create_definition("demo", "approve", catalog.KIND_WORKFLOW, GATE_WORKFLOW)

    assert definition_id == "demo/approve"
    folder = home / "workflows" / "demo" / "approve"
    assert (folder / "workflow.md").read_text(encoding="utf-8") == GATE_WORKFLOW
    info = catalog.find("demo/approve")
    assert info.kind == "workflow"
    assert info.title == "Approve things"
    assert info.step_count == 1
    assert info.editable is True
    assert info.error is None


def test_invalid_source_is_rejected_and_nothing_is_written(home):
    broken = GATE_WORKFLOW.replace("from: \"{{ steps.review.outputs.decision }}\"", "from: \"{{ steps.ghost.output }}\"")

    with pytest.raises(WorkflowValidationError):
        catalog.create_definition("demo", "broken", catalog.KIND_WORKFLOW, broken)
    assert not (home / "workflows" / "demo" / "broken").exists()


def test_existing_definition_is_not_overwritten_by_create(home):
    catalog.create_definition("demo", "approve", catalog.KIND_WORKFLOW, GATE_WORKFLOW)

    with pytest.raises(WorkflowValidationError, match="already exists"):
        catalog.create_definition("demo", "approve", catalog.KIND_WORKFLOW, GATE_WORKFLOW)


@pytest.mark.parametrize("domain,name", [("Demo", "x"), ("demo", "_bad"), ("de mo", "x"), ("", "x")])
def test_ids_must_be_lowercase_segments(home, domain, name):
    with pytest.raises(WorkflowValidationError):
        catalog.create_definition(domain, name, catalog.KIND_TASK, catalog.template_source("script"))


def test_ids_may_start_with_a_digit(home):
    catalog.create_definition("demo", "01_thing", catalog.KIND_TASK, catalog.template_source("script"))
    assert (home / "workflows" / "demo" / "01_thing" / "task.md").is_file()


def test_save_replaces_source_and_drops_the_other_kind_file(home):
    catalog.create_definition("demo", "shout", catalog.KIND_TASK, catalog.template_source("script"))
    folder = home / "workflows" / "demo" / "shout"
    assert (folder / "task.md").is_file()

    catalog.save_definition("demo/shout", catalog.KIND_WORKFLOW, GATE_WORKFLOW)

    assert (folder / "workflow.md").is_file()
    assert not (folder / "task.md").exists()
    assert catalog.find("demo/shout").kind == "workflow"


def test_list_shows_user_definitions_and_reads_inputs(home):
    catalog.create_definition("demo", "shout", catalog.KIND_TASK, catalog.template_source("script"))
    catalog.create_definition("demo", "approve", catalog.KIND_WORKFLOW, GATE_WORKFLOW)

    infos = {info.id: info for info in catalog.list_definitions()}

    assert set(infos) == {"demo/shout", "demo/approve"}
    assert infos["demo/shout"].type == "script"
    assert [field["name"] for field in infos["demo/shout"].inputs] == ["name"]
    assert infos["demo/shout"].inputs[0]["required"] is True
    assert [field["name"] for field in infos["demo/shout"].outputs] == ["result"]
    assert [field["name"] for field in infos["demo/approve"].outputs] == ["decision"]


def test_list_shows_only_the_outermost_definition_of_a_tree(home):
    workflow = catalog.template_source("workflow")
    task = catalog.template_source("script")
    for definition_id in (
        "timeline/daily",
        "timeline/daily/find",
        "timeline/daily/find/deeper",
        "timeline/monthly/find",
    ):
        folder = home / "workflows" / definition_id
        folder.mkdir(parents=True)
        name = "workflow.md" if definition_id == "timeline/daily" else "task.md"
        (folder / name).write_text(workflow if name == "workflow.md" else task, encoding="utf-8")

    listed = {info.id for info in catalog.list_definitions()}
    assert listed == {"timeline/daily", "timeline/monthly/find"}

    groups = catalog.list_groups()
    assert [info.id for group in groups for info in group.definitions] == [
        "timeline/daily",
        "timeline/monthly/find",
    ]

    # A nested step still resolves for detail pages and runs.
    assert catalog.find("timeline/daily/find").kind == "task"
    assert catalog.find("timeline/daily/find/deeper").title == "New script task"


def test_broken_folder_is_listed_with_its_error(home):
    folder = home / "workflows" / "demo" / "broken"
    folder.mkdir(parents=True)
    (folder / "task.md").write_text("no frontmatter here", encoding="utf-8")

    infos = {info.id: info for info in catalog.list_definitions()}

    assert infos["demo/broken"].error


def test_listing_validates_step_references(home):
    folder = home / "workflows" / "demo" / "broken_flow"
    folder.mkdir(parents=True)
    (folder / "workflow.md").write_text(
        """---
type: workflow
title: Broken flow
---
```yaml
steps:
  - id: missing
    task: demo/does_not_exist
```
""",
        encoding="utf-8",
    )

    infos = {info.id: info for info in catalog.list_definitions()}

    info = infos["demo/broken_flow"]
    assert info.error
    assert "cannot resolve" in info.error


def _write_relative_tree(root_path):
    folder = root_path / "buchhaltung" / "00_eingang"
    child = folder / "neue_dateien_verarbeiten"
    folder.mkdir(parents=True)
    child.mkdir(parents=True)
    (child / "task.md").write_text(
        "---\ntype: script\ntitle: Neue Dateien\noutput:\n  type: str\n  description: text\n---\nprintf 'new\\n'\n",
        encoding="utf-8",
    )
    (folder / "workflow.md").write_text(
        """---
type: workflow
title: Eingang
outputs:
  text:
    type: str
    description: text
    from: "{{ steps.verarbeiten.output }}"
---
```yaml
steps:
  - id: verarbeiten
    task: neue_dateien_verarbeiten
```
""",
        encoding="utf-8",
    )
    return folder


def test_listing_validates_relative_step_targets(home):
    _write_relative_tree(home / "workflows")

    info = {item.id: item for item in catalog.list_definitions()}["buchhaltung/00_eingang"]

    assert info.error is None


def test_describe_validates_relative_targets_under_a_custom_root(home, tmp_path):
    # A workflow_dir need not be named ``workflows``; the root-relative id
    # must still drive relative-target resolution, as the CLI does.
    from runtime.workflows import registry

    root_path = tmp_path / "flows"
    folder = _write_relative_tree(root_path)
    root = catalog.DefinitionRoot("workspace:1", "workspace", "Workspace", root_path, editable=True)

    info = catalog.describe(
        folder,
        "buchhaltung/00_eingang",
        root,
        resolver=registry.local_resolver(root_path),
    )

    assert info.error is None


def test_listing_warns_about_unknown_keys_and_unused_inputs(home):
    folder = home / "workflows" / "demo" / "warned"
    folder.mkdir(parents=True)
    (folder / "task.md").write_text(
        """---
type: prompt
title: Warned task
ouputs:
  result:
    type: str
inputs:
  used:
    type: str
  idle:
    type: str
---
Say {{ used }}.
""",
        encoding="utf-8",
    )

    info = {info.id: info for info in catalog.list_definitions()}["demo/warned"]

    assert info.error is None
    assert any("unknown frontmatter key 'ouputs'" in warning for warning in info.warnings)
    assert any("input 'idle' is declared but never used" in warning for warning in info.warnings)
    assert not any("'used' is declared but never used" in warning for warning in info.warnings)


def test_graph_layers_group_steps_by_dependency(home):
    source = """---
type: workflow
outputs:
  decision:
    type: str
    description: decision
    from: "{{ steps.last.outputs.decision }}"
---

```yaml
steps:
  - id: first
    gate:
      title: First
      actions:
        - id: ok
          label: OK
  - id: second
    needs: [first]
    gate:
      title: Second
      actions:
        - id: ok
          label: OK
  - id: last
    needs: [second]
    gate:
      title: Last
      actions:
        - id: ok
          label: OK
```
"""
    catalog.create_definition("demo", "chain", catalog.KIND_WORKFLOW, source)
    from runtime.workflows.parser import load_definition

    definition = load_definition(home / "workflows" / "demo" / "chain")
    assert catalog.graph_layers(definition) == [["first"], ["second"], ["last"]]


def test_every_template_validates(home):
    catalog.create_definition("demo", "t_script", catalog.KIND_TASK, catalog.template_source("script"))
    catalog.create_definition("demo", "t_prompt", catalog.KIND_TASK, catalog.template_source("prompt", "prompt"))
    catalog.create_definition("demo", "t_agent", catalog.KIND_TASK, catalog.template_source("agent", "agent"))
    catalog.create_definition("demo", "t_workflow", catalog.KIND_WORKFLOW, catalog.template_source("workflow"))
    assert {info.id for info in catalog.list_definitions()} == {
        "demo/t_script", "demo/t_prompt", "demo/t_agent", "demo/t_workflow",
    }


@pytest.mark.django_db
def test_groups_include_project_and_workspace_folders(home, tmp_path):
    from server.models.project import Project
    from server.models.workspace import WorkspaceModel

    project_path = tmp_path / "project"
    project_path.mkdir()
    workspace_path = tmp_path / "workspace"
    workspace_path.mkdir()

    project = Project.objects.create(
        name="Group Project", workflow_dir=str(project_path / "public" / "flows")
    )
    workspace = WorkspaceModel.objects.create(
        name="Group Workspace",
        path=str(workspace_path),
        parent_project=project,
        agentone_dir=str(tmp_path / "agentone" / "ws"),
        workflow_dir=str(workspace_path / "flows"),
    )

    project_folder = project_path / "public" / "flows" / "demo" / "project_task"
    project_folder.mkdir(parents=True)
    (project_folder / "task.md").write_text(catalog.template_source("script"), encoding="utf-8")
    workspace_folder = workspace_path / "flows" / "demo" / "workspace_task"
    workspace_folder.mkdir(parents=True)
    (workspace_folder / "task.md").write_text(catalog.template_source("script"), encoding="utf-8")

    groups = {group.root.label: group for group in catalog.list_groups(database=True)}

    assert "Project · Group Project" in groups
    assert [info.id for info in groups["Project · Group Project"].definitions] == ["demo/project_task"]
    assert "Workspace · Group Workspace" in groups
    assert [info.id for info in groups["Workspace · Group Workspace"].definitions] == ["demo/workspace_task"]

    root = catalog.root_by_key(f"workspace:{workspace.pk}", database=True)
    info = catalog.find_in_root("demo/workspace_task", root)
    assert info.scope == "workspace"
    assert info.scope_label == "Workspace · Group Workspace"
    assert info.editable is True
    assert info.scope_path == str(workspace_path / "flows")
    assert info.workspace_id == workspace.pk
    assert info.workspace_name == "Group Workspace"


@pytest.mark.django_db
def test_workspace_inheriting_the_project_folder_is_listed_once(home, tmp_path):
    from server.models.project import Project
    from server.models.workspace import WorkspaceModel

    project_path = tmp_path / "project"
    project_path.mkdir()
    project = Project.objects.create(
        name="Shared Project", workflow_dir=str(project_path / "flows")
    )
    workspace = WorkspaceModel.objects.create(
        name="Inheriting Workspace",
        path=str(tmp_path / "workspace"),
        parent_project=project,
        agentone_dir=str(tmp_path / "agentone" / "ws"),
    )
    folder = project_path / "flows" / "demo" / "shared"
    folder.mkdir(parents=True)
    (folder / "task.md").write_text(catalog.template_source("script"), encoding="utf-8")

    labels = [group.root.label for group in catalog.list_groups(database=True)]

    assert "Project · Shared Project" in labels
    assert "Workspace · Inheriting Workspace" not in labels
    assert catalog.root_by_key(f"workspace:{workspace.pk}", database=True) is None


@pytest.mark.django_db
def test_create_and_save_in_a_workspace_root(home, tmp_path):
    from server.models.workspace import WorkspaceModel

    workspace_path = tmp_path / "workspace"
    workspace_path.mkdir()
    workspace = WorkspaceModel.objects.create(
        name="Writable Workspace",
        path=str(workspace_path),
        agentone_dir=str(tmp_path / "agentone" / "ws"),
        workflow_dir=str(workspace_path / "flows"),
    )
    root = catalog.root_by_key(f"workspace:{workspace.pk}", database=True)
    roots = catalog.search_roots(database=True)

    definition_id = catalog.create_definition(
        "demo",
        "scoped",
        catalog.KIND_TASK,
        catalog.template_source("script"),
        root=root,
        roots=roots,
    )

    assert definition_id == "demo/scoped"
    target = workspace_path / "flows" / "demo" / "scoped" / "task.md"
    assert target.is_file()
    assert not (home / "workflows" / "demo" / "scoped").exists()

    updated = catalog.template_source("script").replace("Hello", "Hi")
    catalog.save_definition(
        definition_id, catalog.KIND_TASK, updated, root=root, roots=roots
    )
    assert target.read_text(encoding="utf-8") == updated
