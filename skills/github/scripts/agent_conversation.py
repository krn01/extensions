"""Idempotently deliver automation work to profile-backed conversations."""

import json
import os
from pathlib import Path
import posixpath
import re
import shlex
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

try:
    import httpx
    from openhands.sdk import RemoteConversation
    from openhands.sdk.conversation.exceptions import WebSocketConnectionError
    from openhands.sdk.conversation.request import (
        SendMessageRequest,
        StartConversationRequest,
    )
    from openhands.sdk.conversation.state import ConversationExecutionStatus
    from openhands.sdk.event.conversation_error import ConversationErrorEvent
    from openhands.sdk.llm.message import TextContent
    from openhands.sdk.workspace import LocalWorkspace, RemoteWorkspace
except ImportError:
    # A run on OpenHands Cloud or Enterprise has no SDK on its Python path and
    # does not need one: CloudConversations speaks the OpenHands API instead.
    httpx = RemoteConversation = SendMessageRequest = None
    WebSocketConnectionError = None
    StartConversationRequest = ConversationExecutionStatus = None
    ConversationErrorEvent = None
    TextContent = LocalWorkspace = RemoteWorkspace = None

_CONVERSATION_KEY_PREFIX = "agent-conversation-"
_INDEX_KEY_PREFIX = "agent-conversation-index-"


def _max_in_flight() -> int | None:
    """Cap on this automation's running conversations: `MAX_IN_FLIGHT` in the
    environment, else `max_in_flight` in the bundle's config.json, else none.

    One conversation per model slot keeps the prompt cache warm; more than that
    makes every turn re-read its whole history behind the others' requests.

    The cap bounds running conversations, resumes included: a delivery that
    would make a conversation that is not running run - a new one, or an idle,
    paused, errored or dead one - is deferred while the station is at the cap.
    A conversation that is already running is never deferred or stopped."""
    raw = os.environ.get("MAX_IN_FLIGHT")
    if raw is None:
        try:
            raw = json.loads(Path("config.json").read_text()).get("max_in_flight")
        except (OSError, ValueError):
            raw = None
    try:
        value = int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None
    return value if value and value > 0 else None


class BudgetConfigError(ValueError):
    """A budget config value that is not a positive integer, or a fraction pair
    that does not satisfy 0 < warning < final < 1. Raised at startup so the run
    fails naming the key before any conversation is started or messaged."""


def _positive_int(key: str, value) -> int:
    """A positive int, or a BudgetConfigError naming `key`. A whole-number
    string is read as its int value, because a host may render a numeric form
    field quoted. bool is rejected: it is an int in Python, and `True` as a
    step limit would mean one step."""
    if isinstance(value, str) and value.strip():
        try:
            value = int(value)
        except ValueError:
            value = None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise BudgetConfigError(f"{key} must be a positive integer, got {value!r}")
    return value


def _fraction(key: str, value) -> float:
    """A float in (0, 1), or a BudgetConfigError naming `key`. A numeric string
    is read as its float value, because a host may render a numeric form field
    quoted."""
    if isinstance(value, str) and value.strip():
        try:
            value = float(value)
        except ValueError:
            value = None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BudgetConfigError(f"{key} must be a number between 0 and 1, got {value!r}")
    value = float(value)
    if not 0 < value < 1:
        raise BudgetConfigError(f"{key} must be between 0 and 1, got {value!r}")
    return value


