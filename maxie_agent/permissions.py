"""Permission gate: every read, write and shell action must be approved by the user."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Callable


class Category(str, Enum):
    READ = "read"
    WRITE = "write"
    SHELL = "shell"


class Answer(str, Enum):
    YES = "yes"
    ALWAYS = "always"
    NO = "no"


@dataclass
class Decision:
    allowed: bool
    feedback: str | None = None  # free text the user typed instead of y/a/n

    def denial_message(self, action: str) -> str:
        msg = f"DENIED: the user did not allow {action}."
        if self.feedback:
            msg += f" User says: {self.feedback}"
        else:
            msg += " Do not retry the same action; change approach or ask the user."
        return msg


# ask(category, summary, detail) -> (Answer, feedback text or None)
AskFn = Callable[[Category, str, "str | None"], "tuple[Answer, str | None]"]
# on_auto(category, summary, detail): told about actions approved without asking.
NotifyFn = Callable[[Category, str, "str | None"], None]


def parse_answer(raw: str) -> tuple[Answer, str | None]:
    """Map what the user typed at the prompt to an answer. Unknown text = deny with feedback."""
    text = raw.strip()
    low = text.lower()
    if low in ("y", "yes"):
        return Answer.YES, None
    if low in ("a", "always"):
        return Answer.ALWAYS, None
    if low in ("", "n", "no"):
        return Answer.NO, None
    return Answer.NO, text


@dataclass
class PermissionGate:
    ask: AskFn
    auto: set[Category] = field(default_factory=set)
    # "always" for shell is per exact command, never the whole category.
    allowed_commands: set[str] = field(default_factory=set)
    # So the UI can still show what an auto-approved write changes.
    on_auto: NotifyFn | None = None

    def request(self, category: Category, summary: str, detail: str | None = None) -> Decision:
        if category in self.auto or (category is Category.SHELL and summary in self.allowed_commands):
            if self.on_auto:
                self.on_auto(category, summary, detail)
            return Decision(True)

        answer, feedback = self.ask(category, summary, detail)
        if answer is Answer.ALWAYS:
            if category is Category.SHELL:
                self.allowed_commands.add(summary)
            else:
                self.auto.add(category)
            return Decision(True)
        if answer is Answer.YES:
            return Decision(True)
        return Decision(False, feedback)

    def reset(self) -> None:
        self.auto.clear()
        self.allowed_commands.clear()

    def describe(self) -> str:
        lines = []
        for cat in Category:
            if cat in self.auto:
                lines.append(f"{cat.value:<6} always allowed")
            elif cat is Category.SHELL and self.allowed_commands:
                lines.append(f"{cat.value:<6} ask (always allowed: {len(self.allowed_commands)} exact command(s))")
                lines.extend(f"         - {c}" for c in sorted(self.allowed_commands))
            else:
                lines.append(f"{cat.value:<6} ask every time")
        return "\n".join(lines)
