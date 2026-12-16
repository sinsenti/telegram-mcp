import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Callable, Awaitable

class Blocked(Exception):
    """An action cannot proceed safely; caller receives the reason."""

class InterruptRejected(Blocked):
    """No matching live owner, or the app-server explicitly refused the interrupt."""

class TurnInterrupted(Blocked):
    """Codex reported a terminal interruption for this exact turn."""

    def __init__(self, turn_id):
        self.turn_id = turn_id
        super().__init__(f"Codex turn {turn_id} interrupted")

class StartRefused(Blocked):
    """Local validation prevented submission to Codex."""

class ChatBusy(StartRefused):
    """Codex has competing work and this adapter has not submitted a turn."""

class MissingMessage(Blocked):
    """Telegram confirms that the selected message no longer exists."""

@dataclass(frozen=True)
class FrozenDocument:
    """Verified upload bytes detached from the journal's mutable local path."""
    name: str
    content: bytes
    sha256: str

    def __post_init__(self):
        if type(self.content) is not bytes or hashlib.sha256(self.content).hexdigest()!=self.sha256:
            raise Blocked('Upload bytes differ from the original document identity')

    @classmethod
    def capture(cls, path: Path, expected_sha256=None):
        if path.is_symlink() or not path.is_file():
            raise Blocked('Pending Telegram upload is not an original regular file')
        content=path.read_bytes()
        actual=hashlib.sha256(content).hexdigest()
        return cls(path.name,content,expected_sha256 if expected_sha256 is not None else actual)

@dataclass(frozen=True)
class GroupMetadata:
    group_id: int
    name: str

@dataclass(frozen=True)
class Attachment:
    media_id: str
    original_name: str
    mime_type: str | None = None
    size: int | None = None

@dataclass(frozen=True)
class TaskInput:
    input_id: str
    source_group_id: int
    source_message_id: int
    media_id: str
    original_name: str
    mime_type: str | None
    path: str
    family: str
    sha256: str
    size: int
    explicitly_unnecessary: bool = False

@dataclass(frozen=True)
class InputEvidence:
    input_id: str
    outcome: str
    evidence: str

@dataclass(frozen=True)
class Message:
    group_id: int
    message_id: int
    text: str
    has_attachment: bool = False
    topic_id: int | None = None
    reply_to_id: int | None = None
    is_topic_root: bool = False
    attachment: Attachment | None = None

@dataclass(frozen=True)
class Context:
    messages: tuple[Message, ...]
    complete: bool = True
    reason: str | None = None

@dataclass(frozen=True)
class ResultArtifact:
    """A generated file relative to the current run's output directory."""
    path: str

@dataclass(frozen=True)
class RunResult:
    explanation: str
    markdown: str
    turn_id: str
    input_evidence: tuple[InputEvidence, ...] = ()
    status: str = "completed"
    artifacts: tuple[ResultArtifact, ...] = ()

@dataclass(frozen=True)
class TurnObservation:
    turn_id: str | None
    status: str
    result: RunResult | None = None
    reason: str | None = None

class TelegramAdapter(Protocol):
    async def self_id(self) -> int: ...
    async def owner_only(self, group_id: int, owner: int) -> bool: ...
    async def history_page(self, group_id: int, after: int, limit: int) -> list[dict]: ...
    async def latest_message_id(self, group_id: int) -> int: ...
    async def topic_title(self, group_id: int, topic_id: int) -> str: ...
    async def rename_topic(self, group_id: int, topic_id: int, title: str) -> None: ...
    async def create_reference(self, group_id: int, topic_id: int, text: str, *, random_id: int | None = None) -> str: ...
    async def reference(self, group_id: int, topic_id: int, message_id: str) -> dict: ...
    async def edit_reference(self, group_id: int, topic_id: int, message_id: str, text: str) -> None: ...
    async def pin_reference(self, group_id: int, topic_id: int, message_id: str) -> None: ...
    async def group_metadata(self, group_id: int) -> GroupMetadata: ...
    async def allowed_groups(self, folder_id: int) -> set[int]: ...
    async def message(self, group_id: int, message_id: int) -> Message: ...
    async def context(self, group_id: int, message_id: int, scope: str, *, upper_bound: int | None = None) -> Context: ...
    async def download(self, group_id: int, message_id: int, attachment: Attachment, file) -> None: ...
    async def resolve_link(self, link: str) -> Message: ...
    async def search(self, group_id: int, query: str) -> tuple[Message, ...]: ...
    async def send_progress(self, group_id: int, message_id: int, text: str, topic_id: int | None, *, random_id: int, before_rpc: Callable[[], None] | None = None) -> str: ...
    async def edit_progress(self, group_id: int, message_id: int, text: str) -> None: ...
    async def review_message(self, group_id: int, message_id: int): ...
    async def send_text(self, group_id: int, message_id: int | None, text: str, topic_id: int | None, *, random_id: int | None = None, no_webpage: bool = False, before_rpc: Callable[[], None] | None = None) -> str: ...
    async def send_document(self, group_id: int, message_id: int, document: Path | FrozenDocument, topic_id: int | None, *, random_id: int | None = None) -> str: ...

class CodexAdapter(Protocol):
    async def account_identity(self) -> str | None: ...
    async def list_chats(self, project_id: str, cwd: Path) -> list[dict]: ...
    async def observe_chat(self, chat_id: str, cwd: Path) -> dict: ...
    async def aclose(self) -> None: ...
    async def create_chat(self, cwd: Path, project_id: str | None = None) -> str: ...
    async def run(self, chat_id: str, cwd: Path, prompt: str, inputs: tuple[TaskInput, ...] = (), *, project_id: str | None = None, allow_legacy: bool = False, client_request_id: str | None = None, on_turn_accepted: Callable[[str], Awaitable[None]] | None = None, on_commentary: Callable[[str, str], Awaitable[None]] | None = None, on_approval: Callable[[dict], Awaitable[str]] | None = None, output_directory: Path | None = None) -> RunResult: ...
    async def observe_turn(self, chat_id: str, cwd: Path, turn_id: str) -> TurnObservation: ...
    async def find_turn(self, chat_id: str, cwd: Path, client_request_id: str) -> TurnObservation: ...
    async def interrupt_turn(self, chat_id: str, cwd: Path, turn_id: str) -> None: ...


def attempt_identity(task):
    return {key: task.get(key) for key in (
        'task_id', 'run', 'message_id', 'chat_id', 'client_request_id', 'initiated_by',
    )}


TELEGRAM_TEXT_BYTES = 8000  # 4,000 UTF-16 code units, with headroom.


def fits_telegram(text):
    return len(text.encode('utf-16-le')) <= TELEGRAM_TEXT_BYTES


def numbered_pages(heading, labels):
    text = heading
    first = 1
    for number, label in enumerate(labels, 1):
        line = f"\n{number}. {label}"
        if not fits_telegram(text + line):
            yield text, range(first, number)
            text, first = heading, number
        text += line
    yield text, range(first, len(labels) + 1)
