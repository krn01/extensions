import json
from unittest.mock import MagicMock
from urllib.error import HTTPError
from uuid import NAMESPACE_URL, UUID, uuid5

import agent_conversation
import github_client
import pytest
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.secret import LookupSecret


def _dispatcher(monkeypatch):
    monkeypatch.setenv("AGENT_SERVER_URL", "http://agent")
    monkeypatch.setenv("SESSION_API_KEY", "session")
    monkeypatch.setenv(
        "AUTOMATION_AGENT_PROFILE_ID", "11111111-1111-4111-8111-111111111111"
    )
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "automation-1"})
    )
    return agent_conversation.AgentConversationDispatcher()


def _state_key(subject):
    conversation_id = uuid5(NAMESPACE_URL, f"automation-1:{subject}")
    return f"agent-conversation-{conversation_id}"


def _fake_kv(monkeypatch, state):
    def request(key, method, value=None):
        if method == "GET":
            return state.get(key)
        state[key] = value
        return {"key": key, "value": value}

    monkeypatch.setattr(agent_conversation, "_kv_request", request)


def test_github_secret_falls_back_to_agent_server(monkeypatch):
    monkeypatch.delenv("REVIEW_TOKEN", raising=False)
    monkeypatch.setenv("AGENT_SERVER_URL", "http://agent")
    monkeypatch.setenv("SESSION_API_KEY", "session")
    secret = MagicMock()
    secret.get_value.return_value = "saved-token"
    workspace = MagicMock()
    workspace.get_secrets.return_value = {"REVIEW_TOKEN": secret}
    monkeypatch.setattr(
        "openhands.sdk.workspace.RemoteWorkspace", lambda **kwargs: workspace
    )

    assert github_client._load_secret("REVIEW_TOKEN") == "saved-token"
    workspace.get_secrets.assert_called_once_with(["REVIEW_TOKEN"])
    workspace.reset_client.assert_called_once_with()


def test_new_subject_uses_selected_profile_and_persists_mapping(monkeypatch, tmp_path):
    state = {}
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    scoped_secrets = {
        "GITHUB_TOKEN": LookupSecret(url="/api/settings/secrets/GITHUB_TOKEN")
    }
    workspace.get_secrets.return_value = scoped_secrets
    remote_workspace = MagicMock(return_value=workspace)
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", remote_workspace)
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing",
        request=MagicMock(),
        response=MagicMock(status_code=404),
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    conversation = MagicMock()
    create = MagicMock(return_value=conversation)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:7", "revision-1", "work")

    request = create.call_args.args[1]
    remote_workspace.assert_called_once_with(
        host="http://agent", api_key="session", working_dir=str(tmp_path)
    )
    assert request.workspace.working_dir == str(tmp_path)
    assert request.agent_profile_id == UUID("11111111-1111-4111-8111-111111111111")
    assert request.secrets == scoped_secrets
    workspace.get_secrets.assert_called_once_with(
        agent_profile_id="11111111-1111-4111-8111-111111111111"
    )
    assert request.initial_message.run is True
    assert result["disposition"] == "created"
    record = state[_state_key("repo:issue:7")]
    assert record == {
        "subject": "repo:issue:7",
        "conversation_id": result["conversation_id"],
        "delivery": "revision-1",
        # A caller with no revision identity records an empty head, which keeps
        # the dedupe keyed on `delivery` alone.
        "head": "",
    }


def test_review_work_uses_configured_local_workspace(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    remote_workspace = MagicMock(return_value=workspace)
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", remote_workspace)
    conversation = MagicMock()
    create = MagicMock(return_value=conversation)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)

    with _dispatcher(monkeypatch) as dispatcher:
        dispatcher.start_review_work(
            "22222222-2222-4222-8222-222222222222", "repo:pr:9", "review"
        )

    request = create.call_args.args[1]
    remote_workspace.assert_called_once_with(
        host="http://agent", api_key="session", working_dir=str(tmp_path)
    )
    assert request.workspace.working_dir == str(tmp_path)
    conversation.close.assert_called_once_with()


def test_known_subject_resumes_once_per_delivery(monkeypatch):
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    scoped_secrets = {
        "GITHUB_TOKEN": LookupSecret(url="/api/settings/secrets/GITHUB_TOKEN")
    }
    workspace.get_secrets.return_value = scoped_secrets
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    conversation = MagicMock()
    conversation.state.execution_status = ConversationExecutionStatus.FINISHED
    attach = MagicMock(return_value=conversation)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "attach", attach)
    with _dispatcher(monkeypatch) as dispatcher:
        duplicate = dispatcher.deliver("repo:pr:9", "head-1", "old")
        resumed = dispatcher.deliver("repo:pr:9", "head-2", "new")

    assert duplicate["disposition"] == "deduplicated"
    assert resumed["disposition"] == "resumed"
    conversation.update_secrets.assert_called_once_with(scoped_secrets)
    conversation.send_message.assert_called_once_with("new")
    conversation.run.assert_called_once_with(blocking=False)