def budget_config(config: dict | None = None) -> tuple[int, float, float]:
    """The step budget and warning fractions, from the bundle's config.json.

    Keys: `max_iterations`, `budget_warning_fraction`,
    `budget_final_warning_fraction`. An absent key keeps its default. An
    invalid value - or a pair that does not satisfy
    0 < warning < final < 1 - raises BudgetConfigError so the run fails naming
    the key before any conversation is started or messaged. `config` overrides
    the file, for callers that already hold the rendered config."""
    if config is None:
        try:
            raw = json.loads(Path("config.json").read_text())
        except (OSError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raise BudgetConfigError("config.json must contain a JSON object")
    else:
        raw = config
    limit = _positive_int(
        "max_iterations", raw.get("max_iterations", DEFAULT_MAX_ITERATIONS)
    )
    warning = _fraction(
        "budget_warning_fraction",
        raw.get("budget_warning_fraction", DEFAULT_BUDGET_WARNING_FRACTION),
    )
    final = _fraction(
        "budget_final_warning_fraction",
        raw.get(
            "budget_final_warning_fraction", DEFAULT_BUDGET_FINAL_WARNING_FRACTION
        ),
    )
    if not warning < final:
        raise BudgetConfigError(
            "budget_warning_fraction must be lower than "
            f"budget_final_warning_fraction ({warning} !< {final})"
        )
    return limit, warning, final


def budget_prompt_note(budget: int) -> str:
    """The budget sentence a developer conversation's own prompt carries: the
    limit it runs under, and that running out loses everything not pushed."""
    return _BUDGET_PROMPT_NOTE.format(budget=budget)


# How long a conversation the OpenHands API was asked to start may take to
# appear before the start is taken to have failed and is made again.
_CLOUD_START_GRACE_SECONDS = 10 * 60
# How long to wait for a paused conversation's sandbox to come back up.
_CLOUD_RESUME_TIMEOUT_SECONDS = 120
_CLOUD_POLL_SECONDS = 3
# How many times a matched delivery whose conversation ended in ERROR is sent
# again. The delivery key never changes for a stable subject, so without a
# retry its work is stranded; without a bound, a conversation that fails the
# same way every time would be re-run on every scan.
_MAX_ERROR_RETRIES = 2
# Per-run step budget (issue #10). The SDK's max_iteration_per_run limit is
# checked against a counter local to one run, so a run that reaches it stops
# with MaxIterationsReached and everything not pushed is lost. The developer
# station watches its running conversations and warns them while they can still
# deliver. The fractions come from config because the right numbers are not
# knowable yet and differ per model; max_iterations is passed in
# StartConversationRequest so a new developer conversation runs under exactly
# the limit the station watches it against.
DEFAULT_MAX_ITERATIONS = 500
DEFAULT_BUDGET_WARNING_FRACTION = 0.6
DEFAULT_BUDGET_FINAL_WARNING_FRACTION = 0.85
# The splitting rules a budget warning must carry in its own text, not only a
# reference to the split-oversized-work skill: a conversation hours into a task
# works from the instructions it started with, and a skill added or changed
# since then may never be re-read (issue #10).
_SPLIT_RULES = (
    "Follow these splitting rules when you file the remainder:\n"
    "- Push before filing anything.\n"
    "- Never split the tests from the code they test.\n"
    "- Split by behaviour, not by layer.\n\n"
)
_BUDGET_WARNING = (
    "Step budget: you have used {used} of {budget} steps in this run and "
    "{remaining} remain. Work not pushed when the run reaches the limit is "
    "lost.\n\n"
    "Push what exists now, then open the pull request with an honest account of "
    "what is and is not done. After the pull request is open, file the remainder "
    "as child issues of this one.\n\n"
    "{rules}"
)
_BUDGET_FINAL_WARNING = (
    "Step budget: you have used {used} of {budget} steps in this run and "
    "{remaining} remain. Work not pushed when the run reaches the limit is "
    "lost.\n\n"
    "There is no budget left to spend on filing. Push and open the pull request "
    "now with an honest account of what is and is not done, file nothing, and "
    "write the remainder as a comment on the issue."
)
# What a developer conversation is told about its budget in its own prompt: the
# limit it runs under, and that running out loses everything not pushed.
_BUDGET_PROMPT_NOTE = (
    "Step budget: this run stops after {budget} agent steps. Work not pushed "
    "when the run reaches that limit is lost.\n\n"
)
_STUCK_NOTE = (
    "Your previous attempt on this revision ended stuck (the same action "
    "repeated). Check the current state of the repository and the pull request, "
    "continue from there, and do not repeat the command that failed.\n\n"
)
# Issue #14: a review whose head was superseded mid-review ends without a
# verdict, and the delivery record it left would strand the head. A later scan
# for that head is not a repeat of published work - nothing was published - so
# it must start or resume a review instead of reporting `deduplicated` forever.
# When the recorded conversation provably finished without a verdict, the new
# turn leads with this note so the resumed conversation knows the previous
# attempt was abandoned and reviews the head it is given. A resumed
# conversation still carries the superseded head's instructions, so the note
# names the head when the delivery knows it.
_SUPERSEDED_NOTE = (
    "Your previous attempt on this pull request ended without a verdict. Do "
    "not continue that attempt or publish a review of the revision it was on.\n\n"
)


def _superseded_note(head: str = "") -> str:
    """The issue-#14 note, naming the head to review when the delivery knows it."""
    if head:
        return _SUPERSEDED_NOTE + (
            f"Review head `{head}` exactly as it stands now. Do not review, "
            "comment on, or publish a verdict for any other revision.\n\n"
        )
    return _SUPERSEDED_NOTE + (
        "Read the current head from the request below and review that exact "
        "revision.\n\n"
    )


def _register_tools() -> None:
    """Register tool models needed to deserialize an attached agent."""
    from openhands.tools import register_default_tools

    register_default_tools()


def _kv_request(key: str, method: str, value: dict | None = None) -> dict | None:
    base_url = os.environ.get("AUTOMATION_API_URL", "").rstrip("/")
    token = os.environ.get("AUTOMATION_KV_TOKEN", "")
    if not base_url or not token:
        raise RuntimeError("Automation KV is required for agent conversation dispatch")
    request = Request(
        f"{base_url}/v1/kv/{key}",
        data=json.dumps(value).encode() if value is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with urlopen(request, timeout=90) as response:
            body = json.load(response)
    except HTTPError as exc:
        if method == "GET" and exc.code == 404:
            return None
        raise
    return body.get("value") if method == "GET" else body


class CloudConversations:
    """The conversations of a run on OpenHands Cloud or Enterprise.

    Such a run has no Agent Server to attach to. The OpenHands API starts each
    conversation in a sandbox of its own, which outlives the run's, with the
    agent profile's model, tools and secrets resolved on the server.
    """

    def __init__(self) -> None:
        self.api = os.environ["OPENHANDS_CLOUD_API_URL"].rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {os.environ['OPENHANDS_API_KEY']}",
            "Content-Type": "application/json",
        }

    def _request(self, method: str, url: str, body=None, headers=None):
        request = Request(
            url if url.startswith("http") else f"{self.api}{url}",
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers or self.headers,
            method=method,
        )
        with urlopen(request, timeout=90) as response:
            raw = response.read()
        return json.loads(raw) if raw.strip() else {}

    def get(self, conversation_id) -> dict | None:
        """The conversation, or None while the API has no record of it."""
        found = self._request("GET", f"/api/v1/app-conversations?ids={conversation_id}")
        return found[0] if found else None

    def start(self, conversation_id, profile_id, title: str, prompt: str) -> None:
        body = {
            "conversation_id": str(conversation_id),
            "title": title,
            "initial_message": _user_message(with_host_skills_note(prompt)),
        }
        if profile_id is not None:
            # Without one the API launches the member's active profile, or the
            # default settings when none is active.
            body["agent_profile_id"] = str(profile_id)
        self._request("POST", "/api/v1/app-conversations", body)

    def agent_profiles(self) -> list[dict]:
        listing = self._request("GET", "/api/agent-profiles")
        return (listing or {}).get("profiles") or []

    def run(self, conversation: dict) -> None:
        """Start the next turn of an idle conversation on its own Agent Server."""
        try:
            self._request(
                "POST",
                f"{conversation['conversation_url']}/run",
                headers={"X-Session-API-Key": conversation["session_api_key"]},
            )
        except HTTPError as exc:
            if exc.code != 409:  # 409: a turn is already running
                raise

    def send(self, conversation: dict, prompt: str) -> None:
        """Send the next turn, waking the conversation's sandbox if it is paused."""
        conversation_id = conversation["id"]
        if conversation.get("sandbox_status") != "RUNNING":
            self._request(
                "POST", f"/api/v1/sandboxes/{conversation['sandbox_id']}/resume"
            )
            deadline = time.monotonic() + _CLOUD_RESUME_TIMEOUT_SECONDS
            # The execution status is only reported once the sandbox's Agent
            # Server answers, which is when it can take the message.
            while not (self.get(conversation_id) or {}).get("execution_status"):
                if time.monotonic() > deadline:
                    raise RuntimeError(
                        f"Conversation {conversation_id} did not resume in time"
                    )
                time.sleep(_CLOUD_POLL_SECONDS)
        self._request(
            "POST",
            f"/api/v1/app-conversations/{conversation_id}/send-message",
            {**_user_message(prompt), "run": True},
        )



# The station agents run Claude Code on the factory host, so they also read the
# host's own skills (~/.claude/skills, deployed from openhands-factory's
# `skills/`). Those are shared with the GitHub stations, which still serve the
# repositories that have not moved, and several were written for GitHub. This
# note rides on every conversation's first message, so a Forgejo station's agent
# applies those skills to Forgejo while the GitHub stations' agents read the
# skills unchanged (openhands-factory cutover runbook, item B5).
FORGEJO_HOST_SKILLS_NOTE = """

---
Host skills on Forgejo: this repository lives on the factory's Forgejo, not on GitHub. Some skills installed on this host were written for the GitHub factory, which still serves other repositories. Keep their rules, and carry them out on Forgejo:
- Where a skill says `gh`, `gh api`, the GitHub API, a GitHub token or "check on GitHub", use the gitea-mcp tools, or Forgejo's REST API (`/api/v1/...` on the Forgejo URL in these instructions) with your station's own `FORGEJO_..._TOKEN` sent as `Authorization: token ...`. Never run `gh` and never call api.github.com.
- verify-the-effect: the `gh` pitfalls it lists do not apply here; the rule does. After every write, read the object back from Forgejo and compare it with what you meant.
- split-oversized-work: Forgejo also closes an issue when a merged pull request says `Closes`, `Fixes` or `Resolves` with its number, so the rule about the parent stands. To take a label off, call `DELETE /api/v1/repos/<owner>/<repo>/issues/<number>/labels/<label name>` with the name URL-encoded (`status%2Fready`). The status labels, `needs-operator` and `stalled` are organisation labels: Forgejo removes those only by name, and answers 422 (gitea-mcp: "label does not exist") when given their id. Take off only the label you mean, never clear every label to remove one, and never create a repository label with an organisation label's name. Read the labels back afterwards.
- investigate-before-fixing and host-rules: a pull request's tests build their own throwaway environment and remove it, and results are checked on Forgejo. A test in `./run_tests.sh` that needs a Forgejo starts its own Forgejo container, so the reviewers and acceptance can run it too. For a reproduction of your own, a developer may also use a throwaway repository in the `factory-e2e` organisation with the `FORGEJO_E2E_OWNER_TOKEN` and `FORGEJO_E2E_SECOND_TOKEN` test accounts (developer profiles only), and deletes what it created. The long-running staging stacks and their repositories are used only after merge, never to test a pull request. The GitHub fixtures, GitHub tokens and the GitHub staging stack (ports 18080 to 18082) are not for this work.
- factory-issue-readiness: its rules apply to Forgejo issues unchanged."""


def with_host_skills_note(text: str) -> str:
    """A conversation's first message: `text` plus the Forgejo host-skills note, once."""
    return text if FORGEJO_HOST_SKILLS_NOTE in text else text + FORGEJO_HOST_SKILLS_NOTE


def _user_message(text: str) -> dict:
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def _render(prompt, conversation_id) -> str:
    """The text of `prompt` for the conversation it is delivered to.

    A caller that must name the receiving conversation in its own prompt (a
    marker the deterministic side later looks for, say) passes a function of
    the conversation id, because only delivery decides which conversation that
    is.
    """
    return prompt(str(conversation_id)) if callable(prompt) else prompt


# One SDK iteration is one agent step: the run loop increments its counter once
# per agent.step(), and max_iteration_per_run is checked against that counter.
# One LLM response is one step however many tool calls it carried, so the count
# is the number of distinct LLM responses since the run started, not the number
# of tool-call events. Each LLM response that emits an ActionEvent or a
# Condensation carries that response's id on the event (`llm_response_id`); the
# parallel tool calls of one response share it. An agent error is the exception:
# AgentErrorEvent carries no response id, so it is counted by its tool call -
# one step per distinct tool call, whether the error is the response's only
# output or trails a validation-failed call that already emitted an ActionEvent.
# The count is anchored on the newest ConversationStateUpdateEvent that marks the
# start of a run, so it never spans several runs. Not every update to `running` is
# a run start: the SDK also moves a run back to `running` mid-run - when a user
# message arrives during a step, when a stop hook denies stopping at finish - and
# the per-run iteration counter keeps counting through those. A run begins either
# at `_start_running`, which moves to `running` from idle, paused, error or stuck,
# or - when a previous run ended waiting for confirmation - at the loop's first
# step of the next run(), which confirms the pending action and moves
# waiting_for_confirmation -> running with the counter reset to zero. The reason
# string that names each move is not serialized to the wire, so the boundary is
# told from the status before the update: a `running` whose preceding status update
# is idle, paused, error, stuck or waiting_for_confirmation - or that has no
# preceding status update at all - is a run start; a `running` that follows
# `running` or `finished` is the same run continuing.
_STEP_EVENT_KINDS = ("ActionEvent", "Condensation")
_ERROR_EVENT_KIND = "AgentErrorEvent"
# Events that resolve a pending ActionEvent: they carry the action's
# action_id / tool_call_id, which is how a resumed run's confirmed execution is
# matched back to the pending action it executed (SDK `get_unmatched_actions`).
_RESOLUTION_EVENT_KINDS = ("ObservationEvent", "UserRejectObservation")
_STATUS_KEY = "execution_status"
_RUNNING = "running"
_WAITING_FOR_CONFIRMATION = "waiting_for_confirmation"
# The statuses a new run's `running` follows. idle, paused, error and stuck are the
# statuses `_start_running` moves to `running` from. waiting_for_confirmation is
# also a run start, though not through `_start_running`: a run that ends at
# waiting_for_confirmation leaves the status there, the next run() does not move it
# (it is not in `_start_running`'s from-set), and the loop's first iteration then
# confirms the pending action with waiting_for_confirmation -> running - a fresh
# run whose per-run counter starts at zero. A `running` update preceded by one of
# these, or by no status update at all, is a run start. The other statuses are never
# run starts: `running` and `finished` are mid-run (a user message arriving during a
# step or a stop hook denied at finish moves finished -> running to keep the same
# run going, so a `running` after either is that continuation, not a new run).
_RUN_START_STATUSES = frozenset(
    {"idle", "paused", "error", "stuck", "waiting_for_confirmation"}
)
_SEARCH_PAGE_SIZE = 100


def _event_timestamp(event: dict) -> str:
    """ISO-8601 timestamp of a search item.

    The event store keys items by timestamp, so a tie would otherwise make the
    newest run-start marker ambiguous. A missing timestamp sorts last."""
    return str(event.get("timestamp") or "")


def _search_events(dispatcher, conversation_id, params: dict | None = None) -> list[dict]:
    """Every page of GET /api/conversations/{id}/events/search, oldest first.

    The search endpoint answers newest-first pages, so the pages are reversed
    before the items are returned and the caller can walk the stream in order."""
    items: list[dict] = []
    page_id = None
    params = params or {}
    while True:
        query = {**params, "limit": _SEARCH_PAGE_SIZE}
        if page_id:
            query["page_id"] = page_id
        data = dispatcher._agent_server_get(
            f"/api/conversations/{conversation_id}/events/search"
            f"?{urlencode(query)}"
        )
        items.extend(data.get("items") or [])
        page_id = data.get("next_page_id")
        if not page_id:
            break
    items.reverse()
    items.sort(key=_event_timestamp)
    return items


def _run_start(events: list[dict]) -> tuple[int | None, str | None]:
    """Index in `events` of the current run's start marker, or None.

    `events` is oldest first. A run begins when the conversation moves to `running`
    from a status a new run only ever starts from - idle, paused, error or stuck
    (SDK `_start_running`), or waiting_for_confirmation. The last is a run start
    even though `_start_running` does not emit it: a run that ends waiting for
    confirmation leaves the status there, the next run() does not move it, and the
    loop's first iteration confirms the pending action with
    waiting_for_confirmation -> running - a fresh run whose per-run counter starts
    at zero. The run loop also moves a conversation back to `running` mid-run while
    the per-run iteration counter keeps counting: a user message arriving as a step
    finishes or a stop hook is deciding (finished -> running), a stop hook denied at
    finish (finished -> running). The reason string naming each move is not
    serialized to the wire - a ConversationStateUpdateEvent carries only key and
    value - so the boundary is read from the status update before the `running` one:
    a `running` whose preceding status update is idle, paused, error, stuck or
    waiting_for_confirmation, or that has no preceding status update at all, is a
    run start; a `running` that follows running or finished is the same run
    continuing and does not reset the count. A genuine new run after the previous
    one finished always passes through idle (a new user message resets finished to
    idle before run() starts), so it is told from a mid-run continuation by that
    idle. Also returned is that marker event's id, which names the run so a warning
    already recorded for it is not re-sent."""
    start, marker = None, None
    previous_status = None  # the newest execution_status seen before this event
    for index, event in enumerate(events):
        if event.get("kind") != "ConversationStateUpdateEvent":
            continue
        if event.get("key") != _STATUS_KEY:
            continue
        value = event.get("value")
        if value == _RUNNING:
            if previous_status is None or previous_status in _RUN_START_STATUSES:
                start = index
                marker = event.get("id")
        previous_status = value
    return start, marker


def _pending_action_keys(event: dict) -> set[str]:
    """Matchable keys of a pending ActionEvent: its action id and tool call id.

    An ObservationEvent or UserRejectObservation carries the action's
    `action_id` and `tool_call_id`; an AgentErrorEvent carries the `tool_call_id`
    only (SDK `get_unmatched_actions` matches errors by tool_call_id for the same
    reason). Both keys are collected so a resolution can be matched on either."""
    keys = set()
    action_id = event.get("action_id")
    tool_call_id = event.get("tool_call_id")
    if action_id:
        keys.add(action_id)
    if tool_call_id:
        keys.add(tool_call_id)
    return keys


def run_step_count(dispatcher, conversation_id) -> tuple[int, str | None]:
    """Agent steps taken since the current run started, and the run's marker id.

    The run loop checks max_iteration_per_run against a counter that is local to
    one run, so the number a warning may name is the count since the latest state
    update to `running`, not the conversation's whole life. One step is one LLM
    response: the distinct `llm_response_id` values of the run's ActionEvent and
    Condensation events, plus one step per distinct tool call an AgentErrorEvent
    reports. A run that starts from `waiting_for_confirmation` also spends one
    step confirming and executing a pending action before its first model call
    (SDK `_step` runs the pending actions and returns without sampling), and that
    step is counted too. Raises RuntimeError when no run-start marker is in the
    stream: a guessed count is worse than none, and the caller skips the warning."""
    events = _search_events(dispatcher, conversation_id)
    start, marker = _run_start(events)
    if start is None:
        raise RuntimeError(
            "no run-start state update in the event stream; "
            "the current run's step count is unknown"
        )
    window = events[start + 1 :]
    responses: set[str] = set()
    errored_calls: set[str] = set()
    resolved_keys: set[str] = set()
    for event in window:
        kind = event.get("kind")
        if kind in _STEP_EVENT_KINDS:
            response_id = event.get("llm_response_id")
            if response_id:
                responses.add(response_id)
        elif kind == _ERROR_EVENT_KIND:
            call_id = event.get("tool_call_id") or event.get("action_id")
            if call_id:
                errored_calls.add(call_id)
        elif kind in _RESOLUTION_EVENT_KINDS:
            resolved_keys |= _pending_action_keys(event)
    # An error that trails a validation-failed call emits an ActionEvent for that
    # same tool call, whose response id is already counted; only an error whose
    # call produced no ActionEvent is a step of its own.
    action_call_ids = {
        event.get("tool_call_id")
        for event in window
        if event.get("kind") == "ActionEvent"
    }
    standalone_errors = errored_calls - action_call_ids
    count = len(responses) + len(standalone_errors)
    if _resumed_from_confirmation(events, start):
        count += _confirmed_pending_steps(events, start, resolved_keys)
    return count, marker


def _resumed_from_confirmation(events: list[dict], start: int) -> bool:
    """Whether the run at `start` is a confirmation resume.

    A confirmation resume is a run start whose preceding status update is
    waiting_for_confirmation: the run loop's first iteration transitions
    waiting_for_confirmation -> running ("pending actions confirmed") and then
    executes the pending action in that same iteration. `_run_start` does not say
    which status preceded the marker, so it is read here from the status update
    before `start`."""
    for event in reversed(events[:start]):
        if (
            event.get("kind") == "ConversationStateUpdateEvent"
            and event.get("key") == _STATUS_KEY
        ):
            return event.get("value") == _WAITING_FOR_CONFIRMATION
    return False


def _confirmed_pending_steps(
    events: list[dict], start: int, resolved_keys: set[str]
) -> int:
    """The single step the resumed run spends confirming and executing, as 0 or 1.

    A resumed run's first iteration executes the actions that were pending when
    the run stopped - SDK `_step` runs every pending action and returns without
    sampling the model, and the run loop still increments its iteration counter
    once for that call, so however many actions were pending it is ONE step. Those
    actions were emitted before the confirmation-resume marker, so their
    ActionEvents are outside the window and only their resolution
    (ObservationEvent or UserRejectObservation) lands inside it. That resolution is
    the signal: a pending action confirmed and executed shows up as a resolution in
    the window for an action that is not an in-window ActionEvent. It is counted
    here only when the resolution is not an AgentErrorEvent - an execution error is
    already a standalone error step counted above, and counting it again here would
    double-count that one iteration."""
    in_window_action_keys: set[str] = set()
    for event in events[start + 1 :]:
        if event.get("kind") == "ActionEvent":
            in_window_action_keys |= _pending_action_keys(event)
    for event in events[:start]:
        if event.get("kind") != "ActionEvent":
            continue
        keys = _pending_action_keys(event)
        # Not an in-window action's own resolution, but resolved in the window:
        # the resumed run confirmed and executed it.
        if keys and not (keys & in_window_action_keys) and (keys & resolved_keys):
            return 1
    return 0

# Error codes whose cause is the conversation's own history, so a resent turn
# cannot clear them: the budget the conversation already spent, or a context
# window the history already overflows. Named rather than read from the SDK
# classification because the SDK classifies context overflow as retryable.
_HISTORY_CAUSED_ERROR_CODES = frozenset(
    {
        "MaxIterationsReached",
        "LLMContextWindowExceedError",
    }
)


USAGE_LIMIT_FALLBACK_SECONDS = 30 * 60
_USAGE_LIMIT_KEY_PREFIX = "agent-usage-limit-"
_RESET_AT = re.compile(
    r"resets\s+(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?\s*\(([^)]+)\)", re.IGNORECASE
)


def is_usage_limit(event) -> bool:
    """Whether a `ConversationErrorEvent` is a model usage limit: the detail
    carries `"errorKind": "rate_limit"` or the provider's `You've hit your ...
    limit` message. Other errors, billing ones included, are not."""
    text = f"{getattr(event, 'detail', '')}"
    return bool(
        re.search(r'"errorKind"\s*:\s*"rate_limit"', text)
        or re.search(r"You(?:'|\u2019)ve hit your [^.\n]*?limit", text, re.IGNORECASE)
    )


def usage_limit_reset(detail, now: float) -> float:
    """When a usage limit ends, as epoch seconds: the next occurrence of the
    wall-clock reset time the message names, in the zone it names. A message
    with no reset, or one that cannot be parsed, holds for 30 minutes."""
    fallback = now + USAGE_LIMIT_FALLBACK_SECONDS
    match = _RESET_AT.search(f"{detail}")
    if not match:
        return fallback
    hour, minute, meridiem, zone = match.groups()
    hour, minute = int(hour), int(minute or 0)
    if not 1 <= hour <= 12 or minute > 59:
        return fallback
    try:
        tz = ZoneInfo(zone.strip())
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return fallback
    hour = hour % 12 + (12 if meridiem.lower() == "p" else 0)
    local = datetime.fromtimestamp(now, tz)
    reset = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if reset.timestamp() <= now:
        reset = (reset.replace(tzinfo=None) + timedelta(days=1)).replace(tzinfo=tz)
    return reset.timestamp()


def _last_conversation_error(conversation):
    """The conversation's last `ConversationErrorEvent`, or None."""
    events = getattr(getattr(conversation, "state", None), "events", None) or []
    for event in reversed(events):
        if isinstance(event, ConversationErrorEvent):
            return event
    return None


def _conversation_dead_reason(conversation, work_present):
    """Why a conversation is beyond in-place recovery, or None if it is not.

    `work_present` is evidence the caller holds that the work the conversation
    was asked for exists (a branch and/or pull request); None means the caller
    has no such evidence, which does not by itself make a finished conversation
    dead - only a finished one with work absent is."""
    status = conversation.state.execution_status
    if status == ConversationExecutionStatus.FINISHED:
        if work_present is False:
            return "finished without a branch or pull request"
        return None
    if status != ConversationExecutionStatus.ERROR:
        return None
    event = _last_conversation_error(conversation)
    if event is None:
        return None
    classification = getattr(event, "classification", None)
    if getattr(classification, "retryable", True) is False:
        return f"{event.code}: {event.detail}"
    if event.code in _HISTORY_CAUSED_ERROR_CODES:
        return f"{event.code}: {event.detail}"
    return None


class AgentConversationDispatcher:
    """Deliver one revision at a time to a stable conversation for each subject."""

    def __init__(
        self,
        isolated_workspaces: bool = False,
        budget_watch: bool = False,
        profile_switch_retries: bool = False,
        usage_limit_hold: bool = False,
    ) -> None:
        # Only the developer station holds a profile on a usage limit; the
        # reviewer, acceptance, triage and watchdog stations keep their handling.
        self.usage_limit_hold = usage_limit_hold
        # An isolated conversation gets an empty working directory of its own
        # instead of the run's workspace, so it never starts in a directory
        # holding another conversation's checkout: the agent runtime loads
        # plugins, hooks and skills from the working directory.
        self.isolated_workspaces = isolated_workspaces
        # The automation service hands a run the Agent Server URL only on a
        # local Agent Canvas; elsewhere conversations go through the OpenHands API.
        self.agent_url = os.environ.get("AGENT_SERVER_URL")
        self.api_key = os.environ["SESSION_API_KEY"]
        # The automation service sets the variable only when the automation
        # names an agent profile; a run without one launches the default.
        profile_id = os.environ.get("AUTOMATION_AGENT_PROFILE_ID")
        self.profile_id = UUID(profile_id) if profile_id else None
        payload = json.loads(os.environ["AUTOMATION_EVENT_PAYLOAD"])
        self.automation_id = str(payload["automation_id"])
        self._cloud = None if self.agent_url else CloudConversations()
        self._workspace: RemoteWorkspace | None = None
        self._secrets = {}
        # Only the developer station watches a conversation's step budget, and
        # only it launches conversations under the configured limit, so the
        # budget is read only when asked for. An invalid config raises
        # BudgetConfigError from the constructor, before any conversation is
        # started or messaged. The reviewer and triage stations construct the
        # dispatcher without it and keep their existing behaviour.
        self.budget_watch = budget_watch
        self.profile_switch_retries = profile_switch_retries
        self.max_iterations = DEFAULT_MAX_ITERATIONS
        self._warn_fraction = DEFAULT_BUDGET_WARNING_FRACTION
        self._final_fraction = DEFAULT_BUDGET_FINAL_WARNING_FRACTION
        if budget_watch:
            (
                self.max_iterations,
                self._warn_fraction,
                self._final_fraction,
            ) = budget_config()

    def __enter__(self):
        if self._cloud:
            return self
        if self.profile_id is None:
            # The Agent Server starts a conversation from a profile, and always
            # has an active one: its listing seeds `default` when the store is
            # empty.
            listing = self._agent_server_get("/api/agent-profiles")
            active = (listing or {}).get("active_agent_profile_id")
            if not active:
                raise RuntimeError(
                    "No agent profile is selected and the Agent Server has "
                    "none active"
                )
            self.profile_id = UUID(active)
        _register_tools()
        self._workspace = RemoteWorkspace(
            host=self.agent_url,
            api_key=self.api_key,
            working_dir=os.environ.get("WORKSPACE_BASE", "/workspace"),
        )
        self._workspace.__enter__()
        self._secrets = self._workspace.get_secrets(
            agent_profile_id=str(self.profile_id)
        )
        return self

    def __exit__(self, *args):
        if self._cloud:
            return None
        assert self._workspace is not None
        return self._workspace.__exit__(*args)

    def _usage_limit_key(self) -> str:
        return f"{_USAGE_LIMIT_KEY_PREFIX}{self.profile_id}"

    def _usage_limit(self) -> dict:
        return _kv_request(self._usage_limit_key(), "GET") or {}

    def _hold_for_usage_limit(self, event) -> float | None:
        """Hold the profile until this error's usage limit ends.

        The reset is anchored to when the error happened, not to this scan: a
        limit that has already ended (every conversation that failed with it
        carries the same stale error) holds nothing, and None is returned.
        Otherwise the end is recorded and returned."""
        now = time.time()
        anchor = now
        try:
            stamp = datetime.fromisoformat(str(event.timestamp))
            # The SDK stamps events with the Agent Server's clock, naive when
            # that server runs in another time zone (a container is on UTC).
            # Read it as this host's local time or as UTC and keep the earliest
            # reading that is not in the future: a wrong early anchor only
            # resumes a conversation one turn too soon (it fails again with a
            # fresh error), while a wrong late one could hold the profile for
            # most of a day.
            readings = (
                [stamp] if stamp.tzinfo is not None
                else [stamp.astimezone(), stamp.replace(tzinfo=timezone.utc)]
            )
            past = [r.timestamp() for r in readings if r.timestamp() <= now + 5]
            if past:
                anchor = min(past)
        except (AttributeError, TypeError, ValueError):
            pass
        until = usage_limit_reset(getattr(event, "detail", ""), anchor)
        if until <= now:
            return None
        _kv_request(
            self._usage_limit_key(),
            "PUT",
            {"until": max(until, float(self._usage_limit().get("until") or 0)),
             "seen_at": now},
        )
        return until

    def _conversation_workspace(self, conversation_id: UUID) -> "LocalWorkspace":
        working_dir = self._workspace.working_dir
        if self.isolated_workspaces:
            working_dir = posixpath.join(working_dir, "conversations", str(conversation_id))
        return LocalWorkspace(working_dir=working_dir)

    def deliver(
        self,
        subject: str,
        delivery: str,
        prompt: str | Callable[[str], str],
        head: str = "",
        max_iterations: int | None = None,
        verdict_receipt: Callable[[str], bool | None] | None = None,
        work_present: bool | None = None,
        confirm_give_up: Callable[[str], None] | None = None,
        checkout_guard: Callable[[], str | None] | None = None,
        checkout_blocker: Callable[[str], None] | None = None,
    ) -> dict[str, str]:
        """Deliver one revision of `subject`, deduping a repeated head.

        `delivery` keys the revision: a second trigger for the same revision
        reuses the conversation without a new turn, and a changed head becomes a
        new delivery. `head` is the revision's commit, and it is the guard that
        matters when two triggers name the same commit - a re-request after the
        bot's own handoff, say - because a delivery key that only counts triggers
        would send a second turn and publish a second review of identical code.
        A conversation already running for this head is reported `in_progress`
        and left alone, whatever the new delivery says. Callers with no revision
        identity leave `head` empty and keep the delivery-key-only behavior.
        `prompt` may be a function of the receiving conversation's id.
        `max_iterations` is the per-run step limit a NEW conversation is launched
        under; the developer station passes it so a conversation runs under the
        limit it is watched against. Omitted, conversations launch under the
        Agent Server's default, as the reviewer and triage stations do today.


        `work_present` is evidence the caller holds that the work the
        conversation was asked for exists (a branch and/or pull request). A
        conversation that is finished but whose work is absent is beyond
        in-place recovery like an unrecoverable error, so it is recreated once
        and then given up on. `None` means the caller has no such evidence,
        which leaves a finished conversation handled as today.
        `confirm_give_up` is called with the dead end's reason before a
        `give_up` is made permanent, and must not raise until the caller has
        confirmed whatever it promises (posting the give-up notice, say).
        Only then is the marker written, so a delivery whose confirmation
        failed stays reselectable and the failure is still spoken on a later
        scan. Without it the marker is written when `give_up` is returned, as
        before.
        """
        conversation_id = uuid5(NAMESPACE_URL, f"{self.automation_id}:{subject}")
        state_key = f"{_CONVERSATION_KEY_PREFIX}{conversation_id}"
        if self.usage_limit_hold and not self._cloud:
            # A profile whose model is over its usage limit starts, resumes,
            # recreates and retries nothing until the limit ends; the delivery
            # is left as it was, so a later scan picks it up in its usual order.
            limit = self._usage_limit()
            until = float(limit.get("until") or 0)
            if until > time.time():
                print(
                    json.dumps({
                        "usage_limit": "active",
                        "profile": str(self.profile_id),
                        "until": datetime.fromtimestamp(until, timezone.utc).isoformat(),
                        "subject": subject,
                    }),
                    flush=True,
                )
                return {"disposition": "limited", "conversation_id": str(conversation_id)}
        record = _kv_request(state_key, "GET") or {}
        route_id = conversation_id
        if (
            record
            and record.get("delivery") != delivery
            and checkout_guard is not None
            and not self._cloud
        ):
            recovered = self._recover_missing_checkout(
                record,
                state_key,
                subject,
                delivery,
                prompt,
                head,
                max_iterations,
                checkout_guard,
                checkout_blocker,
            )
            if recovered is not None:
                return recovered
        if record and not self._cloud and self.profile_switch_retries:
            profile_changed, _ = self._local_acp_profile_changed(record)
            if profile_changed:
                return self._replace_local_acp_route(
                    record,
                    state_key,
                    subject,
                    delivery,
                    prompt,
                    head,
                    max_iterations,
                    verdict_receipt,
                )
            if record.get("conversation_id"):
                route_id = UUID(str(record["conversation_id"]))
                conversation_id = route_id
        elif record and record.get("conversation_id"):
            route_id = UUID(str(record["conversation_id"]))
            conversation_id = route_id

        same_delivery = record.get("delivery") == delivery
        same_head = bool(head) and record.get("head") == head
        # Issue #14: a review whose head was superseded mid-review ends without
        # a verdict, and the delivery record it left would strand the head - a
        # later scan for it reports `deduplicated` forever. When this delivery
        # asks for different work than the record was made for (a different
        # revision, or the same revision after a different trigger) and the
        # recorded conversation provably finished without a verdict, the new
        # turn starts or resumes instead of deduplicating. When the verdict
        # cannot be read, the existing dedupe rules apply unchanged (fail
        # closed): only a proven verdictless attempt is retried.
        verdict = None
        superseded = False
        if record and not same_delivery:
            superseded = (
                bool(head) and record.get("head") != head
                or not head and record.get("delivery") != delivery
            )
            if superseded:
                verdict = self._published_verdict(record, verdict_receipt)
                superseded = verdict is False
        # Issue #14, same-delivery stranding: a scan whose delivery key matches
        # the record exactly, over a conversation that finished without a
        # verdict, is not a repeat of published work - nothing was published.
        # It would otherwise report `deduplicated` forever. Only an idle or
        # paused conversation is resumable here; a running one is already
        # working on this very revision and stays `in_progress`.
        stranded = False
        if record and same_delivery and not superseded and verdict is None:
            stranded = self._verdictless_idle(record, verdict_receipt)
        if not record and not self._cloud and self._at_cap():
            # First delivery for this subject would start a new conversation
            # while the cap is reached: leave it for a later tick. Nothing is
            # recorded, so the same trigger is seen again next time.
            return {"disposition": "deferred", "conversation_id": str(conversation_id)}
        # Error retries count against one delivery; a new delivery starts over.
        error_retries = int(record.get("error_retries") or 0) if same_delivery else 0
        can_retry = error_retries < _MAX_ERROR_RETRIES
        # A conversation beyond in-place recovery (an unrecoverable error, or a
        # finished one with work absent) is restarted once, under the same
        # delivery, and given up on if the restart dies the same way. Both
        # markers are scoped to one delivery: a new delivery starts over.
        recreated = bool(record.get("recreated")) and same_delivery
        already_given_up = bool(record.get("given_up")) and same_delivery
        current_id = UUID(record.get("conversation_id") or str(conversation_id))

        reason = None
        if self._cloud:
            disposition, conversation_id = self._deliver_cloud(
                record,
                conversation_id,
                subject,
                prompt,
                same_delivery,
                same_head,
                can_retry,
                head,
                superseded,
                stranded,
            )
        else:
            disposition, conversation_id, reason = self._deliver_local(
                current_id, prompt, same_delivery, same_head, can_retry,
                recreated, already_given_up, work_present, max_iterations,
                head, superseded, stranded,
            )

        if disposition == "limited":
            # The conversation hit a usage limit: nothing is recorded, so the
            # delivery stays as it was (no retry or recreation is counted).
            return {"disposition": disposition, "conversation_id": str(conversation_id)}
        if disposition == "deferred":
            # Making the conversation run would exceed the cap: nothing was
            # sent and the record is untouched, so a later scan sees the same
            # trigger again.
            return {"disposition": disposition, "conversation_id": str(conversation_id)}
        if disposition in ("deduplicated", "in_progress"):
            result = {
                "disposition": disposition,
                "conversation_id": str(conversation_id),
            }
            # A deduplicated delivery whose record says `given_up` is terminal
            # for the conversation, but its caller's cleanup of the subject
            # (removing the trigger label, say) may still be outstanding - a
            # failed label removal does not roll the record back, and a later
            # scan of the same delivery stays silent. Carrying the flag lets
            # the caller retry that cleanup without re-speaking or restarting.
            if disposition == "deduplicated" and already_given_up:
                result["given_up"] = True
            return result
        if disposition == "give_up":
            # The terminal disposition is spoken once: record the marker so a
            # later scan of the same delivery stays silent, and hand the ending
            # to the caller so it can name it. A confirmation hook runs first
            # and its failure propagates: the marker is not written, so the
            # delivery stays reselectable and a later scan speaks the failure
            # again instead of the give-up going permanently silent.
            if confirm_give_up is not None:
                confirm_give_up(reason or "")
            _kv_request(
                state_key,
                "PUT",
                {
                    "subject": subject,
                    "conversation_id": str(conversation_id),
                    "delivery": delivery,
                    "head": head or record.get("head") or "",
                    "recreated": True,
                    "given_up": True,
                    **(
                        {"agent_profile_id": str(self.profile_id)}
                        if not self._cloud and self.profile_id is not None
                        else {}
                    ),
                },
            )
            return {
                "disposition": disposition,
                "conversation_id": str(conversation_id),
                "reason": reason,
            }

        new_record = {
            "subject": subject,
            "conversation_id": str(conversation_id),
            "delivery": delivery,
            "head": head or record.get("head") or "",
        }
        if not self._cloud and self.profile_id is not None:
            new_record["agent_profile_id"] = str(self.profile_id)
        # A recreated conversation replaces a dead one, so it takes its place in
        # the in-flight index; the dead id is pruned on the next count.
        if disposition in ("created", "recreated") and not self._cloud:
            self._index_add(str(conversation_id))
        if disposition == "created" and self._cloud:
            new_record["started_at"] = time.time()
        if disposition == "retried":
            error_retries += 1
        if error_retries:
            new_record["error_retries"] = error_retries
        # The recreation marker is written only while set: a subject that has
        # already been restarted once carries it until a new delivery starts
        # over, so the next scan sees the marker and gives up on a second
        # death. A brand-new subject carries no marker.
        if recreated or disposition == "recreated":
            new_record["recreated"] = True
        if already_given_up:
            new_record["given_up"] = True
        _kv_request(state_key, "PUT", new_record)
        return {
            "disposition": disposition,
            "conversation_id": str(conversation_id),
        }

    def _saved_checkout_dir(self, conversation_id: str) -> str:
        """Working directory the saved conversation was started in.

        Each scan runs in its own automation workspace, so the directory the
        conversation recorded can sit under an earlier run's base. Prefer that
        record; derive the path only when the conversation has none.
        """
        try:
            conversation = self._agent_server_get(
                f"/api/conversations/{conversation_id}"
            )
        except HTTPError as exc:
            if exc.code != 404:
                raise
            conversation = {}
        saved = (conversation.get("workspace") or {}).get("working_dir")
        if isinstance(saved, str) and saved:
            return saved
        return self._conversation_workspace(UUID(conversation_id)).working_dir

    def _recover_missing_checkout(
        self,
        record,
        state_key,
        subject,
        delivery,
        prompt,
        head,
        max_iterations,
        checkout_guard,
        checkout_blocker,
    ):
        """Replace a developer session only when its saved checkout is absent."""
        # Only an intact checkout ends the recovery here. A probe that fails or
        # answers oddly is not reported yet: two overlapping scans would both
        # post the blocker. It falls through to the lease, and the probe under
        # the lease reports it once.
        try:
            checkout = self._saved_checkout_dir(record["conversation_id"])
            command = (
                f"test -d {shlex.quote(checkout)} && test -e "
                f"{shlex.quote(posixpath.join(checkout, 'repo', '.git'))}"
            )
            result = self._workspace.execute_command(command, timeout=30)
        except Exception:  # noqa: BLE001 - the probe under the lease reports it
            result = None
        if result is not None and result.exit_code == 0:
            return None
        try:
            lease = ReviewCoordination(automation_fallback=True).claim(subject)
        except (RuntimeError, ValueError) as exc:
            reason = (
                "Could not coordinate saved checkout recovery: "
                f"{exc}. The automation owner must configure shared review "
                "coordination and trigger another scan."
            )
            return self._checkout_recovery_blocked(
                record, state_key, delivery, reason, checkout_blocker
            )
        if lease is None:
            return {
                "disposition": "in_progress",
                "conversation_id": record["conversation_id"],
            }
        try:
            latest = _kv_request(state_key, "GET") or {}
            if latest.get("conversation_id") != record.get("conversation_id"):
                return {
                    "disposition": "in_progress",
                    "conversation_id": latest.get("conversation_id")
                    or record["conversation_id"],
                }
            try:
                conversation = self._agent_server_get(
                    f"/api/conversations/{latest['conversation_id']}"
                )
            except HTTPError as exc:
                if exc.code != 404:
                    reason = (
                        "Could not verify the saved conversation status: "
                        f"HTTP {exc.code}. The station owner must restore Agent "
                        "Server access and trigger another scan."
                    )
                    return self._checkout_recovery_blocked(
                        latest, state_key, delivery, reason, checkout_blocker
                    )
            except Exception as exc:  # noqa: BLE001 - status must be known before replacement
                reason = (
                    "Could not verify the saved conversation status: "
                    f"{type(exc).__name__}. The station owner must restore Agent "
                    "Server access and trigger another scan."
                )
                return self._checkout_recovery_blocked(
                    latest, state_key, delivery, reason, checkout_blocker
                )
            else:
                status = str(conversation.get("execution_status") or "").lower()
                if status == "running":
                    return {
                        "disposition": "in_progress",
                        "conversation_id": latest["conversation_id"],
                    }
                if status not in {"idle", "paused", "finished", "error", "stuck"}:
                    reason = (
                        "Could not verify the saved conversation status: "
                        f"Agent Server returned {status or 'no status'}. The station "
                        "owner must inspect the saved conversation before recovery."
                    )
                    return self._checkout_recovery_blocked(
                        latest, state_key, delivery, reason, checkout_blocker
                    )
            checkout = "the saved working directory"
            try:
                checkout = self._saved_checkout_dir(latest["conversation_id"])
                command = (
                    f"test -d {shlex.quote(checkout)} && test -e "
                    f"{shlex.quote(posixpath.join(checkout, 'repo', '.git'))}"
                )
                result = self._workspace.execute_command(command, timeout=30)
            except Exception as exc:  # noqa: BLE001 - inability to verify is a blocker
                reason = (
                    f"Could not verify the saved checkout at {checkout}: "
                    f"{type(exc).__name__}. The station owner must restore "
                    "workspace access and trigger another scan."
                )
                return self._checkout_recovery_blocked(
                    latest, state_key, delivery, reason, checkout_blocker
                )
            if result.exit_code == 0:
                if (
                    (latest.get("checkout_recovery_blocker") or {}).get("delivery")
                    == delivery
                ):
                    latest.pop("checkout_recovery_blocker", None)
                    _kv_request(state_key, "PUT", latest)
                return None
            if result.exit_code != 1:
                reason = (
                    "Could not verify the saved checkout: workspace check exited "
                    f"with status {result.exit_code}. The station owner must inspect "
                    "workspace access before recovery."
                )
                return self._checkout_recovery_blocked(
                    latest, state_key, delivery, reason, checkout_blocker
                )
            try:
                reason = checkout_guard()
            except Exception as exc:  # noqa: BLE001 - source verification must fail closed
                reason = (
                    "Could not verify the current pull request head and branch: "
                    f"{type(exc).__name__}. The repository maintainer must restore "
                    "GitHub access and trigger another scan."
                )
            if reason:
                return self._checkout_recovery_blocked(
                    latest, state_key, delivery, reason, checkout_blocker
                )
            replacement_id = uuid4()
            replacement = {
                "subject": subject,
                "conversation_id": str(replacement_id),
                "delivery": delivery,
                "head": head or latest.get("head") or "",
                "agent_profile_id": str(self.profile_id),
            }
            _kv_request(state_key, "PUT", replacement)
            disposition, replacement_id, _ = self._deliver_local(
                replacement_id,
                prompt,
                False,
                False,
                False,
                False,
                False,
                None,
                max_iterations,
                head,
            )
            if disposition == "created":
                self._index_add(str(replacement_id))
            return {
                "disposition": disposition,
                "conversation_id": str(replacement_id),
            }
        finally:
            lease.release()

    def _checkout_recovery_blocked(
        self, record, state_key, delivery, reason, checkout_blocker
    ):
        blocker = record.get("checkout_recovery_blocker") or {}
        if blocker.get("delivery") != delivery:
            if checkout_blocker is not None:
                checkout_blocker(reason)
            record["checkout_recovery_blocker"] = {
                "delivery": delivery,
                "reason": reason,
            }
            _kv_request(state_key, "PUT", record)
        return {
            "disposition": "blocked",
            "conversation_id": str(record["conversation_id"]),
            "reason": reason,
        }

    def _replace_local_acp_route(
        self,
        record,
        state_key,
        subject,
        delivery,
        prompt,
        head,
        max_iterations,
        verdict_receipt,
    ):
        """Start one replacement under the reviewer lease and persist its route.

        Like the checkout recovery, the lease falls back to this automation's own
        key-value namespace when no shared coordination namespace is configured: a
        reviewer that runs as one scheduled automation only has to coordinate its own
        overlapping scans. A reviewer that also has an event-intake automation needs
        the shared namespace, which is used whenever it is configured.
        """
        lease = ReviewCoordination(automation_fallback=True).claim(subject)
        if lease is None:
            return {
                "disposition": "in_progress",
                "conversation_id": record["conversation_id"],
            }
        try:
            latest = _kv_request(state_key, "GET") or {}
            if latest.get("conversation_id") != record.get("conversation_id"):
                return {
                    "disposition": "in_progress",
                    "conversation_id": latest.get("conversation_id") or record["conversation_id"],
                }
            still_changed, previous_status = self._local_acp_profile_changed(latest)
            if not still_changed:
                return {
                    "disposition": "deduplicated",
                    "conversation_id": latest["conversation_id"],
                }
            if verdict_receipt is not None:
                try:
                    receipt = verdict_receipt(head or latest.get("head") or "")
                except Exception:
                    receipt = None
            else:
                receipt = self._published_verdict(latest)
            if receipt is not False:
                return {
                    "disposition": "deduplicated",
                    "conversation_id": latest["conversation_id"],
                }
            if previous_status == _RUNNING:
                return {
                    "disposition": "in_progress",
                    "conversation_id": latest["conversation_id"],
                }
            replacement_id = uuid4()
            replacement = {
                "subject": subject,
                "conversation_id": str(replacement_id),
                "delivery": delivery,
                "head": head or latest.get("head") or "",
                "agent_profile_id": str(self.profile_id),
            }
            _kv_request(state_key, "PUT", replacement)
            disposition, replacement_id, _ = self._deliver_local(
                replacement_id,
                prompt,
                False,
                False,
                False,
                False,
                False,
                None,
                max_iterations,
                head,
            )
            if disposition == "created":
                self._index_add(str(replacement_id))
            return {
                "disposition": disposition,
                "conversation_id": str(replacement_id),
            }
        finally:
            lease.release()

    def _local_acp_profile_changed(self, record) -> tuple[bool, str | None]:
        """Whether an unresolved local ACP session belongs to another profile revision."""
        previous_id = record.get("conversation_id")
        if not previous_id:
            return False, None
        try:
            conversation = self._agent_server_get(f"/api/conversations/{previous_id}")
        except HTTPError as exc:
            if exc.code == 404:
                return False, None
            raise
        agent = conversation.get("agent") or {}
        if agent.get("kind") != "ACPAgent":
            return False, str(conversation.get("execution_status") or "").lower()
        launched = conversation.get("launched_agent_profile") or {}
        launched_id = launched.get("agent_profile_id") or record.get("agent_profile_id")
        if not launched_id:
            return False, str(conversation.get("execution_status") or "").lower()
        if str(launched_id) != str(self.profile_id):
            return True, str(conversation.get("execution_status") or "").lower()
        launched_revision = launched.get("revision")
        if launched_revision is None:
            return False, str(conversation.get("execution_status") or "").lower()
        listing = self._agent_server_get("/api/agent-profiles")
        profiles = (listing or {}).get("profiles") or []
        current = next(
            (item for item in profiles if str(item.get("id")) == str(self.profile_id)),
            None,
        )
        changed = current is not None and current.get("revision") != launched_revision
        return changed, str(conversation.get("execution_status") or "").lower()

    def _published_verdict(self, record, verdict_receipt=None):
        """Whether the conversation the record names published its verdict.

        A supplied receipt checks publication on the recorded head. Without one,
        the conversation snapshot remains the generic dispatcher's completion
        signal. `None` means publication cannot be established, so dedupe stays
        fail-closed; `False` means the recorded head has no published review.
        """
        receipt = None
        if verdict_receipt is not None:
            try:
                receipt = verdict_receipt(record.get("head") or "")
            except Exception as exc:  # noqa: BLE001 - an unreadable receipt is inconclusive
                print(
                    json.dumps(
                        {
                            "verdict_check": "unreadable",
                            "head": record.get("head") or "",
                            "error": type(exc).__name__,
                        }
                    ),
                    flush=True,
                )
                return None
            if receipt is True:
                return True
            if receipt is None:
                return None
        conversation_id = record.get("conversation_id")
        if not conversation_id:
            return None
        try:
            status, response = self.review_snapshot(conversation_id)
        except Exception as exc:  # noqa: BLE001 - a verdict check never fails the delivery
            print(
                json.dumps(
                    {
                        "verdict_check": "unreadable",
                        "conversation_id": str(conversation_id),
                        "error": type(exc).__name__,
                    }
                ),
                flush=True,
            )
            return None
        if status != "finished":
            return None
        if verdict_receipt is not None:
            return False
        return bool(response)

    def _verdictless_idle(self, record, verdict_receipt=None):
        """Whether a same-delivery scan is stranded on a verdictless conversation.

        Issue #14's same-delivery stranding: the delivery key matches the record
        exactly, so the existing rules would report `deduplicated` without
        looking at the conversation. That is only correct when the conversation
        published its work. When it finished without a verdict, the head it was
        working on has no review and the scan must resume it instead. Returns
        `True` only for a finished, verdictless conversation; anything else -
        still running, published, or unreadable - keeps the existing behavior.
        """
        if self._published_verdict(record, verdict_receipt) is not False:
            return False
        if self._cloud:
            conversation = self._cloud.get(record.get("conversation_id") or "")
            return bool(conversation) and conversation.get(
                "sandbox_status"
            ) in ("RUNNING", "PAUSED")
        try:
            conversation = RemoteConversation.attach(
                self._workspace, UUID(record["conversation_id"]), visualizer=None
            )
            try:
                return conversation.state.execution_status in (
                    ConversationExecutionStatus.IDLE,
                    ConversationExecutionStatus.PAUSED,
                    ConversationExecutionStatus.FINISHED,
                )
            finally:
                conversation.close()
        except Exception:  # noqa: BLE001 - an unreadable conversation is not stranded
            return False

    def _index_key(self) -> str:
        return f"{_INDEX_KEY_PREFIX}{self.automation_id}"

    def _index_add(self, conversation_id: str) -> None:
        index = _kv_request(self._index_key(), "GET") or {}
        ids = list(index.get("conversations") or [])
        if conversation_id not in ids:
            ids.append(conversation_id)
            _kv_request(self._index_key(), "PUT", {"conversations": ids})

    def indexed_conversations(self) -> list[tuple[str, str]]:
        """(conversation_id, state_key) for every conversation this automation
        created, in index order. The developer station watches these each tick;
        `watch_budget` skips the ones that are gone or not running."""
        index = _kv_request(self._index_key(), "GET") or {}
        pairs = []
        for cid in index.get("conversations") or []:
            pairs.append(
                (str(cid), f"{_CONVERSATION_KEY_PREFIX}{cid}")
            )
        return pairs

    def watch_budget(self, conversation_id, state_key: str) -> None:
        """Warn a running conversation as its current run spends the step budget.

        Called once per tick for each running conversation the automation
        delivered to. The run loop stops a conversation at max_iteration_per_run
        with everything not pushed lost, so a conversation is warned while it can
        still deliver: once when the run passes the warning fraction of the limit
        the Agent Server reports for that conversation, once more at the final
        fraction. A warning is a user message delivered without starting a new
        run - a new run would reset the very counter the warning is about - so a
        running conversation reads it on its next turn.

        Warnings are recorded per run in the conversation's KV record, keyed to
        the run's start marker, so a later tick or a restarted station never
        repeats one while a new run starts fresh. A tick that first sees a run
        already past the final threshold sends only the final warning. Anything
        unreadable - the event stream, the conversation's limit, the conversation
        itself - is logged and skipped, never guessed, and the tick continues."""
        try:
            conversation = self._agent_server_get(f"/api/conversations/{conversation_id}")
        except HTTPError as exc:
            if exc.code == 404:
                return
            raise
        except Exception as exc:  # noqa: BLE001 - one conversation must not stop the tick
            print(
                f"Budget watch skipped for {conversation_id}: "
                f"{type(exc).__name__}: {exc}"
            )
            return
        # Only a run that is executing can spend the budget a warning is about.
        if str(conversation.get("execution_status") or "").lower() != "running":
            return
        try:
            limit = int(conversation["max_iterations"])
        except (KeyError, TypeError, ValueError) as exc:
            print(
                f"Budget watch skipped for {conversation_id}: "
                f"conversation limit unreadable: {type(exc).__name__}: {exc}"
            )
            return
        try:
            used, run_marker = run_step_count(self, conversation_id)
        except Exception as exc:  # noqa: BLE001 - a skipped warning beats a crash
            print(
                f"Budget watch skipped for {conversation_id}: "
                f"{type(exc).__name__}: {exc}"
            )
            return
        if limit < 1:
            return
        warn_at = int(limit * self._warn_fraction)
        final_at = int(limit * self._final_fraction)
        record = _kv_request(state_key, "GET") or {}
        budget = dict(record.get("budget") or {})
        if budget.get("run_marker") != run_marker:
            # A new run: the counter restarted, so warnings already sent belong
            # to the previous run and this run starts with none.
            budget = {"run_marker": run_marker, "warning": None, "final": None}
        if used >= final_at:
            level, template = "final", _BUDGET_FINAL_WARNING
        elif used >= warn_at:
            level, template = "warning", _BUDGET_WARNING
        else:
            return
        if budget.get(level) is not None:
            return  # already warned for this run at this threshold
        note = template.format(
            used=used,
            budget=limit,
            remaining=limit - used,
            rules=_SPLIT_RULES if level == "warning" else "",
        )
        self._send_budget_note(conversation_id, note)
        budget[level] = used
        record["budget"] = budget
        _kv_request(state_key, "PUT", record)

    def _send_budget_note(self, conversation_id, note: str) -> None:
        try:
            conversation = RemoteConversation.attach(self._workspace, conversation_id)
        except httpx.HTTPStatusError as exc:
            # A conversation that is gone cannot be warned; the delivery that
            # created it reports that itself.
            if exc.response.status_code != 404:
                raise
            print(f"Budget note not sent: conversation {conversation_id} is gone")
            return
        try:
            # send_message posts the note with run=False: the warning informs the
            # running turn, and a new run() would reset the step counter it names.
            conversation.send_message(note)
        finally:
            conversation.close()

    def watch_budgets(self) -> None:
        """Watch every conversation this automation created, once per tick.

        The developer station calls this after delivering the tick's work. Each
        conversation that is gone, not running, or whose event stream or limit
        cannot be read is skipped, so one conversation never stops the tick from
        reaching the others. Conversations this automation did not create - the
        reviewer and triage stations' - are never in the index, so they are not
        watched."""
        if self._cloud:
            # The OpenHands Cloud path has no per-conversation step limit to
            # warn against; Cloud conversations keep today's behaviour.
            return
        for conversation_id, state_key in self.indexed_conversations():
            try:
                self.watch_budget(conversation_id, state_key)
            except Exception as exc:  # noqa: BLE001 - one must not stop the tick
                print(
                    f"Budget watch skipped for {conversation_id}: "
                    f"{type(exc).__name__}: {exc}"
                )

    def _at_cap(self) -> bool:
        """Whether starting or resuming one more conversation would exceed
        `max_in_flight`. With no cap configured, no Agent Server read is made."""
        cap = _max_in_flight()
        return cap is not None and self.running_count() >= cap

    def running_count(self) -> int:
        """How many conversations this automation created are running now.

        Reads each indexed conversation from the Agent Server; ids whose
        conversation is gone are dropped from the index."""
        index = _kv_request(self._index_key(), "GET") or {}
        ids = list(index.get("conversations") or [])
        running, keep = 0, []
        for cid in ids:
            try:
                conversation = self._agent_server_get(f"/api/conversations/{cid}")
            except HTTPError as exc:
                if exc.code == 404:
                    continue
                raise
            keep.append(cid)
            if str(conversation.get("execution_status") or "").lower() == "running":
                running += 1
        if keep != ids:
            _kv_request(self._index_key(), "PUT", {"conversations": keep})
        return running

    def subject_conversation(self, subject: str) -> str | None:
        """The conversation this automation currently delivers `subject` to."""
        conversation_id = uuid5(NAMESPACE_URL, f"{self.automation_id}:{subject}")
        record = _kv_request(f"{_CONVERSATION_KEY_PREFIX}{conversation_id}", "GET")
        return (record or {}).get("conversation_id") or None

    def delivery_sent(self, subject: str, delivery: str) -> bool:
        """Whether `delivery` is the one last sent for `subject`, finished or not."""
        conversation_id = uuid5(NAMESPACE_URL, f"{self.automation_id}:{subject}")
        record = _kv_request(f"{_CONVERSATION_KEY_PREFIX}{conversation_id}", "GET")
        return bool(record) and record.get("delivery") == delivery

    def delivery_finished(self, subject: str, delivery: str) -> bool:
        """Whether `delivery` was sent for `subject` and its conversation is past
        any further turn `deliver` would give it. Read-only: it never starts,
        resumes or messages one.

        It mirrors `deliver`'s terminal states, so a caller that acts on it does
        not pre-empt a retry: `finished`, a conversation or sandbox that is gone
        or paused, or an `error`/`stuck` one whose retries are used up. A running,
        idle, resumable or still-starting conversation is not finished.
        """
        conversation_id = uuid5(NAMESPACE_URL, f"{self.automation_id}:{subject}")
        record = _kv_request(f"{_CONVERSATION_KEY_PREFIX}{conversation_id}", "GET")
        if not record or record.get("delivery") != delivery:
            return False
        current_id = record.get("conversation_id") or conversation_id
        if self._cloud:
            conversation = self._cloud.get(current_id)
            if conversation is None:
                # Not listed yet: its start is still in flight.
                return False
            sandbox = conversation.get("sandbox_status")
            status = str(conversation.get("execution_status") or "").lower()
            # The API reports execution_status only while the sandbox answers, so
            # a paused or dead sandbox with no status is a conversation that ended.
            if sandbox in ("ERROR", "MISSING") or (not status and sandbox == "PAUSED"):
                return True
        else:
            try:
                status = str(
                    self._agent_server_get(f"/api/conversations/{current_id}").get(
                        "execution_status"
                    )
                    or ""
                ).lower()
            except HTTPError as exc:
                if exc.code != 404:
                    raise
                return True
        if status == "finished":
            return True
        if status in ("error", "stuck"):
            return bool(record.get("given_up")) or int(
                record.get("error_retries") or 0
            ) >= _MAX_ERROR_RETRIES
        return False

    def llm_provenance(self, conversation_id: str) -> tuple[str, str] | None:
        """The LLM profile name and model a conversation runs, or None if it is gone.

        Both are read back from the conversation, never from the automation's
        current settings: the server resolves the agent profile when it starts
        the conversation, and a reused conversation keeps that LLM after the
        profile is edited. The model is the conversation's own. The LLM profile
        name comes from the launching agent profile only while that profile is
        still at its launch revision, and is `unknown` otherwise.
        """
        if self._cloud:
            conversation = self._cloud.get(conversation_id)
            if conversation is None:
                return None
            model = conversation.get("llm_model")
        else:
            try:
                conversation = self._agent_server_get(
                    f"/api/conversations/{conversation_id}"
                )
            except HTTPError as exc:
                if exc.code == 404:
                    return None
                raise
            agent = conversation.get("agent") or {}
            model = conversation.get("current_model_id")
            if model is None and agent.get("kind") != "ACPAgent":
                model = (agent.get("llm") or {}).get("model")
        launched = conversation.get("launched_agent_profile") or {}
        profile = "unknown"
        if launched.get("agent_profile_id"):
            try:
                if self._cloud:
                    profiles = self._cloud.agent_profiles()
                else:
                    listing = self._agent_server_get("/api/agent-profiles")
                    profiles = (listing or {}).get("profiles") or []
            except Exception as exc:  # noqa: BLE001 - the model is still known
                print(f"Could not read agent profiles: {type(exc).__name__}: {exc}")
                profiles = []
            for item in profiles:
                if str(item.get("id")) == str(launched["agent_profile_id"]):
                    if item.get("revision") == launched.get("revision"):
                        profile = item.get("llm_profile_ref") or "unknown"
                    break
        return profile, model or "unknown"

    def _agent_server_get(self, path: str) -> dict:
        request = Request(
            f"{self.agent_url.rstrip('/')}{path}",
            headers={"X-Session-API-Key": self.api_key},
        )
        with urlopen(request, timeout=90) as response:
            return json.load(response)

    def _is_running_over_rest(self, conversation_id) -> bool:
        """Whether the Agent Server's REST state reads `running` for the id."""
        try:
            info = self._agent_server_get(f"/api/conversations/{conversation_id}")
        except Exception:  # noqa: BLE001 - unreadable means not known to be busy
            return False
        return info.get("execution_status") == "running"

    def _deliver_cloud(
        self,
        record,
        conversation_id,
        subject,
        prompt,
        same_delivery,
        same_head,
        can_retry,
        head="",
        superseded=False,
        stranded=False,
    ):
        """Deliver through the OpenHands API; return the disposition and the id.

        The id is the subject's stable one until its conversation can no longer
        take a turn - its start never completed, or its sandbox is gone - and a
        fresh id from then on, because the API does not start an id twice. The
        KV record carries whichever is current.
        """
        current_id = record.get("conversation_id") or conversation_id
        conversation = self._cloud.get(current_id)

        if conversation is None:
            started = time.time() - float(record.get("started_at") or 0)
            if started < _CLOUD_START_GRACE_SECONDS:
                # The API is still bringing the subject's conversation up and
                # does not list it yet. Starting another would run two for one
                # subject, so even a new revision waits: the record is left as
                # it is and the next trigger delivers it.
                return "in_progress", current_id
        elif conversation.get("sandbox_status") in ("ERROR", "MISSING"):
            if same_delivery:
                return "deduplicated", current_id
            conversation = None

        if conversation is None:
            new_id = uuid4() if record else conversation_id
            self._cloud.start(
                new_id, self.profile_id, subject, _render(prompt, new_id)
            )
            return "created", new_id

        status = conversation.get("execution_status")
        if status == "running" and (same_delivery or same_head):
            return "in_progress", current_id
        if same_delivery:
            if stranded:
                # Issue #14: the delivery matches, but the conversation finished
                # without a verdict, so this head has no review. Resume it on the
                # current revision rather than report it deduplicated and strand
                # the head. A sandbox the API no longer lists is not resumable
                # here; `_verdictless_idle` only reports stranded while it does.
                self._cloud.send(
                    conversation,
                    _superseded_note(head) + _render(prompt, current_id),
                )
                return "resumed", current_id
            if status in ("idle", "paused"):
                self._cloud.run(conversation)
                return "resumed", current_id
            if status in ("error", "stuck") and can_retry:
                # The delivery matched but its conversation died (error) or
                # looped on one action (stuck) before the work finished, so send
                # the revision again rather than strand it. The API reports an
                # execution status only while the sandbox runs, so an errored
                # conversation whose sandbox was already paused is not seen here
                # and keeps reporting deduplicated.
                note = _STUCK_NOTE if status == "stuck" else ""
                self._cloud.send(conversation, note + _render(prompt, current_id))
                return "retried", current_id
            return "deduplicated", current_id
        # A changed head, or a head a human clarified since, is new work on the
        # same subject: send the revision as the conversation's next turn. When
        # the previous attempt ended without a verdict because its head was
        # superseded (issue #14), the turn leads with that note.
        self._cloud.send(
            conversation,
            (_superseded_note(head) if superseded else "")
            + _render(prompt, current_id),
        )
        return "resumed", current_id

    def _deliver_local(
        self,
        conversation_id,
        prompt,
        same_delivery,
        same_head,
        can_retry,
        recreated=False,
        already_given_up=False,
        work_present=None,
        max_iterations=None,
        head="",
        superseded=False,
        stranded=False,
    ):
        """Deliver through the Agent Server; return the disposition, the id, and
        the dead end's reason (only on a give-up).

        The id is the subject's current one until its conversation is beyond
        in-place recovery - an unrecoverable error, or a finish with the work
        still absent - and a fresh one from then on, because a turn resent into
        the same history cannot clear it. The KV record carries whichever is
        current. One recreation is allowed per subject per delivery; a
        recreated conversation that dies the same way gives up instead of
        spinning, and a delivery that was already given up on stays silent.
        """
        if self._workspace is None:
            raise RuntimeError("AgentConversationDispatcher must be used as a context")

        try:
            conversation = RemoteConversation.attach(
                self._workspace, conversation_id, visualizer=None
            )
            disposition = "resumed"
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            if self._at_cap():
                return "deferred", conversation_id, None
            conversation_id = self._start_conversation(
                conversation_id, prompt, max_iterations
            )
            conversation = None
            disposition = "created"
        except Exception as exc:
            # The Agent Server does not finish the WebSocket handshake while a
            # tool call blocks the conversation, so a busy conversation cannot
            # be attached. Its REST state still answers: when that reads
            # `running` the delivery is in progress and a later scan delivers
            # again. Any other failure stays fatal.
            if WebSocketConnectionError is None or not isinstance(
                exc, WebSocketConnectionError
            ):
                raise
            if not self._is_running_over_rest(conversation_id):
                raise
            return "in_progress", conversation_id, None
        try:
            if disposition != "resumed" or conversation is None:
                # A just-started conversation needs no turn; the initial message
                # already ran it.
                return disposition, conversation_id, None
            limit_resume = False
            if self.usage_limit_hold:
                event = (
                    _last_conversation_error(conversation)
                    if conversation.state.execution_status
                    == ConversationExecutionStatus.ERROR
                    else None
                )
                if event is not None and is_usage_limit(event):
                    until = self._hold_for_usage_limit(event)
                    if until is not None:
                        print(
                            json.dumps({
                                "usage_limit": "hit",
                                "profile": str(self.profile_id),
                                "until": datetime.fromtimestamp(until, timezone.utc).isoformat(),
                            }),
                            flush=True,
                        )
                        return "limited", conversation_id, None
                    # The limit this error reports has ended: resume the
                    # conversation instead of treating the error as a death.
                    limit_resume = True
            dead_reason = (
                None if limit_resume
                else _conversation_dead_reason(conversation, work_present)
            )
            if dead_reason is not None:
                # The conversation is dead in a way a resent turn cannot clear:
                # the input it rejected is its own history. Restart it once
                # (unless this delivery already did) with a clean history under
                # a fresh id, and give up if that restart dies the same way. A
                # delivery that was already given up on stays silent: the
                # failure was spoken once, so no second comment and no send.
                if already_given_up:
                    return "deduplicated", conversation_id, None
                if not recreated:
                    if self._at_cap():
                        return "deferred", conversation_id, None
                    # The dead conversation still exists, so its id is not free:
                    # the restart takes a fresh one and the record carries it.
                    # It launches under the same per-run limit as the original:
                    # the prompt names the station's budget, so a recreation
                    # that ran under the Agent Server default would break that
                    # contract (issue #10).
                    conversation_id = self._start_conversation(
                        uuid4(), prompt, max_iterations
                    )
                    return "recreated", conversation_id, None
                return "give_up", conversation_id, dead_reason
            running = (
                conversation.state.execution_status
                == ConversationExecutionStatus.RUNNING
            )
            if running and (same_delivery or same_head):
                # A turn is already running for this very revision, so a new
                # trigger is not new work: report the live conversation
                # rather than starting a second pass beside it.
                conversation.update_secrets(self._secrets)
                disposition = "in_progress"
            elif (
                not running
                and self._would_run(
                    conversation, same_delivery, stranded, can_retry or limit_resume
                )
                and self._at_cap()
            ):
                # Every branch below makes a conversation that is not running
                # run; at the cap it waits for a later scan instead.
                disposition = "deferred"
            elif same_delivery:
                if stranded:
                    conversation.update_secrets(self._secrets)
                    conversation.send_message(
                        _superseded_note(head) + _render(prompt, conversation_id)
                    )
                    conversation.run(blocking=False)
                    disposition = "resumed"
                elif conversation.state.execution_status in (
                    ConversationExecutionStatus.IDLE,
                    ConversationExecutionStatus.PAUSED,
                ):
                    conversation.update_secrets(self._secrets)
                    conversation.run(blocking=False)
                    disposition = "resumed"
                elif (can_retry or limit_resume) and conversation.state.execution_status in (
                    ConversationExecutionStatus.ERROR,
                    ConversationExecutionStatus.STUCK,
                ):
                    # The delivery matched but its conversation died (error) or
                    # looped on one action (stuck) before the work finished, so
                    # send the revision again rather than strand it. The SDK
                    # opens a fresh stuck-detection window when a stuck
                    # conversation is resumed.
                    stuck = (
                        conversation.state.execution_status
                        == ConversationExecutionStatus.STUCK
                    )
                    conversation.update_secrets(self._secrets)
                    conversation.send_message(
                        (_STUCK_NOTE if stuck else "")
                        + _render(prompt, conversation_id)
                    )
                    conversation.run(blocking=False)
                    # A resume after a usage limit is not a failed attempt.
                    disposition = "resumed" if limit_resume else "retried"
                else:
                    disposition = "deduplicated"
            else:
                # A changed head, or a head a human clarified since, is new
                # work on the same subject: reuse the conversation and send
                # the revision as its next turn. When the previous attempt
                # ended without a verdict because its head was superseded
                # (issue #14), the turn leads with that note.
                conversation.update_secrets(self._secrets)
                conversation.send_message(
                    (_superseded_note(head) if superseded else "")
                    + _render(prompt, conversation_id)
                )
                conversation.run(blocking=False)
            return disposition, conversation_id, None
        finally:
            if conversation is not None:
                conversation.close()

    @staticmethod
    def _would_run(conversation, same_delivery, stranded, can_retry) -> bool:
        """Whether delivering now would make this not-running conversation run."""
        if not same_delivery:
            return True
        status = conversation.state.execution_status
        if stranded or status in (
            ConversationExecutionStatus.IDLE,
            ConversationExecutionStatus.PAUSED,
        ):
            return True
        return can_retry and status in (
            ConversationExecutionStatus.ERROR,
            ConversationExecutionStatus.STUCK,
        )

    def _start_conversation(
        self, conversation_id: UUID, prompt, max_iterations: int | None = None
    ) -> UUID:
        """Start the subject's conversation under `conversation_id` and return
        it. The id is the caller's choice: the subject's current one when its
        old conversation is gone (a 404, so the id is free), or a fresh one
        when restarting a subject whose conversation still exists and is beyond
        in-place recovery (a second conversation may not reuse a live id).
        `max_iterations` is the per-run step limit the new conversation is
        launched under (issue #10); None launches under the Agent Server's
        default, as the reviewer and triage stations do today."""
        request = StartConversationRequest(
            workspace=self._conversation_workspace(conversation_id),
            conversation_id=conversation_id,
            agent_profile_id=self.profile_id,
            secrets=self._secrets,
            initial_message=SendMessageRequest(
                content=[TextContent(text=with_host_skills_note(_render(prompt, conversation_id)))],
                run=True,
            ),
        )
        if max_iterations is not None:
            request.max_iterations = max_iterations
        # Creation hands back a live handle with a started callback client, so
        # it is closed as the old creation path closed it: the initial message
        # already ran the conversation, and dropping the handle would leak a
        # started connection.
        conversation = RemoteConversation.create(
            self._workspace, request, visualizer=None
        )
        conversation.close()
        return conversation_id

    def review_snapshot(self, conversation_id):
        if self._cloud:
            conversation = self._cloud.get(conversation_id)
            if conversation is None:
                return "missing", ""
            status = conversation.get("execution_status", "unknown")
            if status != "finished":
                return status, ""
            result = self._cloud._request(
                "GET",
                f"{conversation['conversation_url']}/agent_final_response",
                headers={"X-Session-API-Key": conversation["session_api_key"]},
            )
            return status, result.get("response", "")
        headers = {"X-Session-API-Key": self.api_key}
        base = f"{self.agent_url.rstrip('/')}/api/conversations/{conversation_id}"
        try:
            with urlopen(Request(base, headers=headers), timeout=90) as response:
                status = json.load(response).get("execution_status", "unknown")
        except HTTPError as exc:
            if exc.code == 404:
                return "missing", ""
            raise
        if status != "finished":
            return status, ""
        with urlopen(
            Request(base + "/agent_final_response", headers=headers), timeout=90
        ) as response:
            return status, json.load(response).get("response", "")

    def start_review_work(self, conversation_id, subject, prompt):
        if self._cloud:
            self._cloud.start(UUID(conversation_id), self.profile_id, subject, prompt)
            return
        if self._workspace is None:
            raise RuntimeError("Dispatcher must be used as a context")
        conversation = RemoteConversation.create(
            self._workspace,
            StartConversationRequest(
                workspace=self._conversation_workspace(UUID(conversation_id)),
                conversation_id=UUID(conversation_id),
                agent_profile_id=self.profile_id,
                secrets=self._secrets,
                initial_message=SendMessageRequest(
                    content=[TextContent(text=with_host_skills_note(prompt))], run=True
                ),
            ),
            visualizer=None,
        )
        conversation.close()


class ReviewCoordination:
    """CAS against the automation service's shared, user-authorized KV namespace."""

    def __init__(self, automation_fallback=False):
        namespace = os.environ.get("REVIEW_COORDINATION_AUTOMATION_ID")
        key = os.environ.get("REVIEW_COORDINATION_API_KEY")
        bearer = False
        if automation_fallback and (not namespace or not key):
            payload = json.loads(os.environ.get("AUTOMATION_EVENT_PAYLOAD", "{}"))
            namespace = payload.get("automation_id")
            key = os.environ.get("AUTOMATION_KV_TOKEN")
            bearer = True
        if not namespace or not key:
            raise RuntimeError(
                "shared coordination namespace and API key are unavailable"
            )
        self.query = urlencode({"automation_id": str(UUID(namespace))})
        self.base = os.environ["AUTOMATION_API_URL"].rstrip("/")
        auth_header = "Authorization" if bearer else "X-Session-API-Key"
        auth_value = f"Bearer {key}" if bearer else key
        self.headers = {auth_header: auth_value, "Content-Type": "application/json"}

    def request(self, key, method="GET", value=None, condition=""):
        request = Request(
            f"{self.base}/v1/kv/{key}?{self.query}&{condition}",
            data=None if value is None else json.dumps(value).encode(),
            headers=self.headers,
            method=method,
        )
        try:
            with urlopen(request, timeout=90) as response:
                return json.load(response)
        except HTTPError as exc:
            if method == "GET" and exc.code == 404:
                return None
            raise

    def claim(self, subject, *, existing_only=False):
        key = "review-work-" + str(uuid5(NAMESPACE_URL, subject))
        for _ in range(5):
            current = self.request(key, condition="meta=true")
            if current is None and existing_only:
                return None
            value = (current or {}).get("value") or {}
            if value.get("lease_until", 0) > time.time():
                return None
            value = {**value, "owner": str(uuid4()), "lease_until": time.time() + 180}
            condition = f"if_version={current['version']}" if current else "nx=true"
            try:
                self.request(key, "PUT", value, condition)
                return ReviewLease(self, key, value)
            except HTTPError as exc:
                if exc.code != 409:
                    raise
        return None


class ReviewLease:
    def __init__(self, store, key, value):
        self.store, self.key, self.value = store, key, value
        self.owner = value["owner"]

    def save(self, **changes):
        for _ in range(5):
            current = self.store.request(self.key, condition="meta=true")
            value = current["value"]
            if (
                value.get("owner") != self.owner
                or value.get("lease_until", 0) <= time.time()
            ):
                raise RuntimeError("Review lease lost; refusing side effects")
            updated = {**self.value, **changes}
            try:
                self.store.request(
                    self.key, "PUT", updated, f"if_version={current['version']}"
                )
                self.value = updated
                return
            except HTTPError as exc:
                if exc.code != 409:
                    raise
        raise RuntimeError("Review coordination contention; retry next scan")

    def release(self):
        self.save(lease_until=0)
