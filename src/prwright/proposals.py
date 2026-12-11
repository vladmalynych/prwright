"""Typed write proposals (README 3.6, 5.12).

Steps never write to GitHub. They return a `ProposalSet`, which the Applier
validates (kinds, caps, dependencies) and executes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from prwright.github.port import Reaction


class _Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    depends_on: tuple[str, ...] = ()


class UpsertStatusComment(_Proposal):
    """Write `state_patch` into the issue's state and re-render the status comment."""

    kind: Literal["upsert_status_comment"] = "upsert_status_comment"
    issue: int
    state_patch: dict[str, Any] = Field(default_factory=dict)
    status_line: str = ""


class UpsertBriefComment(_Proposal):
    kind: Literal["upsert_brief_comment"] = "upsert_brief_comment"
    issue: int
    body: str


class PostReportComment(_Proposal):
    kind: Literal["post_report_comment"] = "post_report_comment"
    issue: int  # issue or PR number
    body: str
    # Prefix the neutralized body with a real @owner mention, so GitHub notifies the owner.
    mention_owner: bool = False


class ProjectLabels(_Proposal):
    kind: Literal["project_labels"] = "project_labels"
    issue: int


class SliceSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str
    body: str


class CreateSlices(_Proposal):
    kind: Literal["create_slices"] = "create_slices"
    parent: int
    slices: tuple[SliceSpec, ...]
    base_sha: str | None = None  # recorded as the parent's `split_base_sha`


class CreateFixSlice(_Proposal):
    kind: Literal["create_fix_slice"] = "create_fix_slice"
    parent: int
    round: int
    title: str
    body: str


class CreateFollowUpIssue(_Proposal):
    """One top-level issue that builds the open reviewer follow-ups of `feature`."""

    kind: Literal["create_follow_up_issue"] = "create_follow_up_issue"
    feature: int
    title: str
    body: str


class CloseIssue(_Proposal):
    kind: Literal["close_issue"] = "close_issue"
    issue: int
    reason: Literal["completed"] = "completed"


class PushBranch(_Proposal):
    kind: Literal["push_branch"] = "push_branch"
    issue: int
    branch: str
    patch_file: str
    base_sha: str
    commit_message: str
    is_fix: bool = False


class OpenPr(_Proposal):
    kind: Literal["open_pr"] = "open_pr"
    issue: int
    title: str
    head: str
    base: str
    body: str
    draft: bool
    labels: tuple[str, ...] = ()  # PR projection labels (README 5.14)


class UpdatePr(_Proposal):
    kind: Literal["update_pr"] = "update_pr"
    pr: int
    body: str
    labels: tuple[str, ...] = ()


class MarkReady(_Proposal):
    kind: Literal["mark_ready"] = "mark_ready"
    pr: int


class TickCriteria(_Proposal):
    """Tick proved criteria: brief `AC-n` ids (and the issue criteria they cover) and
    issue criteria by position (README 5.3, 6.8). Only `[ ]` -> `[x]` may change."""

    kind: Literal["tick_criteria"] = "tick_criteria"
    issue: int
    brief_acs: tuple[str, ...] = ()
    items: tuple[int, ...] = ()


class ConvertToDraft(_Proposal):
    kind: Literal["convert_to_draft"] = "convert_to_draft"
    pr: int


class MergePr(_Proposal):
    """Merge an approved agent PR whose CI passed on `head_sha` (README 6.8, R-MERGE-1)."""

    kind: Literal["merge_pr"] = "merge_pr"
    pr: int
    issue: int
    head_sha: str


class RerunFailedJobs(_Proposal):
    kind: Literal["rerun_failed_jobs"] = "rerun_failed_jobs"
    run_id: int


class AddReaction(_Proposal):
    kind: Literal["add_reaction"] = "add_reaction"
    comment_id: int
    content: Reaction


class Dispatch(_Proposal):
    kind: Literal["dispatch"] = "dispatch"
    workflow: str
    inputs: dict[str, str]


class Noop(_Proposal):
    kind: Literal["noop"] = "noop"
    reason: str = ""


Proposal = Annotated[
    UpsertStatusComment
    | UpsertBriefComment
    | PostReportComment
    | ProjectLabels
    | CreateSlices
    | CreateFixSlice
    | CreateFollowUpIssue
    | CloseIssue
    | PushBranch
    | OpenPr
    | UpdatePr
    | MarkReady
    | TickCriteria
    | ConvertToDraft
    | MergePr
    | RerunFailedJobs
    | AddReaction
    | Dispatch
    | Noop,
    Field(discriminator="kind"),
]

#: Maximum proposals of each kind in one run (R-APPLY-1). `None` means unlimited.
KIND_CAPS: dict[str, int | None] = {
    "upsert_status_comment": 2,
    "upsert_brief_comment": 1,
    "post_report_comment": 1,
    "project_labels": 4,
    "create_slices": 1,
    "create_fix_slice": 1,
    "create_follow_up_issue": 1,
    "close_issue": 1,
    "push_branch": 1,
    "open_pr": 1,
    "update_pr": 1,
    "mark_ready": 1,
    "tick_criteria": 1,
    "convert_to_draft": 1,
    "merge_pr": 1,
    "rerun_failed_jobs": 1,
    "add_reaction": 2,
    "dispatch": 2,
    "noop": None,
}


class ProposalSet(BaseModel):
    """The `proposals.json` file handed from a work job to an apply job."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    run_id: int = 0
    step: str
    target: dict[str, int]
    proposals: list[Proposal] = Field(default_factory=list)

    def add(self, proposal: _Proposal) -> str:
        self.proposals.append(proposal)  # type: ignore[arg-type]
        return proposal.id

    def next_id(self) -> str:
        return f"p{len(self.proposals) + 1}"

    def write(self, path: Path) -> None:
        path.write_text(self.model_dump_json(indent=2), encoding="utf-8")

    @classmethod
    def read(cls, path: Path) -> ProposalSet:
        return cls.model_validate(json.loads(path.read_text(encoding="utf-8")))