@pytest.mark.parametrize(
    ("status", "disposition", "should_run"),
    [
        (ConversationExecutionStatus.IDLE, "resumed", True),
        (ConversationExecutionStatus.PAUSED, "resumed", True),
        (ConversationExecutionStatus.RUNNING, "in_progress", False),
    ],
)
def test_same_delivery_resumes_only_inactive_conversation(
    monkeypatch, status, disposition, should_run
):
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    conversation = MagicMock()
    conversation.state.execution_status = status
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=conversation),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "head-1", "old")

    assert result["disposition"] == disposition
    conversation.send_message.assert_not_called()
    conversation.update_secrets.assert_called_once_with(dispatcher._secrets)
    if should_run:
        conversation.run.assert_called_once_with(blocking=False)
    else:
        conversation.run.assert_not_called()


def test_new_delivery_on_a_running_same_head_is_not_a_second_review(monkeypatch):
    """A fresh trigger for a head already under review must not start a review.

    This is the duplicate the trigger-keyed delivery alone allowed: a second
    review request (or a label re-applied after the bot's own handoff) produces a
    new delivery key, which would send a new turn and publish a second review of
    the head an in-flight conversation is already reviewing.
    """
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "42:head-2",
            "head": "head-2",
        }
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    conversation = MagicMock()
    conversation.state.execution_status = ConversationExecutionStatus.RUNNING
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=conversation),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "43:head-2", "again", head="head-2")

    assert result["disposition"] == "in_progress"
    conversation.send_message.assert_not_called()
    conversation.run.assert_not_called()
    # The revision the live turn is working on is left recorded, not overwritten
    # by the trigger that arrived beside it.
    assert state[_state_key("repo:pr:9")]["delivery"] == "42:head-2"


def test_new_delivery_on_a_running_new_head_still_sends_a_turn(monkeypatch):
    """A moved head is new work, so the running conversation gets the new turn."""
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "42:head-1",
            "head": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    conversation = MagicMock()
    conversation.state.execution_status = ConversationExecutionStatus.RUNNING
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=conversation),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "43:head-2", "next", head="head-2")

    assert result["disposition"] == "resumed"
    conversation.send_message.assert_called_once_with("next")
    conversation.run.assert_called_once_with(blocking=False)
    assert state[_state_key("repo:pr:9")] == {
        "subject": "repo:pr:9",
        "conversation_id": result["conversation_id"],
        "delivery": "43:head-2",
        "head": "head-2",
    }


def _errored_local_conversation(monkeypatch):
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    conversation = MagicMock()
    conversation.state.execution_status = ConversationExecutionStatus.ERROR
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=conversation),
    )
    return conversation


def _error_event(code, detail, retryable=None):
    """A `ConversationErrorEvent`; with `retryable` unset the SDK classifies it."""
    if retryable is None:
        return ConversationErrorEvent(source="environment", code=code, detail=detail)
    from openhands.sdk.event.error_classification import ErrorClassification

    return ConversationErrorEvent(
        source="environment",
        code=code,
        detail=detail,
        classification=ErrorClassification(kind="transient", retryable=retryable),
    )


def _local_conversation(monkeypatch, tmp_path, status, events=()):
    """Attach a conversation with `status` and `events`; return it and `create`.

    A real `working_dir` is needed because a recreation starts a fresh
    conversation, which builds a workspace from it."""
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    conversation = MagicMock()
    conversation.state.execution_status = status
    conversation.state.events = list(events)
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=conversation),
    )
    create = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)
    return conversation, create


def _subject_state(state, subject, delivery, conversation_id="22222222-2222-4222-8222-222222222222", **extra):
    state[_state_key(subject)] = {
        "subject": subject,
        "conversation_id": conversation_id,
        "delivery": delivery,
        "head": "",
        **extra,
    }
    return state


