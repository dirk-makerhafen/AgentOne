"""Custom workflow folders on projects and workspaces (paths + resolution)."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from runtime.paths import ScopeRef, custom_scope_dir
from runtime.workflows import registry


def _workspace(tmp_path, *, workflows: str = "", project=None):
    root = tmp_path / "workspace"
    root.mkdir(exist_ok=True)
    return SimpleNamespace(
        name="demo-space",
        pk=1,
        path=str(root),
        workflow_dir=workflows,
        parent_project=project,
        get_agentone_dir=lambda: tmp_path / "agentone" / "workspace",
    )


def _project(tmp_path, *, workflows: str = ""):
    root = tmp_path / "project"
    root.mkdir(exist_ok=True)
    return SimpleNamespace(
        name="demo-project",
        pk=2,
        path=str(root),
        workflow_dir=workflows,
        get_agentone_dir=lambda: tmp_path / "agentone" / "project",
    )


def test_custom_scope_dir_keeps_absolute_and_anchors_relative(tmp_path):
    assert custom_scope_dir("/srv/flows", tmp_path / "ignored", tmp_path) == Path("/srv/flows")
    assert custom_scope_dir("public/flows", tmp_path / "ws", tmp_path) == (tmp_path / "ws") / "public" / "flows"
    assert custom_scope_dir("", tmp_path / "ws", tmp_path) is None


def test_workspace_relative_workflow_dir(tmp_path):
    workspace = _workspace(tmp_path, workflows="public/workflows")
    assert ScopeRef.for_workspace(workspace).workflows_dir() == (tmp_path / "workspace") / "public" / "workflows"


def test_workspace_without_override_uses_agentone_workflows(tmp_path):
    workspace = _workspace(tmp_path)
    assert ScopeRef.for_workspace(workspace).workflows_dir() == tmp_path / "agentone" / "workspace" / "workflows"


def test_workspace_inherits_the_project_folder(tmp_path):
    project = _project(tmp_path, workflows="public/flows")
    workspace = _workspace(tmp_path, project=project)

    assert ScopeRef.for_workspace(workspace).workflows_dir() == (tmp_path / "project") / "public" / "flows"


def test_workspace_override_wins_over_the_project(tmp_path):
    project = _project(tmp_path, workflows="project-flows")
    workspace = _workspace(tmp_path, workflows="workspace-flows", project=project)

    assert ScopeRef.for_workspace(workspace).workflows_dir() == (tmp_path / "workspace") / "workspace-flows"


def test_project_relative_workflow_dir(tmp_path):
    project = _project(tmp_path, workflows="flows")
    assert ScopeRef.for_project(project).workflows_dir() == (tmp_path / "project") / "flows"


def test_registry_resolves_from_a_workspace_workflow_dir(tmp_path):
    workspace = _workspace(tmp_path, workflows="public/workflows")
    folder = tmp_path / "workspace" / "public" / "workflows" / "demo" / "hello"
    folder.mkdir(parents=True)
    (folder / "task.md").write_text(
        "---\ntype: script\noutput:\n  type: str\n  description: text\n---\nprintf 'hi\\n'\n",
        encoding="utf-8",
    )
    session = SimpleNamespace(workspace=workspace, model=SimpleNamespace(parent_project=None))

    resolved = registry.resolve("demo/hello", session=session)

    assert resolved.scope.kind == "workspace"
    assert resolved.workflows_root == (tmp_path / "workspace") / "public" / "workflows"
    assert resolved.definition.id == "demo/hello"


def test_registry_bare_id_is_not_hijacked_by_a_same_named_relative_dir(tmp_path, monkeypatch):
    """A bare id that also exists relative to the cwd (workspace root) must
    still resolve from the workflows folder, not fail as a path."""
    workspace = _workspace(tmp_path, workflows="workflows")
    folder = tmp_path / "workspace" / "workflows" / "buchhaltung" / "00_eingang"
    folder.mkdir(parents=True)
    (folder / "workflow.md").write_text(
        "---\ntype: workflow\n---\n\n```yaml\nsteps:\n  - id: gate\n    gate:\n      title: Review\n      actions:\n        - id: approve\n          label: Approve\n```\n",
        encoding="utf-8",
    )
    # Same-named wiki/content folder at the workspace root (the process cwd
    # when a tool runs): exists, but holds no definition file.
    impostor = tmp_path / "workspace" / "buchhaltung" / "00_eingang"
    impostor.mkdir(parents=True)
    (impostor / "index.md").write_text("# not a definition\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path / "workspace")
    session = SimpleNamespace(workspace=workspace, model=SimpleNamespace(parent_project=None))

    resolved = registry.resolve("buchhaltung/00_eingang", session=session)

    assert resolved.definition.id == "buchhaltung/00_eingang"
    assert resolved.definition.file == folder / "workflow.md"


def test_registry_resolves_a_project_definition_from_a_workspace_session(tmp_path):
    project = _project(tmp_path, workflows="public/flows")
    workspace = _workspace(tmp_path, project=project)
    folder = tmp_path / "project" / "public" / "flows" / "demo" / "review"
    folder.mkdir(parents=True)
    (folder / "workflow.md").write_text(
        "---\ntype: workflow\n---\n\n```yaml\nsteps:\n  - id: gate\n    gate:\n      title: Review\n      actions:\n        - id: approve\n          label: Approve\n```\n",
        encoding="utf-8",
    )
    # The session row has no direct project pointer; the workspace owns it.
    session = SimpleNamespace(workspace=workspace, model=SimpleNamespace(parent_project=None))

    resolved = registry.resolve("demo/review", session=session)

    assert resolved.definition.id == "demo/review"
    assert resolved.workflows_root == (tmp_path / "project") / "public" / "flows"
