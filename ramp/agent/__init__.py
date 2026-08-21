"""Agent loop: sampling, tools, durability, compaction (ARCH.md §3)."""

from ramp.agent.checkpoint import Checkpoint, CheckpointError, GitCheckpointer
from ramp.agent.compaction import CompactionEngine, build_summarizer, summary_message
from ramp.agent.doom_loop import DoomLoopDetector, DoomReminder, call_signature
from ramp.agent.goal import GoalOutcome, GoalRunner, GoalTurn, StopReason
from ramp.agent.loop import AgentLoop, TurnStats

__all__ = [
    "AgentLoop",
    "Checkpoint",
    "CheckpointError",
    "CompactionEngine",
    "DoomLoopDetector",
    "DoomReminder",
    "GitCheckpointer",
    "GoalOutcome",
    "GoalRunner",
    "GoalTurn",
    "StopReason",
    "TurnStats",
    "build_summarizer",
    "call_signature",
    "summary_message",
]
