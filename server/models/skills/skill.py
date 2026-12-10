from __future__ import annotations

from typing import Any

from django.db import models

from server.models.observables import ObservableMixin
from server.models.skills.skill_version import SkillModelVersion
from runtime.observable_keys import id_values, relation_key, root_key, row_key, val, values_for


class SkillModel(ObservableMixin, models.Model):
    """A skill group that versions its configuration over time."""


    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    name = models.CharField(default="", max_length=255, help_text="")
    latest_skill_version = models.ForeignKey(SkillModelVersion,default=None,null=True,on_delete=models.SET_NULL,related_name="related_newest_skill")

    parent_agent = models.ForeignKey("server.AgentModel",default=None,null=True,blank=True,on_delete=models.CASCADE,related_name="related_skills")
    parent_project = models.ForeignKey("server.Project",default=None,null=True,blank=True,on_delete=models.CASCADE,related_name="related_skills")
    parent_skill = models.ForeignKey("self",default=None,null=True,blank=True,on_delete=models.CASCADE,related_name="related_skills")
    # manifest_dir: directory holding this skill's skill.md (set by the
    # loader; blank for rows predating the field or created ad hoc).
    manifest_dir: str = models.CharField(max_length=1024, default="", blank=True)
    # Set by the loader when no manifest supplies this skill anymore. The
    # row (and all its versions) is kept so history stays intact.
    is_archived: bool = models.BooleanField(default=False)

    def observable_keys(self, previous=None):
        keys = [row_key(self, self.pk)]
        archived = values_for(self.is_archived, previous, "is_archived")
        for field in ("parent_agent", "parent_project", "parent_skill"):
            for value in id_values(self, previous, field):
                base = relation_key(self, field, value)
                keys.append(base)
                keys.extend(f"{base}@is_archived:{val(flag)}" for flag in archived)
        if not (self.parent_agent_id or self.parent_project_id or self.parent_skill_id):
            keys.extend(f"{root_key(self)}@is_archived:{val(flag)}" for flag in archived)
        return keys

    def refresh_from_disk(self, details=None) -> None:
        """Reload this skill (and child scripts) from disk."""
        from pathlib import Path

        from runtime.paths import model_manifest_dir
        from registry.loader.load_skill_manifest import load_skill_manifest
        from runtime.refresh import install_repo_for_path

        skill_dir = model_manifest_dir(self, "skill", self.name, self.parent_project)
        md = skill_dir / "skill.md"
        if not md.is_file() and (self.manifest_dir or "").strip():
            md = Path(self.manifest_dir) / "skill.md"
            skill_dir = md.parent
        if details is None:
            details = []
        _source_root, install_repo = install_repo_for_path(skill_dir)
        try:
            install_repo.sync()
        except Exception:  # pylint: disable=broad-exception-caught
            pass
        load_skill_manifest(
            md,
            install_repo=install_repo,
            parent_project=self.parent_project,
            parent_agent=self.parent_agent,
            details=details,
        )
        self.refresh_from_db()
