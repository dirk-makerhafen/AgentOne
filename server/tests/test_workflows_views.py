"""HTTP-level tests for the Flows UI: pages, forms and run controls.

These drive the real Django test client against definitions in the AgentOne
home scope (where run sessions resolve them).  The engine itself is covered by
``test_workflows_runs``; here the contract is the routes, status codes, flash
messages and redirects the browser relies on.
"""
from __future__ import annotations

import shutil
from pathlib import Path

from django.test import override_settings
from django.urls import reverse

from runtime.workflows import inspect as flow_inspect
from runtime.workflows import runs
from server.models.enums.session_enums import SessionType
from server.models.enums.task_enums import TaskCallStatusDetail
from server.models.sessions.session import SessionModel
from server.models.tasks.agent_task_call import AgentTaskCall
from server.tests.test_workflows_runs import HomeDefinitionFixture


@override_settings(WEBUI_LOGIN_REQUIRED=False)
class FlowsViewTests(HomeDefinitionFixture):
    """Pages and actions exposed under ``/app/flows``."""

    # -- runs list ------------------------------------------------------

    def test_run_list_page_renders_with_live_list(self):
        response = self.client.get(reverse("webui:flows"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn('id="flow-runs"', body)
        self.assertIn("Flows", body)
        self.assertIn("No active runs", body)

    def test_run_list_fragment_is_htmx_only(self):
        fragment = self.client.get(reverse("webui:flow_runs"), HTTP_HX_REQUEST="true")
        self.assertEqual(fragment.status_code, 200)
        self.assertNotIn("<!DOCTYPE", fragment.content.decode())
        self.assertIn('id="flow-runs"', fragment.content.decode())

        page = self.client.get(reverse("webui:flow_runs"))
        self.assertIn("<!DOCTYPE", page.content.decode())

    def test_run_list_shows_a_started_run(self):
        self.define_review_then_record()
        root = self.start("demo/review_then_record")
        response = self.client.get(reverse("webui:flows"), {"state": "all"})
        body = response.content.decode()
        self.assertIn(f"/app/flows/runs/{root.pk}", body)
        self.assertIn("demo/review_then_record", body)

    # -- definitions ----------------------------------------------------

    def test_definitions_page_lists_tasks_and_workflows(self):
        self.define_record()
        self.define_review_then_record()
        response = self.client.get(reverse("webui:flow_definitions"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("demo/record", body)
        self.assertIn("demo/review_then_record", body)
        self.assertIn("New workflow", body)

    def test_definitions_page_hides_nested_step_tasks(self):
        self.define_review_then_record()
        self.write_definition(
            "demo/review_then_record/record",
            "task",
            "type: script\noutput:\n  type: str\n  description: text",
            "printf 'step\\n'",
        )

        body = self.client.get(reverse("webui:flow_definitions")).content.decode()

        self.assertIn("demo/review_then_record", body)
        self.assertNotIn("demo/review_then_record/record", body)
        self.assertIn('class="flow-io-item"', body)

    def test_definitions_page_shows_validation_status(self):
        self.define_record()
        self.write_definition(
            "demo/warned",
            "task",
            "type: prompt\ntitle: Warned task\ninputs:\n  idle:\n    type: str",
            "Do nothing.",
        )

        body = self.client.get(reverse("webui:flow_definitions")).content.decode()

        self.assertIn("flow-card-status-ok", body)
        self.assertIn("flow-card-status-warning", body)

    def test_definition_detail_shows_warnings_and_errors(self):
        self.write_definition(
            "demo/warned",
            "task",
            "type: prompt\ntitle: Warned task\ninputs:\n  idle:\n    type: str",
            "Do nothing.",
        )
        self.write_definition(
            "demo/broken_flow",
            "workflow",
            "type: workflow\ntitle: Broken flow",
            "```yaml\nsteps:\n  - id: missing\n    task: demo/nope\n```",
        )

        warned = self.client.get(
            reverse("webui:flow_definition", args=["demo/warned"])
        ).content.decode()
        self.assertIn("still runnable", warned)
        self.assertIn("declared but never used", warned)

        broken = self.client.get(
            reverse("webui:flow_definition", args=["demo/broken_flow"])
        ).content.decode()
        self.assertIn("This definition cannot run", broken)
        self.assertIn("cannot resolve", broken)

    def test_definitions_show_workspace_scope_and_scope_aware_detail(self):
        self.workspace.workflow_dir = "public/flows"
        self.workspace.save()
        folder = Path(self.workspace.path) / "public" / "flows" / "demo" / "scoped"
        folder.mkdir(parents=True)
        (folder / "task.md").write_text(
            "---\ntype: script\ntitle: Scoped task\noutput:\n  type: str\n  description: text\n---\nprintf 'x\\n'\n",
            encoding="utf-8",
        )

        page = self.client.get(reverse("webui:flow_definitions"))
        self.assertEqual(page.status_code, 200)
        body = page.content.decode()
        self.assertIn(f"Workspace · {self.workspace.name}", body)
        self.assertIn("demo/scoped", body)
        self.assertIn(f"?scope=workspace%3A{self.workspace.pk}", body)

        detail = self.client.get(
            reverse("webui:flow_definition", args=["demo/scoped"]),
            {"scope": f"workspace:{self.workspace.pk}"},
        )
        self.assertEqual(detail.status_code, 200)
        detail_body = detail.content.decode()
        self.assertIn("Scoped task", detail_body)
        self.assertIn("Folder", detail_body)
        self.assertIn(f"Workspace · {self.workspace.name}", detail_body)
        self.assertIn(str(folder), detail_body)
        self.assertIn('data-flow-mode-btn="source"', detail_body)
        self.assertNotIn("This definition is read-only here.", detail_body)
        self.assertIn("Start run", detail_body)

    def test_run_from_a_workspace_definition_uses_that_workspace(self):
        self.workspace.workflow_dir = "public/flows"
        self.workspace.save()
        folder = Path(self.workspace.path) / "public" / "flows" / "demo" / "ws_task"
        folder.mkdir(parents=True)
        (folder / "task.md").write_text(
            "---\ntype: script\ntitle: Workspace task\noutput:\n  type: str\n  description: text\n---\nprintf 'ws\\n'\n",
            encoding="utf-8",
        )
        scope = f"workspace:{self.workspace.pk}"
        url = reverse("webui:flow_definition_run", args=["demo/ws_task"])

        response = self.under_dispatch(self.client.post, url, {"scope": scope})
        self.assertEqual(response.status_code, 302)

        root = AgentTaskCall.objects.get(
            task_definition__name="demo/ws_task", parent_taskrun__isnull=True
        )
        self.assertEqual(root.session.latest_session_version.workspace_id, self.workspace.pk)

        again = self.under_dispatch(runs.rerun, root)
        self.assertEqual(
            again.session.latest_session_version.workspace_id, self.workspace.pk
        )
        self.assertNotEqual(again.session_id, root.session_id)

    def test_workspace_run_uses_the_selected_copy_of_a_duplicate_id(self):
        self.write_definition(
            "demo/dup_run",
            "task",
            "type: script\ntitle: User run copy\noutput:\n  type: str\n  description: text",
            "printf 'user\\n'",
        )
        self.workspace.workflow_dir = "public/flows"
        self.workspace.save()
        folder = Path(self.workspace.path) / "public" / "flows" / "demo" / "dup_run"
        folder.mkdir(parents=True)
        (folder / "task.md").write_text(
            "---\ntype: script\ntitle: Workspace run copy\noutput:\n  type: str\n  description: text\n---\nprintf 'ws\\n'\n",
            encoding="utf-8",
        )

        url = reverse("webui:flow_definition_run", args=["demo/dup_run"])
        response = self.under_dispatch(
            self.client.post, url, {"scope": f"workspace:{self.workspace.pk}"}
        )
        self.assertEqual(response.status_code, 302)

        root = AgentTaskCall.objects.get(
            task_definition__name="demo/dup_run", parent_taskrun__isnull=True
        )
        self.assertEqual(flow_inspect.load_run(root.pk).title, "Workspace run copy")

    def test_run_from_a_project_definition_uses_its_primary_workspace(self):
        from server.models.project import Project

        project = Project.objects.create(
            name="Run project",
            main_workspace=self.workspace,
            workflow_dir="project-flows",
        )
        self.workspace.parent_project = project
        self.workspace.save()
        folder = Path(self.workspace.path) / "project-flows" / "demo" / "project_task"
        folder.mkdir(parents=True)
        (folder / "task.md").write_text(
            "---\ntype: script\ntitle: Project task\noutput:\n  type: str\n  description: text\n---\nprintf 'project\\n'\n",
            encoding="utf-8",
        )

        url = reverse("webui:flow_definition_run", args=["demo/project_task"])
        response = self.under_dispatch(
            self.client.post, url, {"scope": f"project:{project.pk}"}
        )
        self.assertEqual(response.status_code, 302)

        root = AgentTaskCall.objects.get(
            task_definition__name="demo/project_task", parent_taskrun__isnull=True
        )
        self.assertEqual(root.session.latest_session_version.workspace_id, self.workspace.pk)
        self.assertEqual(root.session.parent_project_id, project.pk)

    def test_same_id_in_two_scopes_opens_the_selected_one(self):
        self.write_definition(
            "demo/dup",
            "task",
            "type: script\ntitle: User copy\noutput:\n  type: str\n  description: text",
            "printf 'user\\n'",
        )
        self.workspace.workflow_dir = "public/flows"
        self.workspace.save()
        folder = Path(self.workspace.path) / "public" / "flows" / "demo" / "dup"
        folder.mkdir(parents=True)
        (folder / "task.md").write_text(
            "---\ntype: script\ntitle: Workspace copy\noutput:\n  type: str\n  description: text\n---\nprintf 'ws\\n'\n",
            encoding="utf-8",
        )

        page = self.client.get(reverse("webui:flow_definitions")).content.decode()
        self.assertIn("User copy", page)
        self.assertIn("Workspace copy", page)

        user_detail = self.client.get(
            reverse("webui:flow_definition", args=["demo/dup"]), {"scope": "user"}
        ).content.decode()
        self.assertIn("<title>User copy · Flows · AgentOne</title>", user_detail)
        self.assertNotIn("<title>Workspace copy · Flows · AgentOne</title>", user_detail)

        workspace_detail = self.client.get(
            reverse("webui:flow_definition", args=["demo/dup"]),
            {"scope": f"workspace:{self.workspace.pk}"},
        ).content.decode()
        self.assertIn("<title>Workspace copy · Flows · AgentOne</title>", workspace_detail)
        self.assertNotIn("<title>User copy · Flows · AgentOne</title>", workspace_detail)

    def test_new_definition_page_loads_a_template(self):
        response = self.client.get(reverse("webui:flow_definition_new"), {"kind": "workflow"})
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("type: workflow", body)
        self.assertIn("New workflow", body)
        self.assertIn('id="flow-example"', body)
        self.assertIn('id="flow-templates"', body)
        self.assertNotIn('name="kind"', body)
        self.assertNotIn('id="flow-task-type"', body)

    def test_new_definition_can_save_to_a_workspace_scope(self):
        self.workspace.workflow_dir = "public/flows"
        self.workspace.save()
        scope = f"workspace:{self.workspace.pk}"
        source = (
            "---\ntype: script\ntitle: Workspace new\noutput:\n  type: str\n  description: text\n---\nprintf 'x\\n'\n"
        )

        page = self.client.get(
            reverse("webui:flow_definition_new"), {"kind": "task", "scope": scope}
        )
        self.assertEqual(page.status_code, 200)
        page_body = page.content.decode()
        self.assertIn('name="scope"', page_body)
        self.assertIn(f"Workspace · {self.workspace.name}", page_body)
        self.assertIn(str(Path(self.workspace.path) / "public" / "flows"), page_body)

        response = self.client.post(
            reverse("webui:flow_definition_new"),
            {
                "domain": "demo",
                "name": "in_ws",
                "task_type": "script",
                "scope": scope,
                "source": source,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn(f"scope=workspace%3A{self.workspace.pk}", response["Location"])
        target = Path(self.workspace.path) / "public" / "flows" / "demo" / "in_ws" / "task.md"
        self.assertTrue(target.is_file())
        self.assertFalse((self._home() / "workflows" / "demo" / "in_ws").exists())

        detail = self.client.get(
            reverse("webui:flow_definition", args=["demo/in_ws"]), {"scope": scope}
        ).content.decode()
        self.assertIn("Workspace new", detail)
        self.assertIn(str(target.parent), detail)

    def test_new_task_page_has_a_task_type_picker_and_example(self):
        response = self.client.get(
            reverse("webui:flow_definition_new"), {"kind": "task", "type": "prompt"}
        )
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("New task", body)
        self.assertIn('id="flow-task-type"', body)
        self.assertIn('id="flow-example"', body)
        self.assertIn('id="flow-templates"', body)
        self.assertNotIn('name="kind"', body)
        self.assertRegex(body, r'<option value="prompt" selected>prompt</option>')

    def test_new_definition_post_creates_the_file(self):
        source = (
            "---\n"
            "type: script\n"
            "title: Echo\n"
            "output:\n"
            "  type: str\n"
            "  description: text\n"
            "---\n"
            "printf 'hi\\n'\n"
        )
        response = self.client.post(
            reverse("webui:flow_definition_new"),
            {"domain": "demo", "name": "echo_new", "task_type": "script", "source": source},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"], reverse("webui:flow_definition", args=["demo/echo_new"]) + "?scope=user"
        )
        self.assertTrue((self._home() / "workflows" / "demo" / "echo_new" / "task.md").is_file())

    def test_new_definition_post_rejects_invalid_source(self):
        response = self.client.post(
            reverse("webui:flow_definition_new"),
            {"domain": "demo", "name": "broken", "task_type": "script", "source": "   "},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("empty", response.content.decode())
        self.assertFalse((self._home() / "workflows" / "demo" / "broken").exists())

    def test_definition_detail_shows_source_run_form_and_recent_runs(self):
        self.define_review_then_record()
        response = self.client.get(reverse("webui:flow_definition", args=["demo/review_then_record"]))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("Start run", body)
        self.assertIn("type: workflow", body)
        self.assertIn("Recent runs", body)
        self.assertIn('data-flow-mode-btn="source"', body)
        self.assertIn('id="flow-source-text"', body)
        self.assertIn("Folder", body)
        self.assertIn(str(self._home() / "workflows" / "demo" / "review_then_record"), body)
        self.assertIn("<code>workflow.md</code>", body)

    def test_definition_view_renders_steps_as_cards(self):
        self.define_review_then_record()

        body = self.client.get(
            reverse("webui:flow_definition", args=["demo/review_then_record"])
        ).content.decode()

        self.assertIn("flow-step-card", body)
        self.assertIn("flow-step-badge", body)
        self.assertIn("demo/record", body)
        self.assertIn('data-flow-pane="view"', body)
        self.assertIn('data-flow-pane="source"', body)

    def test_definition_detail_resolves_relative_step_targets(self):
        self.write_definition(
            "demo/parent/child",
            "task",
            "type: script\ntitle: Child task\noutput:\n  type: str\n  description: text",
            "printf 'child\\n'",
        )
        self.write_definition(
            "demo/parent",
            "workflow",
            """type: workflow
outputs:
  text:
    type: str
    description: text
    from: "{{ steps.child.output }}"
""",
            """```yaml
steps:
  - id: child
    task: child
```
""",
        )

        body = self.client.get(
            reverse("webui:flow_definition", args=["demo/parent"])
        ).content.decode()

        self.assertNotIn("was not found", body)
        self.assertNotIn("This definition cannot run", body)
        self.assertIn("Child task", body)
        self.assertIn("demo/parent/child", body)
        self.assertIn(
            f'href="{reverse("webui:flow_definition", args=["demo/parent/child"])}?scope=user"',
            body,
        )

    def test_definition_detail_graph_mode_shows_step_graph_with_edges(self):
        self.write_definition(
            "demo/parent/child",
            "task",
            "type: script\ntitle: Child task\ninputs:\n  word:\n    type: str\n    description: word\n    required: false\noutput:\n  type: str\n  description: text",
            "printf 'child\\n'",
        )
        self.write_definition(
            "demo/parent",
            "workflow",
            """type: workflow
outputs:
  text:
    type: str
    description: text
    from: "{{ steps.second.output }}"
""",
            """```yaml
steps:
  - id: first
    task: child
  - id: second
    task: child
    needs: [first]
    inputs:
      word: "{{ steps.first.output }}"
```
""",
        )

        body = self.client.get(
            reverse("webui:flow_definition", args=["demo/parent"]), {"mode": "graph"}
        ).content.decode()

        self.assertIn('data-flow-mode="graph"', body)
        self.assertIn('data-flow-mode-btn="graph"', body)
        self.assertIn('data-flow-pane="graph"', body)
        self.assertIn("data-flow-graph", body)
        self.assertIn("Step graph", body)
        # Canonical (relative-resolved) target and edge data for the JS drawing.
        self.assertIn("demo/parent/child", body)
        self.assertIn('"from": "first"', body)
        self.assertIn('"to": "second"', body)
        self.assertIn("needs", body)
        self.assertIn("data", body)
        self.assertIn("Connections", body)
        self.assertNotIn("was not found", body)
        # Layer indices drive skip-edge routing in the page script.
        self.assertIn('data-layer-index="0"', body)
        self.assertIn('data-layer-index="1"', body)
        # The partial's explanatory comment must not leak into the page.
        self.assertNotIn("{# Static workflow graph", body)
        self.assertNotIn("{% comment %}", body)

    def _define_nested_workflows(self):
        self.write_definition(
            "demo/leaf",
            "task",
            "type: script\ntitle: Leaf\ninputs:\n  word:\n    type: str\n    description: word\n    required: false\noutput:\n  type: str\n  description: text",
            "printf 'leaf\\n'",
        )
        self.write_definition(
            "demo/mid",
            "workflow",
            """type: workflow
outputs:
  text:
    type: str
    description: text
    from: "{{ steps.inner2.output }}"
""",
            """```yaml
steps:
  - id: inner
    task: demo/leaf
  - id: inner2
    task: demo/leaf
    needs: [inner]
    retry:
      attempts: 2
    inputs:
      word: "{{ steps.inner.output }}"
```
""",
        )
        self.write_definition(
            "demo/top",
            "workflow",
            """type: workflow
outputs:
  text:
    type: str
    description: text
    from: "{{ steps.last.output }}"
""",
            """```yaml
steps:
  - id: first
    task: demo/leaf
  - id: mid
    workflow: demo/mid
    needs: [first]
  - id: last
    task: demo/leaf
    needs: [mid]
    inputs:
      word: "{{ steps.mid.outputs.text }}"
```
""",
        )

    def test_definition_graph_depth_one_keeps_subworkflows_collapsed(self):
        self._define_nested_workflows()

        body = self.client.get(
            reverse("webui:flow_definition", args=["demo/top"]),
            {"mode": "graph", "depth": "1"},
        ).content.decode()

        self.assertIn('data-node-id="mid"', body)
        self.assertNotIn(">sub-workflow<", body)
        self.assertNotIn('data-node-id="mid/inner"', body)
        self.assertIn('aria-current="true">1<', body)
        # Nothing expanded at depth 1, so no group boxes.
        self.assertIn('id="flow-definition-graph-groups" type="application/json">[]<', body)

    def test_definition_graph_depth_two_expands_subworkflows(self):
        self._define_nested_workflows()

        body = self.client.get(
            reverse("webui:flow_definition", args=["demo/top"]),
            {"mode": "graph", "depth": "2"},
        ).content.decode()

        self.assertNotIn('data-node-id="mid"', body)
        self.assertIn('data-node-id="mid/inner"', body)
        self.assertIn('data-node-id="mid/inner2"', body)
        self.assertIn("in mid", body)
        # Entry inheritance, internal edge, and exit rewiring.
        self.assertIn('"from": "first"', body)
        self.assertIn('"to": "mid/inner"', body)
        self.assertIn('"from": "mid/inner"', body)
        self.assertIn('"to": "mid/inner2"', body)
        self.assertIn('"from": "mid/inner2"', body)
        self.assertIn('"to": "last"', body)
        self.assertIn('aria-current="true">2<', body)
        # Group box data for the expanded sub-workflow.
        self.assertIn('id="flow-definition-graph-groups"', body)
        self.assertIn('"label": "mid"', body)
        self.assertIn('"target": "demo/mid"', body)
        self.assertIn('"mid/inner2"', body)
        # IO as flag pills, inputs left (needs first, specially coloured)
        # and outputs right; no per-dep chips.
        self.assertIn('class="flow-graph-flag flow-graph-flag-needs"', body)
        self.assertIn("needs: mid", body)
        # Input pills show only the name; the binding (source step) is in the tooltip.
        self.assertIn(">word<", body)
        self.assertIn("steps.inner.output", body)
        self.assertNotIn("word ← inner", body)
        self.assertIn(">→ result<", body)
        self.assertIn('flow-graph-node-io-inputs', body)
        self.assertIn('flow-graph-node-io-outputs', body)
        self.assertLess(
            body.index('flow-graph-node-io-inputs'),
            body.index('flow-graph-node-io-outputs'),
        )
        self.assertNotIn('class="flow-graph-dep"', body)
        # Options (map/when/retry/…) sit above the IO flags, in their own
        # stacked container below the target — not mixed into inputs/outputs.
        self.assertIn('flow-graph-node-options', body)
        self.assertIn("retry ×2", body)
        options_at = body.index('flow-graph-node-options')
        retry_at = body.index("retry ×2")
        self.assertLess(options_at, retry_at)
        self.assertLess(retry_at, body.index('flow-graph-node-io-inputs', retry_at))

    def test_task_definition_has_no_graph_mode(self):
        self.define_record()

        body = self.client.get(
            reverse("webui:flow_definition", args=["demo/record"])
        ).content.decode()

        self.assertNotIn('data-flow-mode-btn="graph"', body)
        self.assertNotIn('data-flow-pane="graph"', body)

    def test_task_view_renders_the_script_body(self):
        self.define_record()

        body = self.client.get(
            reverse("webui:flow_definition", args=["demo/record"])
        ).content.decode()

        self.assertIn("flow-body-code", body)
        self.assertIn("printf &#x27;recorded", body)

    def test_definition_save_validates_before_writing(self):
        self.define_record()
        url = reverse("webui:flow_definition_save", args=["demo/record"])
        path = self._home() / "workflows" / "demo" / "record" / "task.md"
        original = path.read_text()

        invalid = self.client.post(url, {"source": "---\ntype: script\ninputs: [\n---\n"})
        self.assertEqual(invalid.status_code, 200)
        self.assertIn("role=\"alert\"", invalid.content.decode())
        self.assertEqual(path.read_text(), original)

        valid = original.replace("recorded", "changed")
        saved = self.client.post(url, {"source": valid})
        self.assertEqual(saved.status_code, 302)
        self.assertIn("changed", path.read_text())

    def test_definition_save_refuses_repo_definitions(self):
        from runtime.workflows import catalog

        root = catalog.definition_roots()[1]
        folder = root.path / "demo" / "repo_only"
        folder.mkdir(parents=True)
        (folder / "task.md").write_text(
            "---\ntype: script\noutput:\n  type: str\n  description: text\n---\nprintf 'x\\n'\n",
            encoding="utf-8",
        )
        self.addCleanup(lambda: shutil.rmtree(folder.parent, ignore_errors=True))

        url = reverse("webui:flow_definition_save", args=["demo/repo_only"])
        response = self.client.post(url, {"source": "---\ntype: script\n---\nprintf 'y\\n'\n"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("read-only", self.client.get(url.replace("/save", "")).content.decode())

    # -- starting and controlling runs ----------------------------------

    def test_start_run_from_definition_redirects_to_the_run(self):
        self.define_review_then_record()
        url = reverse("webui:flow_definition_run", args=["demo/review_then_record"])
        response = self.under_dispatch(self.client.post, url, {})
        self.assertEqual(response.status_code, 302)

        root = AgentTaskCall.objects.get(
            task_definition__name="demo/review_then_record", parent_taskrun__isnull=True
        )
        self.assertEqual(response["Location"], reverse("webui:flow_run", args=[root.pk]))
        self.assertEqual(root.session.session_type, SessionType.WORKFLOW_RUN)

    def test_start_run_requires_declared_inputs(self):
        self.write_definition(
            "demo/needs_word",
            "task",
            "type: script\ninputs:\n  word:\n    type: str\n    description: word\n    required: true\noutput:\n  type: str\n  description: text",
            "printf '%s\\n' \"$TASK_INPUT_WORD\"",
        )
        url = reverse("webui:flow_definition_run", args=["demo/needs_word"])
        response = self.under_dispatch(self.client.post, url, {})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"], reverse("webui:flow_definition", args=["demo/needs_word"]) + "?scope=user"
        )
        self.assertFalse(
            AgentTaskCall.objects.filter(task_definition__name="demo/needs_word").exists()
        )

    def test_run_detail_and_body_fragment_render(self):
        self.define_review_then_record()
        root = self.start("demo/review_then_record")

        page = self.client.get(reverse("webui:flow_run", args=[root.pk]))
        self.assertEqual(page.status_code, 200)
        body = page.content.decode()
        self.assertIn('id="flow-run-body"', body)
        self.assertIn("demo/review_then_record", body)
        self.assertIn("Review", body)

        fragment = self.client.get(reverse("webui:flow_run_body", args=[root.pk]), HTTP_HX_REQUEST="true")
        self.assertEqual(fragment.status_code, 200)
        self.assertNotIn("<!DOCTYPE", fragment.content.decode())
        self.assertIn('id="flow-run-body"', fragment.content.decode())

    def test_run_detail_404s_for_unknown_run(self):
        response = self.client.get(reverse("webui:flow_run", args=[999999]))
        self.assertEqual(response.status_code, 404)

    def test_pause_and_resume_actions_toggle_the_session(self):
        self.define_review_then_record()
        root = self.start("demo/review_then_record")
        pause_url = reverse("webui:flow_run_action", args=[root.pk, "pause"])
        resume_url = reverse("webui:flow_run_action", args=[root.pk, "resume"])

        paused = self.client.post(pause_url)
        self.assertEqual(paused.status_code, 302)
        self.assertTrue(SessionModel.objects.get(pk=root.session_id).is_paused)

        resumed = self.under_dispatch(self.client.post, resume_url)
        self.assertEqual(resumed.status_code, 302)
        self.assertFalse(SessionModel.objects.get(pk=root.session_id).is_paused)

    def test_stop_marks_the_run_stopped(self):
        self.define_review_then_record()
        root = self.start("demo/review_then_record")
        url = reverse("webui:flow_run_action", args=[root.pk, "stop"])
        response = self.client.post(url)
        self.assertEqual(response.status_code, 302)

        root.refresh_from_db()
        self.assertEqual(root.status_detail, TaskCallStatusDetail.ENDED_STOPPED)
        self.assertEqual(flow_inspect.load_run(root.pk).status, "stopped")

    def test_rerun_redirects_to_a_new_run(self):
        self.define_review_then_record()
        root = self.start("demo/review_then_record")
        url = reverse("webui:flow_run_action", args=[root.pk, "rerun"])
        response = self.under_dispatch(self.client.post, url)
        self.assertEqual(response.status_code, 302)
        self.assertNotEqual(response["Location"], reverse("webui:flow_run", args=[root.pk]))
        self.assertEqual(
            AgentTaskCall.objects.filter(
                task_definition__name="demo/review_then_record", parent_taskrun__isnull=True
            ).count(),
            2,
        )

    def test_gate_answer_by_label_from_the_run_page(self):
        self.define_review_then_record()
        root = self.start("demo/review_then_record")
        gate = self.gate_call(root)
        url = reverse("webui:flow_gate_answer", args=[root.pk, gate.pk])
        response = self.under_dispatch(self.client.post, url, {"label": "Approve"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("webui:flow_run", args=[root.pk]))

        root.refresh_from_db()
        self.assertEqual(flow_inspect.load_run(root.pk).status, "done")

    def test_gate_answer_rejects_empty_choice(self):
        self.define_review_then_record()
        root = self.start("demo/review_then_record")
        gate = self.gate_call(root)
        url = reverse("webui:flow_gate_answer", args=[root.pk, gate.pk])
        response = self.under_dispatch(self.client.post, url, {"label": "", "text": "   "})
        self.assertEqual(response.status_code, 302)
        root.refresh_from_db()
        self.assertNotEqual(flow_inspect.load_run(root.pk).status, "done")

    # -- helpers ---------------------------------------------------------

    def _home(self):
        from runtime.paths import agentone_home

        return agentone_home()