def test_non_retryable_error_is_recreated_with_a_fresh_id(monkeypatch, tmp_path):
    """An ERROR whose last error is not retryable gets a fresh conversation,
    not a re-send into the poisoned history."""
    state = {}
    _fake_kv(monkeypatch, state)
    _subject_state(state, "repo:issue:9", "9:u9")
    dead = _error_event("LLMBadRequestError", "Failed to tokenize prompt")
    conversation, create = _local_conversation(
        monkeypatch, tmp_path, ConversationExecutionStatus.ERROR, [dead]
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:9", "9:u9", "work", work_present=True)

    assert result["disposition"] == "recreated"
    # The poisoned conversation is left alone: no turn is sent into it.
    conversation.send_message.assert_not_called()
    conversation.run.assert_not_called()
    # A new conversation started under a fresh id, not the dead one's.
    assert create.call_count == 1
    new_id = create.call_args.args[1].conversation_id
    assert str(new_id) == result["conversation_id"]
    assert str(new_id) != "22222222-2222-4222-8222-222222222222"
    # The record carries the new id, and the subject maps to it from then on.
    record = state[_state_key("repo:issue:9")]
    assert record["conversation_id"] == str(new_id)
    assert record["recreated"] is True
    assert dispatcher.subject_conversation("repo:issue:9") == str(new_id)


def test_max_iterations_and_context_exceeded_are_recreated(monkeypatch, tmp_path):
    """Budget exhaustion and context overflow are history-caused: a resent turn
    cannot clear them, so both are recreated even though the SDK classifies the
    context overflow as retryable."""
    for code in ("MaxIterationsReached", "LLMContextWindowExceedError"):
        state = {}
        _fake_kv(monkeypatch, state)
        _subject_state(state, "repo:issue:9", "9:u9")
        event = _error_event(code, "history-caused")
        conversation, create = _local_conversation(
            monkeypatch, tmp_path, ConversationExecutionStatus.ERROR, [event]
        )
        with _dispatcher(monkeypatch) as dispatcher:
            result = dispatcher.deliver("repo:issue:9", "9:u9", "work")
        assert result["disposition"] == "recreated", code
        conversation.send_message.assert_not_called()
        assert create.call_count == 1


def test_retryable_error_is_still_retried_in_place(monkeypatch, tmp_path):
    """An ERROR the SDK classifies as retryable, outside the history-caused set,
    keeps today's in-place retry and bound."""
    state = {}
    _fake_kv(monkeypatch, state)
    _subject_state(state, "repo:issue:9", "9:u9")
    event = _error_event("LLMRateLimitError", "429")
    conversation, create = _local_conversation(
        monkeypatch, tmp_path, ConversationExecutionStatus.ERROR, [event]
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:9", "9:u9", "work")

    assert result["disposition"] == "retried"
    conversation.send_message.assert_called_once_with("work")
    conversation.run.assert_called_once_with(blocking=False)
    create.assert_not_called()
    assert state[_state_key("repo:issue:9")]["error_retries"] == 1


def test_error_without_an_error_event_is_still_retried(monkeypatch, tmp_path):
    """An ERROR with no ConversationErrorEvent has no classification to read, so
    it is treated as retryable and retried in place, as today."""
    state = {}
    _fake_kv(monkeypatch, state)
    _subject_state(state, "repo:issue:9", "9:u9")
    conversation, create = _local_conversation(
        monkeypatch, tmp_path, ConversationExecutionStatus.ERROR, []
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:9", "9:u9", "work")

    assert result["disposition"] == "retried"
    create.assert_not_called()


def test_stuck_conversation_is_still_retried_in_place(monkeypatch, tmp_path):
    """STUCK is not a dead end: it is re-sent with the note, bound included."""
    state = {}
    _fake_kv(monkeypatch, state)
    _subject_state(state, "repo:issue:9", "9:u9")
    conversation, create = _local_conversation(
        monkeypatch, tmp_path, ConversationExecutionStatus.STUCK
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:9", "9:u9", "work")

    assert result["disposition"] == "retried"
    (sent,) = conversation.send_message.call_args.args
    assert sent == agent_conversation._STUCK_NOTE + "work"
    create.assert_not_called()


def test_finished_without_work_is_recreated(monkeypatch, tmp_path):
    """A finished conversation whose work is absent (no branch, no PR) is a
    fruitless finish, not a success: it is recreated, not deduplicated."""
    state = {}
    _fake_kv(monkeypatch, state)
    _subject_state(state, "repo:issue:9", "9:u9")
    conversation, create = _local_conversation(
        monkeypatch, tmp_path, ConversationExecutionStatus.FINISHED
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:9", "9:u9", "work", work_present=False)

    assert result["disposition"] == "recreated"
    assert create.call_count == 1
    conversation.send_message.assert_not_called()


def test_finished_with_work_present_is_deduplicated(monkeypatch, tmp_path):
    """A finished conversation whose work exists (branch or PR) is left alone."""
    state = {}
    _fake_kv(monkeypatch, state)
    _subject_state(state, "repo:issue:9", "9:u9")
    conversation, create = _local_conversation(
        monkeypatch, tmp_path, ConversationExecutionStatus.FINISHED
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:9", "9:u9", "work", work_present=True)

    assert result["disposition"] == "deduplicated"
    create.assert_not_called()
    conversation.send_message.assert_not_called()


def test_finished_without_work_evidence_is_handled_as_today(monkeypatch, tmp_path):
    """No work evidence (the caller holds none) does not by itself make a
    finished conversation dead: it is deduplicated, as today."""
    state = {}
    _fake_kv(monkeypatch, state)
    _subject_state(state, "repo:issue:9", "9:u9")
    conversation, create = _local_conversation(
        monkeypatch, tmp_path, ConversationExecutionStatus.FINISHED
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:9", "9:u9", "work", work_present=None)

    assert result["disposition"] == "deduplicated"
    create.assert_not_called()


def test_recreated_conversation_that_dies_gives_up(monkeypatch, tmp_path):
    """One recreation is allowed. If the fresh conversation dies the same way,
    the next delivery sends nothing to either and returns the terminal
    disposition with the ending named."""
    state = {}
    _fake_kv(monkeypatch, state)
    fresh_id = "33333333-3333-4333-8333-333333333333"
    # The first death was already restarted: the record carries the fresh id
    # and the recreation marker.
    _subject_state(
        state, "repo:issue:9", "9:u9", conversation_id=fresh_id, recreated=True
    )
    event = _error_event("LLMBadRequestError", "Failed to tokenize prompt")
    conversation, create = _local_conversation(
        monkeypatch, tmp_path, ConversationExecutionStatus.ERROR, [event]
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:9", "9:u9", "work", work_present=True)

    assert result["disposition"] == "give_up"
    assert result["reason"] == "LLMBadRequestError: Failed to tokenize prompt"
    # Nothing is sent into the dead conversation and no third conversation starts.
    conversation.send_message.assert_not_called()
    create.assert_not_called()
    # The record is marked given up, so a later scan stays silent.
    record = state[_state_key("repo:issue:9")]
    assert record["given_up"] is True
    assert record["recreated"] is True


def test_an_already_given_up_delivery_stays_silent(monkeypatch, tmp_path):
    """The terminal disposition is spoken once: a further scan of the same
    delivery sends nothing, starts nothing, and posts no second give-up."""
    state = {}
    _fake_kv(monkeypatch, state)
    fresh_id = "33333333-3333-4333-8333-333333333333"
    _subject_state(
        state,
        "repo:issue:9",
        "9:u9",
        conversation_id=fresh_id,
        recreated=True,
        given_up=True,
    )
    event = _error_event("LLMBadRequestError", "Failed to tokenize prompt")
    conversation, create = _local_conversation(
        monkeypatch, tmp_path, ConversationExecutionStatus.ERROR, [event]
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:9", "9:u9", "work", work_present=True)

    assert result["disposition"] == "deduplicated"
    assert "reason" not in result
    conversation.send_message.assert_not_called()
    create.assert_not_called()


def test_a_new_delivery_restarts_over_a_given_up_subject(monkeypatch, tmp_path):
    """The markers are scoped to one delivery: a new delivery (a re-applied
    label, a new head) resets the give-up and gets one clean restart again."""
    state = {}
    _fake_kv(monkeypatch, state)
    fresh_id = "33333333-3333-4333-8333-333333333333"
    _subject_state(
        state,
        "repo:issue:9",
        "9:u9",
        conversation_id=fresh_id,
        recreated=True,
        given_up=True,
    )
    event = _error_event("LLMBadRequestError", "Failed to tokenize prompt")
    conversation, create = _local_conversation(
        monkeypatch, tmp_path, ConversationExecutionStatus.ERROR, [event]
    )

    with _dispatcher(monkeypatch) as dispatcher:
        # A new delivery key for the same subject (a changed head / re-trigger).
        result = dispatcher.deliver("repo:issue:9", "9:u9-again", "work", work_present=True)

    assert result["disposition"] == "recreated"
    assert create.call_count == 1
    conversation.send_message.assert_not_called()
    # The give-up marker is reset by the new delivery.
    assert state[_state_key("repo:issue:9")].get("given_up") is not True


def test_errored_conversation_retries_its_delivery(monkeypatch):
    """A matched delivery whose conversation died is retried, not deduplicated.

    The delivery string never changes for a stable subject, so treating ERROR as
    "deduplicated" would strand that subject forever with its work unfinished.
    """
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    conversation = _errored_local_conversation(monkeypatch)

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "head-1", "old")

    assert result["disposition"] == "retried"
    conversation.update_secrets.assert_called_once_with(dispatcher._secrets)
    conversation.send_message.assert_called_once_with("old")
    conversation.run.assert_called_once_with(blocking=False)
    assert state[_state_key("repo:pr:9")]["error_retries"] == 1


def _local_dispatcher(monkeypatch, tmp_path):
    """Mock the Agent Server in a scratch workspace; the dispatcher to use."""
    _dispatcher(monkeypatch)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing",
        request=MagicMock(),
        response=MagicMock(status_code=404),
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "create", MagicMock()
    )
    return agent_conversation.AgentConversationDispatcher


def test_isolated_dispatcher_gives_each_conversation_its_own_directory(
    monkeypatch, tmp_path
):
    """Simultaneous issue conversations never share a working directory.

    The installed dispatcher passed every local conversation the run's
    workspace, so three issues delivered in one scan cloned into the same
    directory, clobbered each other's `.git`, and broke. With isolation on,
    each subject's conversation gets an empty directory of its own below the
    run's workspace.
    """
    state = {}
    _fake_kv(monkeypatch, state)
    Dispatcher = _local_dispatcher(monkeypatch, tmp_path)
    create = agent_conversation.RemoteConversation.create

    with Dispatcher(isolated_workspaces=True) as dispatcher:
        first = dispatcher.deliver("repo:issue:13", "13:u13", "work on 13")
        second = dispatcher.deliver("repo:issue:15", "15:u15", "work on 15")
        third = dispatcher.deliver("repo:issue:17", "17:u17", "work on 17")

    assert [r["disposition"] for r in (first, second, third)] == [
        "created",
        "created",
        "created",
    ]
    [w13, w15, w17] = (
        call.args[1].workspace.working_dir for call in create.call_args_list
    )
    base = str(tmp_path)
    assert w13 == f"{base}/conversations/{first['conversation_id']}"
    assert w15 == f"{base}/conversations/{second['conversation_id']}"
    assert w17 == f"{base}/conversations/{third['conversation_id']}"
    assert len({w13, w15, w17}) == 3
    # None of them is the run's workspace itself.
    assert base not in (w13, w15, w17)


def test_default_dispatcher_still_shares_the_run_workspace(monkeypatch, tmp_path):
    """Opt-in isolation leaves the default behavior for other callers intact."""
    state = {}
    _fake_kv(monkeypatch, state)
    Dispatcher = _local_dispatcher(monkeypatch, tmp_path)
    create = agent_conversation.RemoteConversation.create

    with Dispatcher() as dispatcher:
        result = dispatcher.deliver("repo:issue:13", "13:u13", "work")

    [workspace] = (call.args[1].workspace.working_dir for call in create.call_args_list)
    assert workspace == str(tmp_path)
    assert result["disposition"] == "created"


def test_isolated_resume_returns_to_the_conversations_own_directory(
    monkeypatch, tmp_path
):
    """A resumed issue lands back in the directory its checkout lives in.

    The stable conversation id makes the isolated directory stable across
    scans and restarts. The resumed conversation runs in the working
    directory it was created with, so the revision instruction ("check out
    the existing remote branch") finds the checkout - and no other issue's
    files - in that same directory.
    """
    state = {}
    _fake_kv(monkeypatch, state)
    Dispatcher = _local_dispatcher(monkeypatch, tmp_path)
    create = agent_conversation.RemoteConversation.create

    with Dispatcher(isolated_workspaces=True) as dispatcher:
        created = dispatcher.deliver("repo:issue:13", "13:u13", "work")
    [first_dir] = (
        call.args[1].workspace.working_dir for call in create.call_args_list
    )

    # A later scan finds the conversation: attach succeeds now.
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=MagicMock()),
    )
    with Dispatcher(isolated_workspaces=True) as dispatcher:
        resumed = dispatcher.deliver("repo:issue:13", "13:u15", "resume")

    assert resumed["disposition"] == "resumed"
    assert resumed["conversation_id"] == created["conversation_id"]
    # The directory a resume would attach to is the one the checkout is in:
    # the conversation id is unchanged, so its isolated directory is too.
    assert (
        f"{tmp_path}/conversations/{resumed['conversation_id']}" == first_dir
    )


def test_new_launch_does_not_relocate_a_stored_old_conversation(monkeypatch, tmp_path):
    """Enabling isolation never moves where a stored conversation lives.

    A conversation started by an older bundle records its workspace when it
    is created. The dispatcher only chooses the workspace of the conversation
    it starts; it cannot and must not relocate a conversation that already
    exists, so old conversations keep working in the directory their
    original bundle put them in (for the deployed bundle, the run's workspace).
    """
    state = {}
    _fake_kv(monkeypatch, state)
    Dispatcher = _local_dispatcher(monkeypatch, tmp_path)
    conversation = MagicMock()

    # The stored conversation exists from before isolation was enabled.
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=conversation),
    )
    with Dispatcher(isolated_workspaces=True) as dispatcher:
        result = dispatcher.deliver("repo:issue:13", "13:u13", "work")

    assert result["disposition"] == "resumed"
    # Nothing new was started: the stored conversation is attached, not moved.
    agent_conversation.RemoteConversation.create.assert_not_called()
    record = state[_state_key("repo:issue:13")]
    assert record["conversation_id"] == result["conversation_id"]


def test_errored_conversation_stops_retrying_after_the_bound(monkeypatch):
    """A conversation that keeps failing is not re-run on every scan."""
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
            "error_retries": agent_conversation._MAX_ERROR_RETRIES,
        }
    }
    _fake_kv(monkeypatch, state)
    conversation = _errored_local_conversation(monkeypatch)

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "head-1", "old")

    assert result["disposition"] == "deduplicated"
    conversation.send_message.assert_not_called()
    conversation.run.assert_not_called()


