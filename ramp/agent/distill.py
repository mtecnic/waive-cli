"""What a finished session taught, kept: facts into memory, procedures into skills.

Nothing in ramp summarised a session into anything that outlived it. Memory was written
only by hand or by the model's own `memory` call, so the same preference was explained
in session after session -- the pain claude-mem exists for -- and a procedure worked
out at turn forty was gone at the next start unless the model thought to `skill_write`
it. This asks once, at the end, with the mechanical model: what here is durable?

Pure logic, like `compaction.py`: a `Completer` is injected, the composition root
supplies the real one, tests supply a scripted one. The reply is one fenced JSON block
validated whole before anything is applied, or the single word NOTHING -- a legal and
common answer. Facts are deduplicated against what memory already says, capped per
session and by the memory budget, and written with provenance so one session's
additions can be forgotten with one `waive memory forget "session <id>"`. Skill edits
are never applied here: they are proposals for `waive skills review`.

Modelled on hermes-agent `agent/background_review.py` -- its "do not capture" list and
its preference for patching a skill that was loaded this session are borrowed nearly
verbatim -- without its every-turn agent fork on the main model.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from ramp.agent.compaction import render_transcript
from ramp.context.memory import PROVENANCE
from ramp.context.skills import MAX_DESCRIPTION, NAME_PATTERN
from ramp.session.message import Message, Role
from ramp.util.log import get_logger

log = get_logger(__name__)

Completer = Callable[[list[dict[str, str]]], Awaitable[str]]

MAX_FACTS_PER_SESSION = 5
MAX_PROPOSALS_PER_SESSION = 2
MAX_FACT_CHARS = 200
MAX_BODY_CHARS = 40_000
#: Fewer visible messages than this is a session that taught nothing; it costs no call.
MIN_MESSAGES_TO_DISTILL = 4
#: The answer's ceiling and the reserve the payload is trimmed against.
DISTILL_TOKENS = 2048
NOTHING = "NOTHING"

DISTILL_PROMPT = """\
You are reviewing a finished agent session to decide what should outlive it.

Two things can. FACTS: durable preferences of the person (how they like work done) or
constraints of the project that are not derivable from the code, each one line under
140 characters, with no task progress and no file-level detail. Scope `user` is only for
how the person likes things done; everything about the project is `project`. SKILLS: a
multi-step procedure worked out here that would be needed again, or a correction the
person made that a skill the session used should encode. Prefer `patch` of a skill in
the PATCHABLE list -- above all one in SKILLS USED -- with a full replacement body.
`create` only for a repeated procedure worth a class-level name. A description says
when the skill applies, in one line.

Do NOT capture: a failure caused by this environment or a missing tool; a negative
claim about what a tool can do; a transient error that resolved; the narrative of this
one task; an unresolved failure dressed up as a procedure; anything already in EXISTING
MEMORY.

Reply with exactly one fenced ```json block of this shape, and nothing else:

```json
{"facts": [{"scope": "project", "text": "..."}],
 "skills": [{"action": "patch", "name": "...", "description": "...", "body": "...", "reason": "..."}]}
```

Both lists may be empty. If nothing here is worth keeping, reply with the single word
NOTHING. Nothing to save is a correct and common answer.
"""

RETRY_NUDGE = (
    "\n\nYour previous reply was not one fenced ```json block of the required shape. "
    "Reply with exactly that, or the single word NOTHING."
)

Scope = Literal["user", "project"]
Action = Literal["patch", "create"]


@dataclass(slots=True)
class Fact:
    scope: str
    text: str


@dataclass(slots=True)
class SkillProposal:
    action: str
    name: str
    description: str
    body: str
    reason: str = ""


@dataclass(slots=True)
class DistillInputs:
    session_id: str
    messages: list[Message]
    #: scope -> existing lines, provenance stripped
    memory: dict[str, list[str]] = field(default_factory=dict)
    #: skills a proposal may patch (the profile's own)
    owned_skills: list[str] = field(default_factory=list)
    #: every other skill name, so `create` cannot shadow one
    other_skills: list[str] = field(default_factory=list)
    skills_used: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    #: characters left under the memory budget
    room: int = 4000


