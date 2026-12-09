"""Desktop validation for task form values before the canonical proposal review."""

from pydantic import ValidationError

from .gate_spec import GateError
from .portable import Task
from .project_workspace import gate_declarations
from .worktree import Change, Worktrees

REQUIRED = {
    "id": "Task ID is required.", "milestone": "Select an existing milestone.",
    "title": "Enter a title.", "objective": "Enter an objective.", "spec": "Enter a specification reference.",
    "scope": "Specify at least one exact writable file.", "acceptance": "Enter an acceptance criterion.",
}


class TaskFormError(ValueError):
    def __init__(self, fields):
        self.fields = fields
        super().__init__("\n".join(fields.values()))


def task_from_form(values, view=None, existing=None):
    data = dict(values)
    style = data.pop("style")
    for key in ("depends_on", "scope"):
        data[key] = [item.strip() for item in data[key].split(",") if item.strip()]
    errors = {key: message for key, message in REQUIRED.items() if not data[key]}
    if view:
        if data["milestone"] not in {item.id for item in view.plan.milestones}:
            errors["milestone"] = REQUIRED["milestone"]
        known = {item.id for item in view.plan.tasks}
        if existing is None and data["id"] in known:
            errors["id"] = "That task ID already exists. Select it in Plan and use Edit selected task."
        if data["id"] in data["depends_on"]:
            errors["depends_on"] = "A task cannot depend on itself."
        elif len(set(data["depends_on"])) != len(data["depends_on"]):
            errors["depends_on"] = "List each prerequisite only once."
        elif set(data["depends_on"]) - known:
            errors["depends_on"] = "A selected prerequisite does not exist in this plan."
    try:
        Worktrees._scope(tuple(Change("M", item) for item in data["scope"]), tuple(data["scope"]),
                         ("tests", ".gitignore"))
    except GateError:
        errors["scope"] = "Use distinct project-relative writable file paths outside protected paths."
    if errors:
        raise TaskFormError(errors)
    data["acceptance"] = [data["acceptance"]]
    if existing is not None:
        data.update(required=existing.required, readiness=existing.readiness)
    try:
        return Task(**data, gates=gate_declarations(style))
    except ValidationError as exc:
        errors = {error["loc"][0]: (
            "Use a task ID without spaces." if error["loc"][0] == "id"
            else REQUIRED.get(error["loc"][0], "Review the prerequisite IDs and task fields.")
        ) for error in exc.errors(include_input=False)}
        raise TaskFormError(errors) from exc