def test_new_delivery_resets_the_error_retry_count(monkeypatch):
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
            "error_retries": agent_conversation._MAX_ERROR_RETRIES,
        }
    }
    _fake_kv(monkeypatch, state)
    conversation = _errored_local_conversation(monkeypatch)

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "head-2", "new")

    assert result["disposition"] == "resumed"
    conversation.send_message.assert_called_once_with("new")
    assert "error_retries" not in state[_state_key("repo:pr:9")]


def test_subjects_use_independent_kv_records(monkeypatch):
    state = {}
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing",
        request=MagicMock(),
        response=MagicMock(status_code=404),
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "create",
        MagicMock(side_effect=[MagicMock(), MagicMock()]),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        dispatcher.deliver("repo:issue:7", "revision-1", "first")
        dispatcher.deliver("repo:issue:8", "revision-1", "second")

    # the per-automation index of created conversations (in-flight cap) is not a subject record
    assert {k for k in state if not k.startswith("agent-conversation-index-")} == {
        _state_key("repo:issue:7"),
        _state_key("repo:issue:8"),
    }


# --- OpenHands Cloud and Enterprise: conversations go through the OpenHands API


class _FakeCloud:
    """The OpenHands API's conversations, as the dispatcher uses them."""

    def __init__(self, conversation=None, agent_profiles=None):
        self.conversation = conversation
        self.profiles = agent_profiles
        self.started = []
        self.sent = []

    def get(self, conversation_id):
        return self.conversation

    def start(self, conversation_id, profile_id, title, prompt):
        self.started.append(
            {"id": str(conversation_id), "profile": str(profile_id), "prompt": prompt}
        )

    def agent_profiles(self):
        if self.profiles is None:
            raise HTTPError("/api/agent-profiles", 403, "forbidden", {}, None)
        return self.profiles

    def send(self, conversation, prompt):
        self.sent.append(prompt)

    def run(self, conversation):
        pass


