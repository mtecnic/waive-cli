"""Scenario builders: the model's side of an example, as SSE bytes.

Built only from `tests.scripted.text_turn` and `tool_turn`, so every scenario goes
through the real parser and the real delta assembler. Each builder returns the
bodies for `scripted_cli(example, *bodies, workspace=...)`; a scenario that needs the
loop to run a tool and then stop is a tool turn followed by a text turn, because the
loop keeps asking the model until it answers with text.

Argument shapes are the tools' own input models: `write_file` (path, content),
`exit_plan` (title, plan -- at least 20 characters), `delegate` (goals, context,
write), `browser` (action, url).
"""

from __future__ import annotations

from tests.scripted import text_turn, tool_turn

PLAN_TITLE = "Template plan"
PLAN_BODY = (
    "## Steps\n\n"
    "- [ ] Read the existing README\n"
    "- [ ] Write the one-line summary\n"
    "- [ ] Run the tests\n"
)


def write_then_done(path: str, content: str, *, done: str = "done") -> tuple[bytes, bytes]:
    """One `write_file` call, then the closing text."""
    return (
        tool_turn(("c1", "write_file", {"path": path, "content": content})),
        text_turn(done),
    )


def plan_reply() -> tuple[bytes]:
    """A planning turn that answers in text: a markdown plan with checkbox steps,
    the shape `waive run --plan` writes to PLAN.md when the model never calls
    `exit_plan`."""
    return (text_turn(f"# {PLAN_TITLE}\n\n{PLAN_BODY}"),)


def exit_plan_call() -> tuple[bytes, bytes]:
    """The model submits its plan through `exit_plan`, then stops."""
    return (
        tool_turn(("c1", "exit_plan", {"title": PLAN_TITLE, "plan": PLAN_BODY})),
        text_turn("plan submitted"),
    )


def metric_edits(data: str = "data.txt", extra: str = "extra.txt") -> tuple[bytes, ...]:
    """Three goal-loop turns against a minimised number: 5 (kept), 9 plus a stray
    file (reverted), 3 (kept). The shape of tests/test_metric_loop.py::TestThroughGit."""
    return (
        tool_turn(("c1", "write_file", {"path": data, "content": "5\n"})),
        text_turn("set 5"),
        tool_turn(
            ("c2", "write_file", {"path": data, "content": "9\n"}),
            ("c3", "write_file", {"path": extra, "content": "junk\n"}),
        ),
        text_turn("set 9"),
        tool_turn(("c4", "write_file", {"path": data, "content": "3\n"})),
        text_turn("set 3"),
    )


def delegate_call(goals: list[str], *, write: bool = True, context: str = "") -> tuple[bytes, bytes]:
    """One `delegate` call with the given goals, then the closing text."""
    return (
        tool_turn(("c1", "delegate", {"goals": list(goals), "context": context, "write": write})),
        text_turn("delegated"),
    )


def browser_open(url: str) -> tuple[bytes, bytes]:
    """`browser(action="goto")` on ``url``, then the closing text."""
    return (
        tool_turn(("c1", "browser", {"action": "goto", "url": url})),
        text_turn("opened"),
    )


def init_reply(body: str = "# Agents\n\nRun `pytest -q` before you finish.\n") -> tuple[bytes]:
    """`waive init`'s draft: the file inside a fence. ramp takes the *last* fenced
    block of the reply (`ramp.context.init_prompt.extract`)."""
    return (text_turn(f"Here is a first draft:\n\n```markdown\n{body.rstrip()}\n```\n"),)
