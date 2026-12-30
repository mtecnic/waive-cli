"""System prompt assembly (ARCH.md §5).

The prompt is built **once per conversation and then frozen**. That is the prompt-cache
invariant: providers cache on a byte-identical prefix, and a system prompt that changes
between turns invalidates the cache every time, which on a local 27B model is the
difference between a fast first token and several seconds of re-prefill.

The previous implementation of this project inverted this. It had a cache, but keyed it
on the *user's current query*, so the prompt was rebuilt on every single turn -- the
exact opposite of the stated design principle.

Anything that legitimately changes per turn (the current task, tool results, elapsed
state) belongs in messages, not here. Skills are the one judgement call: they are
task-dependent, so they are selected from the *first* user message of a conversation
and then held fixed, rather than re-selected per turn.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ramp.context import project, workspace
from ramp.context.memory import MemoryStore
from ramp.context.prompt import build_base_prompt, build_subagent_prompt, format_section
from ramp.context.skills import SkillManager
from ramp.util.detached import run_detached
from ramp.util.log import get_logger

log = get_logger(__name__)


@dataclass(slots=True)
class PromptParts:
    """The assembled pieces, kept separately so the UI can show what went in."""

    base: str
    memory: str = ""
    project_instructions: str = ""
    skills: str = ""
    workspace_snapshot: str = ""
    environment: str = ""
    repo_map: str = ""

    def render(self) -> str:
        sections = [
            self.base,
            format_section("environment", self.environment),
            format_section("workspace", self.workspace_snapshot),
            format_section("repo-map", self.repo_map),
            format_section("project-instructions", self.project_instructions),
            format_section("memory", self.memory),
            format_section("skills", self.skills),
        ]
        return "\n\n".join(s for s in sections if s.strip())

    def sizes(self) -> dict[str, int]:
        return {
            "base": len(self.base),
            "memory": len(self.memory),
            "project": len(self.project_instructions),
            "skills": len(self.skills),
            "workspace": len(self.workspace_snapshot),
            "repo_map": len(self.repo_map),
        }


@dataclass
class ContextBuilder:
    """Assembles and then freezes one conversation's system prompt."""

    workdir: Path
    memory: MemoryStore | None = None
    skills: SkillManager | None = None
    include_planning: bool = True
    plan_mode: bool = False
    #: The configured `permission.plan_notes` globs, rendered into the plan-mode
    #: prompt so it never lies about what may be written. Config-fixed, prompt-safe.
    plan_notes: tuple[str, ...] = ()
    model_ref: str | None = None
    # What the model ref actually resolved to, and where. Set by the agent loop just
    # before the first build -- it resolves the model on the line above, and the answer
    # is fixed for the session, so it belongs in the frozen prompt rather than in a note.
    served_model: str | None = None
    # The session's scratch directory. Fixed for the session, so it belongs in the
    # frozen prompt; None for contexts built without a runtime (tests, bare loops).
    scratch_dir: Path | None = None
    served_endpoint: str | None = None
    # A delegated worker gets a different prompt entirely, not the main one with
    # sections switched off -- see prompt.build_subagent_prompt.
    subagent: bool = False
    # And a *writing* one gets a different prompt again. The read-only subagent prompt
    # states outright that it cannot edit files or run commands, so handing those tools
    # to an agent holding it produces one that has them and believes it does not.
    subagent_write: bool = False
    # No one is watching: cron, evals, or a piped `waive run`. Changes what the prompt
    # says to do when blocked.
    non_interactive: bool = False
    skill_index_budget: int = 4000
    #: Characters one project instruction file may contribute. Defaults to the old fixed
    #: cap so a caller that does not know the model's window is never worse off;
    #: `project.budget_for` derives the real figure from the window at session start.
    project_budget: int = project.MAX_FILE_CHARS
    #: Characters for the ranked repository map (`context/repomap.py`); 0 leaves it out.
    #: Never built for a read-only subagent, which answers one question.
    repo_map_budget: int = 0
    #: Set by `build`: one line per file the cap cut. Read by the runtime for the
    #: session announcement.
    project_truncated: tuple[str, ...] = ()

    @property
    def _answering_one_question(self) -> bool:
        """A read-only subagent, which gets a deliberately thin prompt.

        It re-paid the full workspace snapshot, the project instructions, the whole
        memory store and a 4KB skill index on every errand -- none of which it can act
        on, because it exists to answer one question and stop. Delegation only pays for
        itself if a subagent is cheap, and this was most of what made it not.

        A *writing* subagent keeps all of it: it is doing real work in a real tree and
        needs the project's instructions as much as the parent does.
        """
        return self.subagent and not self.subagent_write

    _frozen: str | None = field(default=None, init=False, repr=False)
    _parts: PromptParts | None = field(default=None, init=False, repr=False)
    #: The slow, model-independent sections, computed ahead by `prepare`.
    _prepared: tuple[str, str] | None = field(default=None, init=False, repr=False)
    #: The snapshot, as soon as it exists: `go_without_map` keeps it.
    _snapshot: str | None = field(default=None, init=False, repr=False)

    @property
    def is_frozen(self) -> bool:
        return self._frozen is not None

    @property
    def parts(self) -> PromptParts | None:
        return self._parts

    async def prepare(self) -> None:
        """Compute the slow sections now: the workspace snapshot and the repo map.

        Neither depends on the model or on anything the user types, so a session runs
        this at startup alongside the model checks (`AgentLoop.warm_up`) instead of
        inside the first turn after them. `build` uses the result, and computes it
        itself when nobody called this.
        """
        if self._prepared is not None:
            return
        snapshot = (await workspace.snapshot(self.workdir)).render()
        self._snapshot = snapshot
        repo_map = ""
        if self.repo_map_budget > 0 and not self._answering_one_question:
            from ramp.context.repomap import build_map

            try:
                # Detached, not `to_thread`: a pool thread is joined at exit, and a map
                # of a large folder held the quit of a session that never used it.
                repo_map = await run_detached(build_map, self.workdir, self.repo_map_budget)
            except Exception as exc:  # orientation, never a reason to fail a session
                log.warning("repo map skipped: %s", exc)
        if self._prepared is None:  # `go_without_map` may have settled it meanwhile
            self._prepared = (snapshot, repo_map)

    def go_without_map(self) -> None:
        """Settle the slow sections with what exists: a prompt has waited long enough.

        The snapshot if it was taken, and no repo map. `prepare` keeps running and its
        result is dropped; the prompt it would have fed is already built.
        """
        if self._prepared is None:
            self._prepared = (self._snapshot or "", "")

    async def build(self, first_task: str = "") -> str:
        """Return the system prompt, building it on first call and reusing it after.

        ``first_task`` is accepted for call-site compatibility and deliberately unused:
        nothing in the prompt depends on the turn any more. It used to pick skills, which
        meant the frozen prompt varied with whatever the user typed first.
        """
        del first_task
        if self._frozen is not None:
            return self._frozen

        parts = PromptParts(
            base=(
                build_subagent_prompt(
                    model_ref=self.model_ref,
                    write=self.subagent_write,
                    scratch=self.scratch_dir is not None,
                )
                if self.subagent
                else build_base_prompt(
                    include_planning=self.include_planning,
                    plan_mode=self.plan_mode,
                    non_interactive=self.non_interactive,
                    model_ref=self.model_ref,
                    plan_notes=self.plan_notes,
                    scratch=self.scratch_dir is not None,
                )
            )
        )
        parts.environment = _environment_block(
            self.workdir, self.served_model, self.served_endpoint, self.scratch_dir
        )

        await self.prepare()
        assert self._prepared is not None
        parts.workspace_snapshot, repo_map = self._prepared
        if repo_map:
            parts.repo_map = repo_map

        # A read-only subagent gets the orienting head and no more -- see
        # `SUBAGENT_FILE_CHARS`. Everything else in its prompt is already trimmed for
        # cost; this was the one section that was not, and it was the largest.
        budget = (
            min(self.project_budget, project.SUBAGENT_FILE_CHARS)
            if self._answering_one_question
            else self.project_budget
        )
        instructions = project.load(self.workdir, max_chars=budget)
        if not instructions.is_empty:
            parts.project_instructions = instructions.render()
        # Kept on the builder, not only logged: a project file is the most authoritative
        # text in the prompt, and losing two thirds of it without anyone being told is
        # the failure this reports. `SessionReady` carries it to both front ends.
        #
        # Not reported for a read-only subagent: that trim is ramp's own decision, not a
        # budget the user might want to raise, and one notice per subagent would bury the
        # one that means something.
        if not self._answering_one_question:
            self.project_truncated = tuple(t.describe() for t in instructions.truncated)
            for note in self.project_truncated:
                log.warning("%s", note)

        if self.memory is not None and not self._answering_one_question:
            parts.memory = self.memory.render()

        if self.skills is not None and not self._answering_one_question:
            # An index of what exists, not the bodies. The model pulls a body with the
            # `skill` tool when one matches, which is what lets a skill become relevant
            # at turn five instead of only at turn one.
            parts.skills = self.skills.index(self.skill_index_budget)
            if parts.skills:
                log.info("skill index: %d chars", len(parts.skills))

        self._parts = parts
        self._frozen = parts.render()
        log.info("system prompt frozen (%d chars): %s", len(self._frozen), parts.sizes())
        return self._frozen

    def invalidate(self) -> None:
        """Force a rebuild on the next call.

        Only legitimate at an explicit boundary -- a new conversation, a profile
        switch, or the user editing memory. Calling this mid-conversation defeats
        prompt caching and is what the design exists to prevent.
        """
        self._frozen = None
        self._parts = None
        self._prepared = None
        self._snapshot = None