def _cloud_dispatcher(monkeypatch, cloud):
    monkeypatch.delenv("AGENT_SERVER_URL", raising=False)
    monkeypatch.setenv("SESSION_API_KEY", "session")
    monkeypatch.setenv(
        "AUTOMATION_AGENT_PROFILE_ID", "11111111-1111-4111-8111-111111111111"
    )
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "automation-1"})
    )
    monkeypatch.setattr(agent_conversation, "CloudConversations", lambda: cloud)
    return agent_conversation.AgentConversationDispatcher()


def test_cloud_run_starts_a_new_subject_with_the_selected_profile(monkeypatch):
    # Arrange
    state = {}
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud()

    # Act
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver("repo:pr:7", "revision-1", "review it")

    # Assert
    assert result["disposition"] == "created"
    [started] = cloud.started
    assert started["profile"] == "11111111-1111-4111-8111-111111111111"
    assert state[_state_key("repo:pr:7")]["conversation_id"] == started["id"]


def test_cloud_run_does_not_start_a_second_conversation_while_one_is_starting(
    monkeypatch,
):
    # Arrange - the first delivery's conversation is not listed by the API yet
    state = {}
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud()
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        dispatcher.deliver("repo:pr:7", "revision-1", "review it", head="sha-1")
        recorded = dict(state[_state_key("repo:pr:7")])

        # Act - a new revision arrives before it is
        result = dispatcher.deliver(
            "repo:pr:7", "revision-2", "review again", head="sha-2"
        )

    # Assert - nothing is started, and the record is left for the next trigger
    assert result["disposition"] == "in_progress"
    assert len(cloud.started) == 1
    assert state[_state_key("repo:pr:7")] == recorded