@dataclass(slots=True)
class DistillOutcome:
    performed: bool
    facts: list[Fact] = field(default_factory=list)
    skipped_facts: list[tuple[Fact, str]] = field(default_factory=list)
    proposals: list[SkillProposal] = field(default_factory=list)
    skipped_proposals: list[tuple[SkillProposal, str]] = field(default_factory=list)
    reason: str = ""
    raw: str = ""


# --- the reply ---------------------------------------------------------------------------


class _FactModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Scope
    text: str


class _SkillModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Action
    name: str
    description: str
    body: str
    reason: str = ""


class _Reply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    facts: list[_FactModel] = []
    skills: list[_SkillModel] = []


_FENCE = re.compile(r"```(?:json)?\s*\n(.*?)\n\s*```", re.DOTALL)


def parse_distillation(text: str) -> tuple[list[Fact], list[SkillProposal]] | str:
    """The reply as facts and proposals, or the reason it is unusable."""
    stripped = text.strip()
    if stripped.upper() == NOTHING or stripped == "":
        return [], []
    match = _FENCE.search(stripped)
    body = match.group(1) if match else stripped
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        return f"not JSON ({exc.msg})"
    try:
        reply = _Reply.model_validate(payload)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first.get("loc", ()))
        return f"wrong shape at {where or 'top'}: {first.get('msg', 'invalid')}"
    facts = [Fact(scope=f.scope, text=" ".join(f.text.split())) for f in reply.facts]
    proposals = [
        SkillProposal(
            action=s.action,
            name=s.name.strip().lower(),
            description=" ".join(s.description.split()),
            body=s.body.strip(),
            reason=" ".join(s.reason.split()),
        )
        for s in reply.skills
    ]
    return facts, proposals


# --- selection -----------------------------------------------------------------------------


def normalise_fact(text: str) -> str:
    """Case, punctuation, whitespace and provenance stripped, for comparison."""
    bare = PROVENANCE.sub("", text)
    return re.sub(r"[^a-z0-9 ]+", " ", bare.lower()).strip()


def _known(existing: dict[str, list[str]]) -> list[str]:
    return [normalise_fact(line) for lines in existing.values() for line in lines]


def select_facts(
    facts: Sequence[Fact], existing: dict[str, list[str]], *, room: int, session_id: str
) -> tuple[list[Fact], list[tuple[Fact, str]]]:
    """What may be written: not already known, not a repeat, not over the caps."""
    known = _known(existing)
    kept: list[Fact] = []
    skipped: list[tuple[Fact, str]] = []
    used = 0
    for fact in facts:
        if fact.scope not in ("user", "project"):
            skipped.append((fact, "bad scope"))
            continue
        if not fact.text:
            skipped.append((fact, "empty"))
            continue
        if len(fact.text) > MAX_FACT_CHARS:
            skipped.append((fact, "too long"))
            continue
        key = normalise_fact(fact.text)
        if not key or any(key == k or key in k or k in key for k in known):
            skipped.append((fact, "duplicate"))
            continue
        if len(kept) >= MAX_FACTS_PER_SESSION:
            skipped.append((fact, "over the per-session cap"))
            continue
        line = format_fact(fact, session_id)
        if used + len(line) + 3 > room:
            skipped.append((fact, "memory at budget"))
            continue
        used += len(line) + 3
        known.append(key)
        kept.append(fact)
    return kept, skipped


def select_proposals(
    proposals: Sequence[SkillProposal], owned: Sequence[str], others: Sequence[str]
) -> tuple[list[SkillProposal], list[tuple[SkillProposal, str]]]:
    kept: list[SkillProposal] = []
    skipped: list[tuple[SkillProposal, str]] = []
    seen: set[str] = set()
    for proposal in proposals:
        if not NAME_PATTERN.match(proposal.name):
            skipped.append((proposal, "bad name"))
        elif proposal.name in seen:
            skipped.append((proposal, "repeated"))
        elif proposal.action == "patch" and proposal.name not in owned:
            skipped.append((proposal, "not a skill this profile owns"))
        elif proposal.action == "create" and (proposal.name in owned or proposal.name in others):
            skipped.append((proposal, "a skill of that name exists"))
        elif not proposal.description or len(proposal.description) > MAX_DESCRIPTION:
            skipped.append((proposal, "description missing or too long"))
        elif not proposal.body or len(proposal.body) > MAX_BODY_CHARS:
            skipped.append((proposal, "body missing or too long"))
        elif len(kept) >= MAX_PROPOSALS_PER_SESSION:
            skipped.append((proposal, "over the per-session cap"))
        else:
            seen.add(proposal.name)
            kept.append(proposal)
    return kept, skipped