def _environment_block(
    workdir: Path,
    model: str | None = None,
    endpoint: str | None = None,
    scratch: Path | None = None,
) -> str:
    """Static facts about where the agent is running.

    Deliberately excludes anything time-varying (no timestamp): including one would
    change the prompt on every conversation and, worse, invites the model to reason
    about elapsed time it cannot actually observe.

    The model and endpoint are here because they were nowhere. Asked "which vLLM are we
    hitting?" the agent answered "no vLLM at all -- I run locally; there is no LLM
    endpoint involved in this session", which is confident, wrong, and the sort of thing
    that makes a user distrust everything else it says. Both are fixed for the session,
    so they cost nothing in the frozen prompt.
    """
    import platform
    import sys

    lines = [
        f"Platform: {platform.system()} {platform.release()}",
        f"Python: {sys.version.split()[0]}",
        "Shell: /bin/bash",
        f"Workspace root: {workdir}",
    ]
    if model:
        lines.append(f"You are being served as: {model}")
    if endpoint:
        lines.append(f"Endpoint: {endpoint}")
    if scratch:
        lines.append(
            f"Scratch directory: {scratch} -- yours for working notes, probe scripts and "
            "intermediate output. Outside the workspace: never committed, never in a "
            "diff, shared with this session's subagents, deleted after a week. Read "
            "and write it with the normal file tools."
        )
    return "\n".join(lines)