def test_cloud_run_sends_a_new_revision_to_the_subjects_conversation(monkeypatch):
    # Arrange
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "RUNNING", "execution_status": "idle"})

    # Act
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver(
            "repo:pr:7", "revision-2", "review again", head="sha-2"
        )

    # Assert
    assert result["disposition"] == "resumed"
    assert cloud.sent == ["review again"]
    assert cloud.started == []


def test_cloud_run_replaces_a_conversation_whose_sandbox_is_gone(monkeypatch):
    # Arrange
    gone = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": gone,
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "MISSING", "execution_status": None})

    # Act
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver(
            "repo:pr:7", "revision-2", "review again", head="sha-2"
        )

    # Assert - the API does not start an id twice, so the subject gets a new one
    assert result["disposition"] == "created"
    [started] = cloud.started
    assert started["id"] != gone
    assert state[_state_key("repo:pr:7")]["conversation_id"] == started["id"]


def test_cloud_run_retries_a_delivery_whose_conversation_errored(monkeypatch):
    # Arrange
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "RUNNING", "execution_status": "error"})

    # Act
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver("repo:pr:7", "revision-1", "review it", head="sha-1")

    # Assert
    assert result["disposition"] == "retried"
    assert cloud.sent == ["review it"]
    assert cloud.started == []
    assert state[_state_key("repo:pr:7")]["error_retries"] == 1