# --- rendering ---------------------------------------------------------------------------------


def provenance(session_id: str, when: date | None = None) -> str:
    day = (when or datetime.now(UTC).date()).isoformat()
    return f"(from session {session_id[:8]}, {day})"


def format_fact(fact: Fact, session_id: str, when: date | None = None) -> str:
    return f"{fact.text} {provenance(session_id, when)}"


def skills_used(messages: Sequence[Message]) -> list[str]:
    """The skills the session viewed, from its `skill(name=…)` calls, in order."""
    names: list[str] = []
    for message in messages:
        for call in message.tool_calls:
            if call.name != "skill":
                continue
            try:
                args = json.loads(call.arguments or "{}")
            except ValueError:
                continue
            name = args.get("name") if isinstance(args, dict) else None
            if isinstance(name, str) and name and name not in names:
                names.append(name)
    return names


def render_distill_payload(inputs: DistillInputs) -> str:
    parts: list[str] = []
    if any(inputs.memory.values()):
        parts.append("EXISTING MEMORY:")
        for scope, lines in inputs.memory.items():
            for line in lines:
                parts.append(f"  [{scope}] {PROVENANCE.sub('', line)}")
    parts.append(f"PATCHABLE SKILLS: {', '.join(inputs.owned_skills) or 'none'}")
    parts.append(f"OTHER SKILLS (read-only): {', '.join(inputs.other_skills) or 'none'}")
    parts.append(f"SKILLS USED THIS SESSION: {', '.join(inputs.skills_used) or 'none'}")
    parts.append(f"TOOLS: {', '.join(inputs.tools) or 'none'}")
    parts.append("")
    parts.append("TRANSCRIPT:")
    parts.append(render_transcript([m for m in inputs.messages if not m.hidden]))
    parts.append("")
    parts.append("Reply with the JSON block now, or NOTHING.")
    return "\n".join(parts)


# --- the pass ---------------------------------------------------------------------------------


async def distill(complete: Completer, inputs: DistillInputs) -> DistillOutcome:
    """One call, one nudged retry; nothing is ever half-applied."""
    visible = [m for m in inputs.messages if not m.hidden and m.role is not Role.SYSTEM]
    if len(visible) < MIN_MESSAGES_TO_DISTILL:
        return DistillOutcome(performed=False, reason="too short to have taught anything")
    payload = render_distill_payload(inputs)
    messages = [{"role": "system", "content": DISTILL_PROMPT}, {"role": "user", "content": payload}]

    raw = await complete(messages)
    parsed = parse_distillation(raw)
    if isinstance(parsed, str):
        log.warning("distillation reply rejected (%s); retrying with nudge", parsed)
        messages[1] = {"role": "user", "content": payload + RETRY_NUDGE}
        raw = await complete(messages)
        parsed = parse_distillation(raw)
        if isinstance(parsed, str):
            return DistillOutcome(performed=False, reason=f"malformed: {parsed}", raw=raw)

    facts, proposals = parsed
    if not facts and not proposals:
        return DistillOutcome(performed=False, reason="nothing to save", raw=raw)
    kept, skipped = select_facts(facts, inputs.memory, room=inputs.room, session_id=inputs.session_id)
    accepted, rejected = select_proposals(proposals, inputs.owned_skills, inputs.other_skills)
    return DistillOutcome(
        performed=True,
        facts=kept,
        skipped_facts=skipped,
        proposals=accepted,
        skipped_proposals=rejected,
        raw=raw,
    )


__all__: list[str] = [
    "DISTILL_TOKENS",
    "DistillInputs",
    "DistillOutcome",
    "Fact",
    "SkillProposal",
    "distill",
    "format_fact",
    "parse_distillation",
    "render_distill_payload",
    "select_facts",
    "select_proposals",
    "skills_used",
]