def test_cloud_run_stops_retrying_an_errored_delivery_after_the_bound(monkeypatch):
    # Arrange
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "revision-1",
            "head": "sha-1",
            "error_retries": agent_conversation._MAX_ERROR_RETRIES,
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "RUNNING", "execution_status": "error"})

    # Act
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver("repo:pr:7", "revision-1", "review it", head="sha-1")

    # Assert
    assert result["disposition"] == "deduplicated"
    assert cloud.sent == []


def test_cloud_prompt_names_the_replacement_conversation(monkeypatch):
    """A prompt that names its conversation names the one actually started."""
    gone = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": gone,
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "MISSING", "execution_status": None})

    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver(
            "repo:pr:7",
            "revision-2",
            lambda conversation_id: f"review as {conversation_id}",
            head="sha-2",
        )

    [started] = cloud.started
    assert started["prompt"] == f"review as {result['conversation_id']}"
    assert result["conversation_id"] != gone


def test_cloud_llm_provenance_reads_the_conversation_and_its_launch_profile(
    monkeypatch,
):
    launched = {
        "agent_profile_id": "11111111-1111-4111-8111-111111111111",
        "revision": 2,
    }
    profile = {
        "id": launched["agent_profile_id"],
        "name": "Code reviewer",
        "revision": 2,
        "llm_profile_ref": "review-sonnet",
    }
    conversation = {
        "llm_model": "anthropic/claude-sonnet-4-5",
        "launched_agent_profile": launched,
    }

    current = _cloud_dispatcher(monkeypatch, _FakeCloud(conversation, [profile]))
    edited = _cloud_dispatcher(
        monkeypatch, _FakeCloud(conversation, [{**profile, "revision": 3}])
    )
    unreadable = _cloud_dispatcher(monkeypatch, _FakeCloud(conversation, None))
    gone = _cloud_dispatcher(monkeypatch, _FakeCloud(None, [profile]))

    assert current.llm_provenance("conversation") == (
        "review-sonnet",
        "anthropic/claude-sonnet-4-5",
    )
    # An agent profile edited since launch, or one that cannot be read, cannot
    # name the LLM profile the conversation started with; its model is known.
    assert edited.llm_provenance("conversation") == (
        "unknown",
        "anthropic/claude-sonnet-4-5",
    )
    assert unreadable.llm_provenance("conversation") == (
        "unknown",
        "anthropic/claude-sonnet-4-5",
    )
    assert gone.llm_provenance("conversation") is None


def test_subject_conversation_is_this_automations_recorded_conversation(monkeypatch):
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": "22222222-2222-4222-8222-222222222222",
        }
    }
    _fake_kv(monkeypatch, state)
    dispatcher = _dispatcher(monkeypatch)

    assert (
        dispatcher.subject_conversation("repo:pr:7")
        == "22222222-2222-4222-8222-222222222222"
    )
    assert dispatcher.subject_conversation("repo:pr:8") is None


@pytest.mark.parametrize("status", [404, 500])
def test_local_llm_provenance_of_a_missing_conversation(monkeypatch, status):
    def urlopen(request, timeout):
        assert request.full_url.endswith("/api/conversations/conversation")
        assert request.get_header("X-session-api-key") == "session"
        raise HTTPError(request.full_url, status, "error", {}, None)

    monkeypatch.setattr(agent_conversation, "urlopen", urlopen)
    dispatcher = _dispatcher(monkeypatch)

    if status == 404:
        # A deleted conversation names no LLM, so nothing is attributed to it.
        assert dispatcher.llm_provenance("conversation") is None
    else:
        with pytest.raises(HTTPError):
            dispatcher.llm_provenance("conversation")


def test_cloud_error_retry_renders_the_prompt_for_its_conversation(monkeypatch):
    """A retried delivery still names the conversation it is sent to."""
    current = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": current,
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "RUNNING", "execution_status": "error"})

    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver(
            "repo:pr:7",
            "revision-1",
            lambda conversation_id: f"review as {conversation_id}",
            head="sha-1",
        )

    assert result["disposition"] == "retried"
    assert cloud.sent == [f"review as {current}"]


def test_stuck_conversation_retries_its_delivery_with_a_note(monkeypatch):
    """A stuck conversation (the SDK loop detector fired) is resumed, not stranded."""
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    conversation = _errored_local_conversation(monkeypatch)
    conversation.state.execution_status = ConversationExecutionStatus.STUCK

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "head-1", "old")

    assert result["disposition"] == "retried"
    (sent,) = conversation.send_message.call_args.args
    assert sent == agent_conversation._STUCK_NOTE + "old"
    conversation.run.assert_called_once_with(blocking=False)
    assert state[_state_key("repo:pr:9")]["error_retries"] == 1


def test_stuck_conversation_stops_retrying_after_the_bound(monkeypatch):
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
            "error_retries": agent_conversation._MAX_ERROR_RETRIES,
        }
    }
    _fake_kv(monkeypatch, state)
    conversation = _errored_local_conversation(monkeypatch)
    conversation.state.execution_status = ConversationExecutionStatus.STUCK

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "head-1", "old")

    assert result["disposition"] == "deduplicated"
    conversation.send_message.assert_not_called()


def test_cloud_run_retries_a_delivery_whose_conversation_is_stuck(monkeypatch):
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "RUNNING", "execution_status": "stuck"})

    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver("repo:pr:7", "revision-1", "review it", head="sha-1")

    assert result["disposition"] == "retried"
    assert cloud.sent == [agent_conversation._STUCK_NOTE + "review it"]
    assert state[_state_key("repo:pr:7")]["error_retries"] == 1


def _capped_dispatcher(monkeypatch, tmp_path, state, statuses):
    """A local dispatcher whose indexed conversations report `statuses` from the Agent Server."""
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", MagicMock(return_value=workspace))
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing", request=MagicMock(), response=MagicMock(status_code=404)
    )
    monkeypatch.setattr(agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing))
    create = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)

    def server_get(self, path):
        cid = path.rsplit("/", 1)[1]
        if cid not in statuses:
            raise HTTPError(path, 404, "missing", {}, None)
        return {"execution_status": statuses[cid]}

    monkeypatch.setattr(agent_conversation.AgentConversationDispatcher, "_agent_server_get", server_get)
    return create


def test_in_flight_cap_defers_a_new_subject_and_records_nothing(monkeypatch, tmp_path):
    monkeypatch.setenv("MAX_IN_FLIGHT", "1")
    state = {"agent-conversation-index-automation-1": {"conversations": ["c-running"]}}
    create = _capped_dispatcher(monkeypatch, tmp_path, state, {"c-running": "running"})

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:9", "revision-1", "work")

    assert result["disposition"] == "deferred"
    create.assert_not_called()
    assert _state_key("repo:issue:9") not in state  # the same trigger is seen again next tick


def test_in_flight_cap_counts_only_running_and_prunes_gone_conversations(monkeypatch, tmp_path):
    monkeypatch.setenv("MAX_IN_FLIGHT", "1")
    state = {"agent-conversation-index-automation-1": {"conversations": ["c-done", "c-gone"]}}
    create = _capped_dispatcher(monkeypatch, tmp_path, state, {"c-done": "finished"})

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:9", "revision-1", "work")

    assert result["disposition"] == "created"
    create.assert_called_once()
    index = state["agent-conversation-index-automation-1"]["conversations"]
    assert "c-gone" not in index and "c-done" in index and result["conversation_id"] in index


def test_in_flight_cap_from_config_json_and_absent_means_no_cap(monkeypatch, tmp_path):
    monkeypatch.delenv("MAX_IN_FLIGHT", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.json").write_text(json.dumps({"max_in_flight": 2}))
    assert agent_conversation._max_in_flight() == 2
    (tmp_path / "config.json").write_text(json.dumps({"repos": ["o/r"]}))
    assert agent_conversation._max_in_flight() is None
    (tmp_path / "config.json").unlink()
    assert agent_conversation._max_in_flight() is None


def test_known_subject_is_never_deferred_by_the_cap(monkeypatch, tmp_path):
    """A resume for a subject with a KV record reuses its conversation; the cap applies to new ones only."""
    monkeypatch.setenv("MAX_IN_FLIGHT", "1")
    conversation_id = str(uuid5(NAMESPACE_URL, "automation-1:repo:issue:3"))
    state = {
        _state_key("repo:issue:3"): {"subject": "repo:issue:3", "conversation_id": conversation_id,
                                     "delivery": "old", "head": ""},
        "agent-conversation-index-automation-1": {"conversations": ["c-running"]},
    }
    _capped_dispatcher(monkeypatch, tmp_path, state, {"c-running": "running"})
    existing = MagicMock()
    existing.state.execution_status = ConversationExecutionStatus.IDLE
    monkeypatch.setattr(agent_conversation.RemoteConversation, "attach", MagicMock(return_value=existing))

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:3", "new-revision", "work")

    assert result["disposition"] == "resumed"
    existing.send_message.assert_called_once()
