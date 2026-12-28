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


def _dispatcher(
    monkeypatch, *, profile_switch_retries=False, isolated_workspaces=False
):
    monkeypatch.setenv("AGENT_SERVER_URL", "http://agent")
    monkeypatch.setenv("SESSION_API_KEY", "session")
    monkeypatch.setenv(
        "AUTOMATION_AGENT_PROFILE_ID", "11111111-1111-4111-8111-111111111111"
    )
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "automation-1"})
    )
    dispatcher = agent_conversation.AgentConversationDispatcher(
        profile_switch_retries=profile_switch_retries,
        isolated_workspaces=isolated_workspaces,
    )
    original_get = dispatcher._agent_server_get

    def agent_server_get(path):
        if path.startswith("/api/conversations/"):
            conversation_id = path.split("/api/conversations/", 1)[1].split("/", 1)[0]
            try:
                UUID(conversation_id)
            except ValueError:
                pass
            else:
                return {}
        return original_get(path)

    dispatcher._agent_server_get = agent_server_get
    return dispatcher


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


def _fake_review_lease(monkeypatch):
    lease = MagicMock()
    coordination = MagicMock()
    coordination.claim.return_value = lease
    monkeypatch.setattr(
        agent_conversation, "ReviewCoordination", lambda *args, **kwargs: coordination
    )
    return coordination, lease


def test_developer_recovery_uses_automation_kv_credentials(monkeypatch):
    monkeypatch.setenv("AUTOMATION_API_URL", "https://automation.invalid")
    monkeypatch.setenv("AUTOMATION_KV_TOKEN", "automation-kv-token")
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD",
        '{"automation_id":"22222222-2222-4222-8222-222222222222"}',
    )
    monkeypatch.delenv("REVIEW_COORDINATION_AUTOMATION_ID", raising=False)
    monkeypatch.delenv("REVIEW_COORDINATION_API_KEY", raising=False)

    store = agent_conversation.ReviewCoordination(automation_fallback=True)

    assert store.query == "automation_id=22222222-2222-4222-8222-222222222222"
    assert store.headers["Authorization"] == "Bearer automation-kv-token"
    assert "X-Session-API-Key" not in store.headers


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
    text = request.initial_message.content[0].text
    assert text.startswith("work")
    assert text.count(agent_conversation.FORGEJO_HOST_SKILLS_NOTE) == 1
    assert result["disposition"] == "created"
    # The creation hands back a live handle; it is closed so its started
    # callback client does not leak.
    conversation.close.assert_called_once_with()
    record = state[_state_key("repo:issue:7")]
    assert record == {
        "subject": "repo:issue:7",
        "conversation_id": result["conversation_id"],
        "delivery": "revision-1",
        "agent_profile_id": "11111111-1111-4111-8111-111111111111",
        # A caller with no revision identity records an empty head, which keeps
        # the dedupe keyed on `delivery` alone.
        "head": "",
    }


def test_unresolved_acp_delivery_switches_to_a_fresh_profile_session(
    monkeypatch, tmp_path
):
    old_id = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": old_id,
            "delivery": "head-1",
            "head": "head-1",
            "agent_profile_id": "00000000-0000-4000-8000-000000000001",
        }
    }
    _fake_kv(monkeypatch, state)
    coordination, lease = _fake_review_lease(monkeypatch)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace)
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing", request=MagicMock(), response=MagicMock(status_code=404)
    )
    attach = MagicMock(side_effect=missing)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "attach", attach)
    created = MagicMock()
    create = MagicMock(return_value=created)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)
    new_profile = "11111111-1111-4111-8111-111111111111"
    monkeypatch.setenv("AUTOMATION_AGENT_PROFILE_ID", new_profile)

    def conversation_state(path):
        current = path.rsplit("/", 1)[-1] != old_id
        return {
            "agent": {"kind": "ACPAgent"},
            "launched_agent_profile": {
                "agent_profile_id": new_profile if current else "00000000-0000-4000-8000-000000000001",
                "revision": 2 if current else 1,
            },
            "execution_status": "running" if current else "error",
        }

    with _dispatcher(monkeypatch, profile_switch_retries=True) as dispatcher:
        dispatcher._agent_server_get = conversation_state
        result = dispatcher.deliver(
            "repo:pr:9", "head-1", "review", head="head-1",
            verdict_receipt=lambda _head: False,
        )
        running = MagicMock()
        running.state.execution_status = ConversationExecutionStatus.RUNNING
        attach.side_effect = None
        attach.return_value = running
        dispatcher.review_snapshot = lambda _conversation_id: ("running", "")
        duplicate = dispatcher.deliver(
            "repo:pr:9", "head-1", "review", head="head-1",
            verdict_receipt=lambda _head: False,
        )

    assert result["disposition"] == "created"
    assert result["conversation_id"] != old_id
    assert duplicate == {
        "disposition": "in_progress",
        "conversation_id": result["conversation_id"],
    }
    assert [call.args[1] for call in attach.call_args_list] == [
        UUID(result["conversation_id"]), UUID(result["conversation_id"])
    ]
    request = create.call_args.args[1]
    assert request.agent_profile_id == UUID(new_profile)
    assert state[_state_key("repo:pr:9")]["conversation_id"] == result["conversation_id"]
    assert state[_state_key("repo:pr:9")]["agent_profile_id"] == new_profile
    coordination.claim.assert_called_once_with("repo:pr:9")
    lease.release.assert_called_once_with()


def test_acp_profile_switch_saves_replacement_route_before_launch(
    monkeypatch, tmp_path
):
    old_id = "22222222-2222-4222-8222-222222222222"
    key = _state_key("repo:pr:9")
    state = {
        key: {
            "subject": "repo:pr:9",
            "conversation_id": old_id,
            "delivery": "head-1",
            "head": "head-1",
            "agent_profile_id": "00000000-0000-4000-8000-000000000001",
        }
    }
    original_record = state[key].copy()
    fail_route_write = True

    def request(state_key, method, value=None):
        nonlocal fail_route_write
        if state_key == key and method == "PUT" and fail_route_write:
            fail_route_write = False
            raise RuntimeError("route write outcome is uncertain")
        if method == "GET":
            return state.get(state_key)
        state[state_key] = value
        return {"key": state_key, "value": value}

    monkeypatch.setattr(agent_conversation, "_kv_request", request)
    _fake_review_lease(monkeypatch)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace)
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing", request=MagicMock(), response=MagicMock(status_code=404)
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    create = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)
    new_profile = "11111111-1111-4111-8111-111111111111"
    monkeypatch.setenv("AUTOMATION_AGENT_PROFILE_ID", new_profile)

    def conversation_state(path):
        if path.endswith(old_id):
            return {
                "agent": {"kind": "ACPAgent"},
                "launched_agent_profile": {
                    "agent_profile_id": original_record["agent_profile_id"],
                    "revision": 1,
                },
                "execution_status": "error",
            }
        return {
            "agent": {"kind": "ACPAgent"},
            "launched_agent_profile": {
                "agent_profile_id": new_profile,
                "revision": 2,
            },
            "execution_status": "running",
        }

    with _dispatcher(monkeypatch, profile_switch_retries=True) as dispatcher:
        dispatcher._agent_server_get = conversation_state
        with pytest.raises(RuntimeError, match="outcome is uncertain"):
            dispatcher.deliver(
                "repo:pr:9", "head-1", "review", head="head-1",
                verdict_receipt=lambda _head: False,
            )

        assert state[key] == original_record
        create.assert_not_called()

        result = dispatcher.deliver(
            "repo:pr:9", "head-1", "review", head="head-1",
            verdict_receipt=lambda _head: False,
        )

    assert result["disposition"] == "created"
    assert state[key]["conversation_id"] == result["conversation_id"]
    assert state[key]["agent_profile_id"] == new_profile
    create.assert_called_once()


@pytest.mark.parametrize(
    ("status", "receipt", "disposition"),
    [("running", False, "in_progress"), ("error", True, "deduplicated")],
)
def test_acp_profile_switch_waits_for_active_session_and_honors_verdict(
    monkeypatch, status, receipt, disposition
):
    old_id = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": old_id,
            "delivery": "head-1",
            "head": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    _fake_review_lease(monkeypatch)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    dispatcher = _dispatcher(monkeypatch, profile_switch_retries=True)
    dispatcher._workspace = MagicMock()
    dispatcher._agent_server_get = lambda path: {
        "agent": {"kind": "ACPAgent"},
        "launched_agent_profile": {
            "agent_profile_id": "00000000-0000-4000-8000-000000000001"
        },
        "execution_status": status,
    }
    result = dispatcher.deliver(
        "repo:pr:9", "head-1", "review", head="head-1",
        verdict_receipt=lambda _head: receipt,
    )

    assert result == {"disposition": disposition, "conversation_id": old_id}
    assert state[_state_key("repo:pr:9")]["conversation_id"] == old_id


def test_same_acp_profile_id_with_a_new_revision_is_a_client_switch(monkeypatch):
    dispatcher = _dispatcher(monkeypatch, profile_switch_retries=True)
    dispatcher._agent_server_get = lambda path: (
        {
            "agent": {"kind": "ACPAgent"},
            "launched_agent_profile": {
                "agent_profile_id": "11111111-1111-4111-8111-111111111111",
                "revision": 4,
            },
            "execution_status": "error",
        }
        if path.endswith("/22222222-2222-4222-8222-222222222222")
        else {
            "profiles": [
                {
                    "id": "11111111-1111-4111-8111-111111111111",
                    "revision": 5,
                }
            ]
        }
    )

    changed, status = dispatcher._local_acp_profile_changed(
        {"conversation_id": "22222222-2222-4222-8222-222222222222"}
    )

    assert changed is True
    assert status == "error"


def test_acp_profile_switch_does_not_start_while_another_scan_holds_the_lease(
    monkeypatch,
):
    old_id = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": old_id,
            "delivery": "head-1",
            "head": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    coordination, _ = _fake_review_lease(monkeypatch)
    coordination.claim.return_value = None
    dispatcher = _dispatcher(monkeypatch, profile_switch_retries=True)
    dispatcher._agent_server_get = lambda _path: {
        "agent": {"kind": "ACPAgent"},
        "launched_agent_profile": {
            "agent_profile_id": "00000000-0000-4000-8000-000000000001"
        },
        "execution_status": "error",
    }

    result = dispatcher.deliver(
        "repo:pr:9", "head-1", "review", head="head-1",
        verdict_receipt=lambda _head: False,
    )

    assert result == {"disposition": "in_progress", "conversation_id": old_id}
    assert state[_state_key("repo:pr:9")]["conversation_id"] == old_id


def test_acp_profile_switch_lease_uses_automation_kv_without_shared_coordination(
    monkeypatch,
):
    """A reviewer run as one scheduled automation has no shared coordination
    namespace; a profile switch takes the replacement lease in the run's own KV
    namespace instead of failing the scan (production, 2026-12-28)."""
    monkeypatch.setenv("AUTOMATION_API_URL", "https://automation.invalid")
    monkeypatch.setenv("AUTOMATION_KV_TOKEN", "automation-kv-token")
    monkeypatch.delenv("REVIEW_COORDINATION_AUTOMATION_ID", raising=False)
    monkeypatch.delenv("REVIEW_COORDINATION_API_KEY", raising=False)
    old_id = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": old_id,
            "delivery": "head-1",
            "head": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    stores = []

    def claim(store, subject, *, existing_only=False):
        stores.append(store)
        return None  # another scan holds it: the session is left for a later scan

    monkeypatch.setattr(agent_conversation.ReviewCoordination, "claim", claim)
    dispatcher = _dispatcher(monkeypatch, profile_switch_retries=True)
    # The run's own automation id, as the automation service sets it (after the
    # helper, which sets a placeholder).
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD",
        '{"automation_id":"33333333-3333-4333-8333-333333333333"}',
    )
    dispatcher._agent_server_get = lambda _path: {
        "agent": {"kind": "ACPAgent"},
        "launched_agent_profile": {
            "agent_profile_id": "00000000-0000-4000-8000-000000000001"
        },
        "execution_status": "error",
    }

    result = dispatcher.deliver(
        "repo:pr:9", "head-1", "review", head="head-1",
        verdict_receipt=lambda _head: False,
    )

    assert result == {"disposition": "in_progress", "conversation_id": old_id}
    assert len(stores) == 1
    assert stores[0].query == "automation_id=33333333-3333-4333-8333-333333333333"
    assert stores[0].headers["Authorization"] == "Bearer automation-kv-token"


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
    # The first message carries the Forgejo host-skills note, once (runbook B5).
    text = request.initial_message.content[0].text
    assert text.startswith("review")
    assert text.count(agent_conversation.FORGEJO_HOST_SKILLS_NOTE) == 1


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


def _verdictless_local(monkeypatch, status, snapshot):
    """A local dispatcher whose recorded conversation reads back `snapshot`.

    `status` is the conversation's execution status; `snapshot` is what
    `review_snapshot` returns for it - the published verdict check of issue #14.
    """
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
    dispatcher = _dispatcher(monkeypatch)
    monkeypatch.setattr(dispatcher, "review_snapshot", lambda conversation_id: snapshot)
    return dispatcher, conversation


def test_verdictless_finished_conversation_is_resumed_not_deduplicated(monkeypatch):
    """Issue #14: a same-delivery scan must not strand a verdictless head.

    The review conversation finished because its head was superseded mid-review,
    so it published nothing. A later scan whose delivery key matches the record
    would report `deduplicated` and leave the head without a review forever. It
    must resume the conversation on the current revision instead, leading with
    the note that the previous attempt ended without a verdict.
    """
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "scan:repo:pr:9:head-2",
            "head": "head-2",
        }
    }
    _fake_kv(monkeypatch, state)
    dispatcher, conversation = _verdictless_local(
        monkeypatch,
        ConversationExecutionStatus.FINISHED,
        ("finished", "head moved; no review posted"),
    )

    with dispatcher:
        result = dispatcher.deliver(
            "repo:pr:9", "scan:repo:pr:9:head-2", "review head-2", head="head-2",
            verdict_receipt=lambda recorded_head: False,
        )

    assert result["disposition"] == "resumed"
    conversation.send_message.assert_called_once()
    message = conversation.send_message.call_args.args[0]
    assert "ended without a verdict" in message
    assert "head-2" in message
    conversation.run.assert_called_once_with(blocking=False)


def test_published_verdict_still_suppresses_a_repeat_review(monkeypatch):
    """A finished conversation that published its verdict keeps deduplicating.

    The completion signal is unchanged: once the verdict is out, a repeat scan
    of the same head reports `deduplicated` and starts no second review.
    """
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "scan:repo:pr:9:head-2",
            "head": "head-2",
        }
    }
    _fake_kv(monkeypatch, state)
    dispatcher, conversation = _verdictless_local(
        monkeypatch,
        ConversationExecutionStatus.FINISHED,
        ("finished", "review submitted"),
    )

    with dispatcher:
        result = dispatcher.deliver(
            "repo:pr:9", "scan:repo:pr:9:head-2", "review head-2", head="head-2",
            verdict_receipt=lambda recorded_head: recorded_head == "head-2",
        )

    assert result["disposition"] == "deduplicated"
    conversation.send_message.assert_not_called()
    conversation.run.assert_not_called()


def test_unavailable_github_review_receipt_keeps_existing_dedupe(monkeypatch):
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "scan:repo:pr:9:head-2",
            "head": "head-2",
        }
    }
    _fake_kv(monkeypatch, state)
    dispatcher, conversation = _verdictless_local(
        monkeypatch,
        ConversationExecutionStatus.FINISHED,
        ("finished", "head moved; no review posted"),
    )

    with dispatcher:
        result = dispatcher.deliver(
            "repo:pr:9", "scan:repo:pr:9:head-2", "review head-2", head="head-2",
            verdict_receipt=lambda recorded_head: None,
        )

    assert result["disposition"] == "deduplicated"
    conversation.send_message.assert_not_called()


@pytest.mark.parametrize(
    "status",
    [ConversationExecutionStatus.IDLE, ConversationExecutionStatus.PAUSED],
)
def test_missing_receipt_does_not_treat_idle_conversation_as_verdictless(
    monkeypatch, status
):
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "scan:repo:pr:9:head-2",
            "head": "head-2",
        }
    }
    _fake_kv(monkeypatch, state)
    dispatcher, conversation = _verdictless_local(
        monkeypatch, status, (status.value.lower(), "")
    )

    with dispatcher:
        result = dispatcher.deliver(
            "repo:pr:9", "scan:repo:pr:9:head-2", "review head-2", head="head-2",
            verdict_receipt=lambda recorded_head: False,
        )

    assert result["disposition"] == "resumed"
    conversation.send_message.assert_not_called()
    conversation.run.assert_called_once_with(blocking=False)


def test_running_conversation_is_not_resumed_as_verdictless(monkeypatch):
    """A conversation still running is in progress, never a verdictless resume.

    The verdict check only concludes on a finished conversation; a running one
    is already working on this revision, so the scan reports it in progress.
    """
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "scan:repo:pr:9:head-2",
            "head": "head-2",
        }
    }
    _fake_kv(monkeypatch, state)
    dispatcher, conversation = _verdictless_local(
        monkeypatch,
        ConversationExecutionStatus.RUNNING,
        ("running", ""),
    )

    with dispatcher:
        result = dispatcher.deliver(
            "repo:pr:9", "scan:repo:pr:9:head-2", "review head-2", head="head-2"
        )

    assert result["disposition"] == "in_progress"
    conversation.send_message.assert_not_called()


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
        "agent_profile_id": "11111111-1111-4111-8111-111111111111",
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
    # The recreation's handle is closed too: creation leaves a live SDK
    # handle whose started callback client would otherwise leak.
    created = create.return_value
    created.close.assert_called_once_with()
    # The record carries the new id, and the subject maps to it from then on.
    record = state[_state_key("repo:issue:9")]
    assert record["conversation_id"] == str(new_id)
    assert record["recreated"] is True
    assert dispatcher.subject_conversation("repo:issue:9") == str(new_id)


def test_recreation_launches_under_the_configured_limit(monkeypatch, tmp_path):
    """A recreation forwards the delivery's `max_iterations`: the prompt names
    the station's budget, so the fresh conversation must run under the same
    limit the dead one did, not the Agent Server default."""
    state = {}
    _fake_kv(monkeypatch, state)
    _subject_state(state, "repo:issue:9", "9:u9")
    dead = _error_event("MaxIterationsReached", "ran out of budget")
    conversation, create = _local_conversation(
        monkeypatch, tmp_path, ConversationExecutionStatus.ERROR, [dead]
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver(
            "repo:issue:9",
            "9:u9",
            agent_conversation.budget_prompt_note(20) + "work",
            max_iterations=20,
            work_present=True,
        )

    assert result["disposition"] == "recreated"
    # The poisoned conversation is left alone, and the fresh one is started
    # under the delivery's limit, not the server default.
    conversation.send_message.assert_not_called()
    assert create.call_count == 1
    request = create.call_args.args[1]
    assert request.max_iterations == 20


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


def test_give_up_is_confirmed_before_it_is_made_permanent(monkeypatch, tmp_path):
    """The terminal marker is written only after the caller's confirmation
    runs, with the dead end's reason in hand, so a permanent failure cannot
    go silent before it was spoken."""
    state = {}
    _fake_kv(monkeypatch, state)
    fresh_id = "33333333-3333-4333-8333-333333333333"
    _subject_state(
        state, "repo:issue:9", "9:u9", conversation_id=fresh_id, recreated=True
    )
    event = _error_event("LLMBadRequestError", "Failed to tokenize prompt")
    conversation, _ = _local_conversation(
        monkeypatch, tmp_path, ConversationExecutionStatus.ERROR, [event]
    )
    seen = []
    marker_at_confirm = []

    def confirm(ending):
        seen.append(ending)
        marker_at_confirm.append(
            state[_state_key("repo:issue:9")].get("given_up")
        )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver(
            "repo:issue:9", "9:u9", "work", work_present=True, confirm_give_up=confirm
        )

    assert result["disposition"] == "give_up"
    # The confirmation ran with the ending, before the marker existed.
    assert seen == ["LLMBadRequestError: Failed to tokenize prompt"]
    assert marker_at_confirm == [None]
    # Only after it returned was the delivery made permanently silent.
    assert state[_state_key("repo:issue:9")]["given_up"] is True


def test_a_failed_give_up_confirmation_leaves_the_delivery_reselectable(
    monkeypatch, tmp_path
):
    """A permanent failure must speak: if the caller could not confirm the
    give-up notice, the marker is not written, so a later scan still selects
    the delivery and speaks the failure again."""
    state = {}
    _fake_kv(monkeypatch, state)
    fresh_id = "33333333-3333-4333-8333-333333333333"
    _subject_state(
        state, "repo:issue:9", "9:u9", conversation_id=fresh_id, recreated=True
    )
    event = _error_event("LLMBadRequestError", "Failed to tokenize prompt")
    conversation, _ = _local_conversation(
        monkeypatch, tmp_path, ConversationExecutionStatus.ERROR, [event]
    )

    def confirm(ending):
        raise RuntimeError("issue unavailable")

    with _dispatcher(monkeypatch) as dispatcher:
        with pytest.raises(RuntimeError, match="issue unavailable"):
            dispatcher.deliver(
                "repo:issue:9", "9:u9", "work", work_present=True, confirm_give_up=confirm
            )

    # Nothing is sent and no conversation starts...
    conversation.send_message.assert_not_called()
    # ...and the delivery is not marked given up: the next scan retries the
    # confirmation instead of staying silent forever.
    assert state[_state_key("repo:issue:9")].get("given_up") is not True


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
    # The terminal delivery reports itself as given up: the caller's cleanup
    # (removing the trigger label) may still be outstanding, and a later scan
    # of the same delivery stays silent, so the caller needs this flag to know
    # to retry it without re-speaking or restarting work.
    assert result["given_up"] is True
    conversation.send_message.assert_not_called()
    create.assert_not_called()


def test_a_deduplicated_non_given_up_delivery_carries_no_flag(monkeypatch, tmp_path):
    """The `given_up` flag is only on a terminal dedup: an ordinary matched
    delivery keeps its plain result shape."""
    state = {}
    _fake_kv(monkeypatch, state)
    _subject_state(state, "repo:issue:9", "9:u9")
    conversation, create = _local_conversation(
        monkeypatch, tmp_path, ConversationExecutionStatus.FINISHED
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:9", "9:u9", "work")

    assert result["disposition"] == "deduplicated"
    assert "given_up" not in result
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
    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher,
        "_agent_server_get",
        lambda _self, _path: {},
    )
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


def test_missing_saved_checkout_starts_one_isolated_replacement(
    monkeypatch, tmp_path
):
    old_id = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:issue:13"): {
            "subject": "repo:issue:13",
            "conversation_id": old_id,
            "delivery": "head-1",
            "head": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    coordination, lease = _fake_review_lease(monkeypatch)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    workspace.execute_command.return_value.exit_code = 1
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace)
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing", request=MagicMock(), response=MagicMock(status_code=404)
    )
    attach = MagicMock(side_effect=missing)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "attach", attach)
    created = MagicMock()
    create = MagicMock(return_value=created)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)
    guard = MagicMock(return_value=None)
    blocker = MagicMock()

    with _dispatcher(monkeypatch, isolated_workspaces=True) as dispatcher:
        dispatcher._agent_server_get = lambda _path: {"execution_status": "finished"}
        result = dispatcher.deliver(
            "repo:issue:13",
            "head-2",
            "revise current head",
            head="head-2",
            checkout_guard=guard,
            checkout_blocker=blocker,
        )
        running = MagicMock()
        running.state.execution_status = ConversationExecutionStatus.RUNNING
        attach.side_effect = None
        attach.return_value = running
        duplicate = dispatcher.deliver(
            "repo:issue:13",
            "head-2",
            "revise current head",
            head="head-2",
            checkout_guard=guard,
            checkout_blocker=blocker,
        )

    assert result["disposition"] == "created"
    assert result["conversation_id"] != old_id
    assert duplicate == {
        "disposition": "in_progress",
        "conversation_id": result["conversation_id"],
    }
    assert state[_state_key("repo:issue:13")]["conversation_id"] == result["conversation_id"]
    assert state[_state_key("repo:issue:13")]["delivery"] == "head-2"
    assert create.call_args.args[1].conversation_id == UUID(result["conversation_id"])
    assert create.call_args.args[1].workspace.working_dir == (
        f"{tmp_path}/conversations/{result['conversation_id']}"
    )
    assert workspace.execute_command.call_count == 2
    guard.assert_called_once_with()
    blocker.assert_not_called()
    coordination.claim.assert_called_once_with("repo:issue:13")
    lease.release.assert_called_once_with()
    # The old route is retained by its conversation ID on the server; only the
    # subject's active mapping changes to the replacement.
    assert [call.args[1] for call in attach.call_args_list] == [
        UUID(result["conversation_id"]),
        UUID(result["conversation_id"]),
    ]


def test_intact_saved_checkout_keeps_ordinary_resume_path(monkeypatch, tmp_path):
    old_id = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:issue:13"): {
            "subject": "repo:issue:13",
            "conversation_id": old_id,
            "delivery": "head-1",
            "head": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    workspace.execute_command.return_value.exit_code = 0
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace)
    conversation = MagicMock()
    conversation.state.execution_status = ConversationExecutionStatus.IDLE
    attach = MagicMock(return_value=conversation)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "attach", attach)
    create = MagicMock()
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)
    guard = MagicMock()
    coordination = MagicMock(side_effect=AssertionError("coordination is recovery-only"))
    monkeypatch.setattr(agent_conversation, "ReviewCoordination", coordination)

    with _dispatcher(monkeypatch, isolated_workspaces=True) as dispatcher:
        dispatcher._agent_server_get = lambda _path: {"execution_status": "finished"}
        dispatcher.review_snapshot = lambda _conversation_id: ("finished", "")
        result = dispatcher.deliver(
            "repo:issue:13",
            "head-2",
            "revise current head",
            head="head-2",
            verdict_receipt=lambda _head: False,
            checkout_guard=guard,
        )

    assert result == {"disposition": "resumed", "conversation_id": old_id}
    assert attach.call_args.args[1] == UUID(old_id)
    create.assert_not_called()
    assert conversation.send_message.called
    assert conversation.run.called
    guard.assert_not_called()
    coordination.assert_not_called()


def test_intact_checkout_under_earlier_run_workspace_is_checked_where_saved(monkeypatch, tmp_path):
    old_id = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:issue:13"): {
            "subject": "repo:issue:13",
            "conversation_id": old_id,
            "delivery": "head-1",
            "head": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    workspace.execute_command.return_value.exit_code = 0
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace)
    conversation = MagicMock()
    conversation.state.execution_status = ConversationExecutionStatus.IDLE
    attach = MagicMock(return_value=conversation)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "attach", attach)
    create = MagicMock()
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)
    guard = MagicMock()
    coordination = MagicMock(side_effect=AssertionError("coordination is recovery-only"))
    monkeypatch.setattr(agent_conversation, "ReviewCoordination", coordination)

    with _dispatcher(monkeypatch, isolated_workspaces=True) as dispatcher:
        saved_dir = "/earlier-run/conversations/" + old_id
        dispatcher._agent_server_get = lambda _path: {
            "execution_status": "finished",
            "workspace": {"working_dir": saved_dir},
        }
        dispatcher.review_snapshot = lambda _conversation_id: ("finished", "")
        result = dispatcher.deliver(
            "repo:issue:13",
            "head-2",
            "revise current head",
            head="head-2",
            verdict_receipt=lambda _head: False,
            checkout_guard=guard,
        )

    # Each scan runs in its own automation workspace; the checkout test must
    # follow the directory the saved conversation recorded, not this run's base.
    checked = workspace.execute_command.call_args.args[0]
    assert f"/earlier-run/conversations/{old_id}/repo/.git" in checked
    assert str(tmp_path) not in checked
    assert result == {"disposition": "resumed", "conversation_id": old_id}
    assert attach.call_args.args[1] == UUID(old_id)
    create.assert_not_called()
    assert conversation.send_message.called
    assert conversation.run.called
    guard.assert_not_called()
    coordination.assert_not_called()


def test_missing_checkout_without_coordination_reports_blocker_once(monkeypatch, tmp_path):
    old_id = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:issue:13"): {
            "subject": "repo:issue:13",
            "conversation_id": old_id,
            "delivery": "head-1",
            "head": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.execute_command.return_value.exit_code = 1
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace)
    coordination = MagicMock(side_effect=RuntimeError("shared coordination credentials are missing"))
    monkeypatch.setattr(agent_conversation, "ReviewCoordination", coordination)
    blocker = MagicMock()

    with _dispatcher(monkeypatch, isolated_workspaces=True) as dispatcher:
        dispatcher._agent_server_get = lambda _path: {"execution_status": "finished"}
        first = dispatcher.deliver(
            "repo:issue:13", "head-2", "revise", head="head-2",
            checkout_guard=MagicMock(), checkout_blocker=blocker,
        )
        second = dispatcher.deliver(
            "repo:issue:13", "head-2", "revise", head="head-2",
            checkout_guard=MagicMock(), checkout_blocker=blocker,
        )

    assert first["disposition"] == second["disposition"] == "blocked"
    assert "shared coordination credentials are missing" in first["reason"]
    assert blocker.call_count == 1
    assert state[_state_key("repo:issue:13")]["conversation_id"] == old_id
    assert coordination.call_count == 2


def test_probe_failure_before_the_lease_is_reported_once_under_it(
    monkeypatch, tmp_path
):
    """Overlapping scans that both hit a workspace error post one blocker.

    The probe that runs before the lease reports nothing: it falls through, a
    scan without the lease reports `in_progress`, and the scan holding it
    reports the failure once.
    """
    old_id = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:issue:13"): {
            "subject": "repo:issue:13",
            "conversation_id": old_id,
            "delivery": "head-1",
            "head": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    coordination, lease = _fake_review_lease(monkeypatch)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.execute_command.side_effect = OSError("workspace unreachable")
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace)
    blocker = MagicMock()
    guard = MagicMock()

    with _dispatcher(monkeypatch, isolated_workspaces=True) as dispatcher:
        dispatcher._agent_server_get = lambda _path: {"execution_status": "finished"}
        coordination.claim.return_value = None  # another scan holds the lease
        waiting = dispatcher.deliver(
            "repo:issue:13", "head-2", "revise", head="head-2",
            checkout_guard=guard, checkout_blocker=blocker,
        )
        coordination.claim.return_value = lease
        reported = dispatcher.deliver(
            "repo:issue:13", "head-2", "revise", head="head-2",
            checkout_guard=guard, checkout_blocker=blocker,
        )
        repeated = dispatcher.deliver(
            "repo:issue:13", "head-2", "revise", head="head-2",
            checkout_guard=guard, checkout_blocker=blocker,
        )

    assert waiting == {"disposition": "in_progress", "conversation_id": old_id}
    assert reported["disposition"] == repeated["disposition"] == "blocked"
    assert "OSError" in reported["reason"]
    assert blocker.call_count == 1
    guard.assert_not_called()
    assert state[_state_key("repo:issue:13")]["conversation_id"] == old_id


def test_missing_checkout_blocker_is_reported_once_and_rechecked(
    monkeypatch, tmp_path
):
    old_id = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:issue:13"): {
            "subject": "repo:issue:13",
            "conversation_id": old_id,
            "delivery": "head-1",
            "head": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    _fake_review_lease(monkeypatch)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.execute_command.return_value.exit_code = 1
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace)
    blocker = MagicMock()
    guard = MagicMock(return_value="PR head moved; maintainer must review it")

    with _dispatcher(monkeypatch) as dispatcher:
        dispatcher._agent_server_get = lambda _path: {"execution_status": "finished"}
        first = dispatcher.deliver(
            "repo:issue:13", "head-2", "revise", head="head-2",
            checkout_guard=guard, checkout_blocker=blocker,
        )
        second = dispatcher.deliver(
            "repo:issue:13", "head-2", "revise", head="head-2",
            checkout_guard=guard, checkout_blocker=blocker,
        )

    assert first["disposition"] == second["disposition"] == "blocked"
    assert first["reason"] == second["reason"]
    assert blocker.call_count == 1
    assert guard.call_count == 2
    assert state[_state_key("repo:issue:13")]["conversation_id"] == old_id
    assert state[_state_key("repo:issue:13")]["checkout_recovery_blocker"] == {
        "delivery": "head-2",
        "reason": "PR head moved; maintainer must review it",
    }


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

    def __init__(self, conversation=None, agent_profiles=None, verdict=""):
        self.conversation = conversation
        self.profiles = agent_profiles
        self.started = []
        self.sent = []
        # What the conversation's final response reads back as: the published
        # verdict check of issue #14. Empty means no verdict was published.
        self.verdict = verdict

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

    def _request(self, method, url, body=None, headers=None):
        # `review_snapshot` reads the final response through this endpoint.
        if url.endswith("/agent_final_response"):
            return {"response": self.verdict}
        return {}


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


def test_cloud_verdictless_conversation_is_resumed_not_deduplicated(monkeypatch):
    """Issue #14 on the cloud path: a verdictless head is resumed, not stranded.

    The review conversation finished without publishing because its head was
    superseded mid-review. A same-delivery scan would report `deduplicated` and
    leave the head without a review forever; it must send the current revision
    as the conversation's next turn instead.
    """
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "scan:repo:pr:7:sha-2",
            "head": "sha-2",
            "started_at": 0,
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud(
        {
            "sandbox_status": "RUNNING",
            "execution_status": "finished",
            "conversation_url": "/api/conversations/22222222-2222-4222-8222-222222222222",
            "session_api_key": "session",
        },
        verdict="head moved; no review posted",
    )

    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver(
            "repo:pr:7", "scan:repo:pr:7:sha-2", "review sha-2", head="sha-2",
            verdict_receipt=lambda recorded_head: False,
        )

    assert result["disposition"] == "resumed"
    assert len(cloud.sent) == 1
    assert "ended without a verdict" in cloud.sent[0]
    assert "sha-2" in cloud.sent[0]
    assert cloud.started == []


def test_cloud_published_verdict_still_suppresses_a_repeat_review(monkeypatch):
    """The cloud completion signal is unchanged: a published verdict deduplicates."""
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "scan:repo:pr:7:sha-2",
            "head": "sha-2",
            "started_at": 0,
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud(
        {
            "sandbox_status": "RUNNING",
            "execution_status": "finished",
            "conversation_url": "/api/conversations/22222222-2222-4222-8222-222222222222",
            "session_api_key": "session",
        },
        verdict="review submitted",
    )

    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver(
            "repo:pr:7", "scan:repo:pr:7:sha-2", "review sha-2", head="sha-2",
            verdict_receipt=lambda recorded_head: recorded_head == "sha-2",
        )

    assert result["disposition"] == "deduplicated"
    assert cloud.sent == []
    assert cloud.started == []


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
        result = dispatcher.deliver(
            "repo:pr:7", "revision-1", "review it", head="sha-1",
            verdict_receipt=lambda recorded_head: False,
        )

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
        result = dispatcher.deliver(
            "repo:pr:7", "revision-1", "review it", head="sha-1",
            verdict_receipt=lambda recorded_head: False,
        )

    # Assert
    assert result["disposition"] == "deduplicated"
    assert cloud.sent == []


def test_cloud_run_retries_a_stuck_delivery_with_a_missing_review_receipt(
    monkeypatch,
):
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
        result = dispatcher.deliver(
            "repo:pr:7", "revision-1", "review it", head="sha-1",
            verdict_receipt=lambda recorded_head: False,
        )

    assert result["disposition"] == "retried"
    assert cloud.sent == [agent_conversation._STUCK_NOTE + "review it"]
    assert state[_state_key("repo:pr:7")]["error_retries"] == 1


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


def _known_subject(monkeypatch, tmp_path, status, *, cap="1", delivery="old"):
    monkeypatch.setenv("MAX_IN_FLIGHT", cap)
    conversation_id = str(uuid5(NAMESPACE_URL, "automation-1:repo:issue:3"))
    record = {"subject": "repo:issue:3", "conversation_id": conversation_id,
              "delivery": delivery, "head": ""}
    state = {
        _state_key("repo:issue:3"): dict(record),
        "agent-conversation-index-automation-1": {"conversations": ["c-running"]},
    }
    _capped_dispatcher(monkeypatch, tmp_path, state, {"c-running": "running"})
    existing = MagicMock()
    existing.state.execution_status = status
    monkeypatch.setattr(agent_conversation.RemoteConversation, "attach", MagicMock(return_value=existing))
    return state, record, existing


@pytest.mark.parametrize(
    "status, delivery",
    [
        (ConversationExecutionStatus.IDLE, "new-revision"),
        (ConversationExecutionStatus.IDLE, "old"),
        (ConversationExecutionStatus.PAUSED, "new-revision"),
        (ConversationExecutionStatus.PAUSED, "old"),
        (ConversationExecutionStatus.ERROR, "old"),
        (ConversationExecutionStatus.STUCK, "old"),
    ],
)
def test_cap_defers_a_resume_of_a_conversation_that_is_not_running(monkeypatch, tmp_path, status, delivery):
    state, record, existing = _known_subject(monkeypatch, tmp_path, status)

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:3", delivery, "work")

    assert result["disposition"] == "deferred"
    existing.send_message.assert_not_called()
    existing.run.assert_not_called()
    assert state[_state_key("repo:issue:3")] == record


def test_cap_defers_a_limit_resume_whose_retries_are_spent(monkeypatch, tmp_path):
    """A conversation in ERROR whose usage limit has ended resumes even when
    its error retries are spent; at the cap that resume is deferred too."""
    state, record, existing = _known_subject(
        monkeypatch, tmp_path, ConversationExecutionStatus.ERROR
    )
    record["error_retries"] = agent_conversation._MAX_ERROR_RETRIES
    state[_state_key("repo:issue:3")] = dict(record)
    state[LIMIT_KEY] = {"until": 1.0}
    monkeypatch.setattr(
        agent_conversation, "_last_conversation_error",
        lambda conversation: _limit_event("2026-12-24T17:38:00+00:00"),
    )
    _at(monkeypatch, "2026-12-24T18:21:00+00:00")

    with _dispatcher(monkeypatch) as dispatcher:
        dispatcher.usage_limit_hold = True
        result = dispatcher.deliver("repo:issue:3", "old", "work", work_present=True)

    assert result["disposition"] == "deferred"
    existing.send_message.assert_not_called()
    existing.run.assert_not_called()
    assert state[_state_key("repo:issue:3")] == record


def test_cap_defers_a_stranded_verdictless_resume(monkeypatch, tmp_path):
    state, record, existing = _known_subject(monkeypatch, tmp_path, ConversationExecutionStatus.PAUSED)
    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher, "_verdictless_idle", lambda *a, **k: True
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:3", "old", "work")

    assert result["disposition"] == "deferred"
    existing.run.assert_not_called()
    assert state[_state_key("repo:issue:3")] == record


def test_cap_defers_a_known_subject_whose_conversation_is_gone(monkeypatch, tmp_path):
    state, record, _ = _known_subject(monkeypatch, tmp_path, ConversationExecutionStatus.IDLE)
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing", request=MagicMock(), response=MagicMock(status_code=404)
    )
    monkeypatch.setattr(agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing))

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:3", "new-revision", "work")

    assert result["disposition"] == "deferred"
    agent_conversation.RemoteConversation.create.assert_not_called()
    assert state[_state_key("repo:issue:3")] == record


def test_cap_never_defers_or_stops_a_running_conversation(monkeypatch, tmp_path):
    state, _, existing = _known_subject(monkeypatch, tmp_path, ConversationExecutionStatus.RUNNING)

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:3", "new-revision", "work")

    assert result["disposition"] == "resumed"
    existing.send_message.assert_called_once()
    existing.pause.assert_not_called()


def test_below_the_cap_a_resume_is_delivered(monkeypatch, tmp_path):
    _, _, existing = _known_subject(monkeypatch, tmp_path, ConversationExecutionStatus.IDLE, cap="2")

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:3", "new-revision", "work")

    assert result["disposition"] == "resumed"
    existing.send_message.assert_called_once()
    existing.run.assert_called_once()


def test_without_a_cap_a_resume_reads_nothing_from_the_agent_server(monkeypatch, tmp_path):
    monkeypatch.delenv("MAX_IN_FLIGHT", raising=False)
    monkeypatch.chdir(tmp_path)
    state, _, existing = _known_subject(monkeypatch, tmp_path, ConversationExecutionStatus.IDLE)
    monkeypatch.delenv("MAX_IN_FLIGHT", raising=False)
    reads = MagicMock()
    monkeypatch.setattr(agent_conversation.AgentConversationDispatcher, "running_count", reads)

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:3", "new-revision", "work")

    assert result["disposition"] == "resumed"
    reads.assert_not_called()


# ---------------------------------------------------------------------------
# Step-budget watch (issue #10). A developer conversation runs under
# max_iteration_per_run, which is checked against a counter local to one run,
# so the number a warning may name is the count since the run's start marker.
# ---------------------------------------------------------------------------


def _state_update(key, value, event_id, timestamp):
    return {
        "kind": "ConversationStateUpdateEvent",
        "key": key,
        "value": value,
        "id": event_id,
        "timestamp": timestamp,
    }


def _action_event(response_id, tool_call_id, timestamp):
    return {
        "kind": "ActionEvent",
        "llm_response_id": response_id,
        "tool_call_id": tool_call_id,
        "timestamp": timestamp,
    }


def _condensation_event(response_id, timestamp):
    return {"kind": "Condensation", "llm_response_id": response_id, "timestamp": timestamp}


def _agent_error_event(tool_call_id, timestamp):
    return {
        "kind": "AgentErrorEvent",
        "tool_call_id": tool_call_id,
        "timestamp": timestamp,
    }


def _watch_dispatcher(monkeypatch, budget_watch=True):
    """A local-path dispatcher constructed without entering its context: the
    Agent Server env vars are set and the workspace is never opened, which is
    all the budget watch needs."""
    monkeypatch.setenv("AGENT_SERVER_URL", "http://agent")
    monkeypatch.setenv("SESSION_API_KEY", "session")
    monkeypatch.setenv(
        "AUTOMATION_AGENT_PROFILE_ID", "11111111-1111-4111-8111-111111111111"
    )
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "automation-1"})
    )
    dispatcher = agent_conversation.AgentConversationDispatcher(
        budget_watch=budget_watch
    )
    dispatcher._cloud = None
    dispatcher.profile_id = UUID("11111111-1111-4111-8111-111111111111")
    return dispatcher


def _budget_dispatcher(monkeypatch, tmp_path, state, events, status="running", limit=20):
    """A local dispatcher with budget_watch on, one indexed conversation whose
    Agent Server view reports `status` under `limit`, and an event stream of
    `events`. The conversation's send_message is the warning channel."""
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", MagicMock(return_value=workspace)
    )

    conversation = MagicMock()

    def server_get(self, path):
        if "/events/search" in path:
            return {"items": events, "next_page_id": None}
        cid = path.rsplit("/", 1)[1]
        return {
            "execution_status": status,
            "max_iterations": limit,
            "id": cid,
        }

    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher,
        "_agent_server_get",
        server_get,
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=conversation),
    )
    dispatcher = _watch_dispatcher(monkeypatch)
    dispatcher._workspace = workspace
    return dispatcher, conversation


def test_run_step_count_counts_one_step_per_llm_response(monkeypatch):
    """One step is one LLM response: a response that made three tool calls is
    one step, not three."""
    events = [
        _state_update("execution_status", "running", "run-start", "t0"),
        _action_event("resp-1", "call-a", "t1"),
        _action_event("resp-1", "call-b", "t2"),
        _action_event("resp-1", "call-c", "t3"),
        _action_event("resp-2", "call-d", "t4"),
    ]
    monkeypatch.setattr(
        agent_conversation, "_search_events", lambda d, c, params=None: events
    )
    count, marker = agent_conversation.run_step_count(MagicMock(), "cid")
    assert count == 2
    assert marker == "run-start"


def test_run_step_count_counts_condensation_and_standalone_agent_errors(monkeypatch):
    events = [
        _state_update("execution_status", "running", "run-start", "t0"),
        _condensation_event("resp-1", "t1"),
        # A validation-failed tool call emits an ActionEvent and an AgentErrorEvent
        # sharing the tool_call_id: one step, not two.
        _action_event("resp-2", "call-x", "t2"),
        _agent_error_event("call-x", "t3"),
        # An error whose call produced no ActionEvent is a step of its own.
        _agent_error_event("call-y", "t4"),
    ]
    monkeypatch.setattr(
        agent_conversation, "_search_events", lambda d, c, params=None: events
    )
    count, _ = agent_conversation.run_step_count(MagicMock(), "cid")
    assert count == 3  # condensation + paired (error deduped) + standalone error


def test_run_step_count_reads_only_the_current_run(monkeypatch):
    """A conversation's whole life is not the budget; only the current run is.
    Everything before the current run's start is a previous run. A run that follows
    a finished one begins from idle - a new user message resets the finished status
    before run() starts - so its run-start `running` follows that idle, not the
    `finished` update of the run it replaces."""
    events = [
        _state_update("execution_status", "running", "old-start", "t0"),
        _action_event("old-1", "old-call-1", "t1"),
        _action_event("old-1", "old-call-2", "t2"),
        _state_update("execution_status", "finished", "old-end", "t3"),
        _state_update("execution_status", "idle", "new-idle", "t4"),
        _state_update("execution_status", "running", "new-start", "t5"),
        _action_event("new-1", "new-call-1", "t6"),
    ]
    monkeypatch.setattr(
        agent_conversation, "_search_events", lambda d, c, params=None: events
    )
    count, marker = agent_conversation.run_step_count(MagicMock(), "cid")
    assert count == 1
    assert marker == "new-start"


def test_run_step_count_mid_run_running_does_not_reset(monkeypatch):
    """The reviewer's reproduction, in the shape the SDK emits it: a run takes 12
    steps, the SDK moves the conversation back to `running` mid-run (a stop hook
    denied stopping, or a user message landing as a step finishes - both are
    finished -> running; a bare running -> running would be a no-op and emit no
    event), then 5 more steps follow. The per-run counter kept counting through
    that update, so the run has 17 steps and the count must say so - not discard
    the first 12 and report 5, and not adopt the mid-run event as a new run's
    marker."""
    events = [_state_update("execution_status", "running", "run-start", "t0")]
    for i in range(12):  # 12 steps before the mid-run update.
        events.append(_action_event(f"resp-{i}", f"call-{i}", f"t{i + 1:04d}"))
    # Mid-run: the SDK moves the same run back to `running` from `finished` (a
    # stop hook denied stopping, or a user message arriving as a step finishes).
    # The reason is not on the wire; only the status is.
    events.append(_state_update("execution_status", "finished", "step-finished", "t0013"))
    events.append(_state_update("execution_status", "running", "mid-run", "t0014"))
    for i in range(5):  # 5 more steps after it.
        events.append(_action_event(f"resp-{12 + i}", f"call-{12 + i}", f"t{15 + i:04d}"))
    monkeypatch.setattr(
        agent_conversation, "_search_events", lambda d, c, params=None: events
    )
    count, marker = agent_conversation.run_step_count(MagicMock(), "cid")
    assert count == 17
    assert marker == "run-start"


def test_run_step_count_confirmation_resume_is_a_new_run_start(monkeypatch):
    """A run that ends waiting for confirmation leaves the status there; the next
    run() does not move it (`_start_running` only moves from idle/paused/error/
    stuck), and the loop's first iteration confirms the pending action with
    waiting_for_confirmation -> running - a fresh run whose per-run counter starts
    at zero. So that `running` IS a run start: the count restarts there and the
    marker becomes the confirmation-resume event, not the first run's start."""
    events = [
        _state_update("execution_status", "running", "run-start", "t0"),
        _action_event("resp-0", "call-0", "t1"),
        _action_event("resp-1", "call-1", "t2"),
        _state_update("execution_status", "waiting_for_confirmation", "confirm-pending", "t3"),
        _state_update("execution_status", "running", "confirmed", "t4"),
        _action_event("resp-2", "call-2", "t5"),
    ]
    monkeypatch.setattr(
        agent_conversation, "_search_events", lambda d, c, params=None: events
    )
    count, marker = agent_conversation.run_step_count(MagicMock(), "cid")
    assert count == 1
    assert marker == "confirmed"


def test_run_step_count_two_runs_across_confirmation_count_the_new_run_only(monkeypatch):
    """The reviewer's reproduction: a first run() takes 12 steps and ends waiting
    for confirmation; a second run() resumes it and takes 5 more. The SDK reset the
    per-run counter at the second run(), so the count is the resumed run's 5 - not
    17 spanning both - and the marker is the confirmation-resume event, so a warning
    already recorded for the first run does not suppress this run's."""
    events = [_state_update("execution_status", "running", "run-start", "t0")]
    for i in range(12):  # 12 steps in the first run.
        events.append(_action_event(f"r1-resp-{i}", f"r1-call-{i}", f"t{i + 1:04d}"))
    # The first run ends waiting for confirmation; the run loop breaks and returns.
    events.append(
        _state_update("execution_status", "waiting_for_confirmation", "confirm-pending", "t0013")
    )
    # The second run() resumes: `_start_running` leaves the status, the loop's first
    # iteration confirms the pending action -> running, counter back to zero.
    events.append(_state_update("execution_status", "running", "confirm-resume", "t0014"))
    for i in range(5):  # 5 steps in the resumed run.
        events.append(_action_event(f"r2-resp-{i}", f"r2-call-{i}", f"t{15 + i:04d}"))
    monkeypatch.setattr(
        agent_conversation, "_search_events", lambda d, c, params=None: events
    )
    count, marker = agent_conversation.run_step_count(MagicMock(), "cid")
    assert count == 5
    assert marker == "confirm-resume"


def _observation_event(action_id, tool_call_id, timestamp):
    return {
        "kind": "ObservationEvent",
        "action_id": action_id,
        "tool_call_id": tool_call_id,
        "timestamp": timestamp,
    }


def test_run_step_count_confirmation_resume_counts_the_confirmed_execution(monkeypatch):
    """The reviewer's round-4 reproduction: the resumed run's first iteration
    executes the pending action and returns before sampling the model (SDK `_step`),
    but the run loop still increments its counter once for that call. The pending
    ActionEvent was emitted before the confirmation-resume marker, so the window
    sees only its ObservationEvent and counts nothing - the SDK has taken six steps
    (one confirmed execution + five new responses) while a plain count returns
    five. The confirmed execution must be counted as a step."""
    events = [
        _state_update("execution_status", "running", "run-start", "t0"),
        _action_event("resp-0", "call-0", "t1"),
        # The run stops waiting for confirmation on call-0's execution.
        _state_update(
            "execution_status", "waiting_for_confirmation", "confirm-pending", "t2"
        ),
        # The next run() resumes: first iteration transitions to running and
        # executes call-0 (no new model response), counter back to zero.
        _state_update("execution_status", "running", "confirm-resume", "t3"),
        _observation_event("act-0", "call-0", "t4"),  # call-0 executed in the resume
    ]
    for i in range(5):  # five new LLM responses in the resumed run.
        events.append(_action_event(f"r2-resp-{i}", f"r2-call-{i}", f"t{5 + i}"))
    monkeypatch.setattr(
        agent_conversation, "_search_events", lambda d, c, params=None: events
    )
    count, marker = agent_conversation.run_step_count(MagicMock(), "cid")
    assert count == 6  # one confirmed execution + five new responses
    assert marker == "confirm-resume"


def test_run_step_count_confirmation_resume_without_execution_is_not_counted(monkeypatch):
    """A resume whose pending action is never resolved (still awaiting) is not a
    confirmed execution, so nothing extra is counted - only the responses the
    resumed run actually sampled."""
    events = [
        _state_update("execution_status", "running", "run-start", "t0"),
        _action_event("resp-0", "call-0", "t1"),
        _state_update(
            "execution_status", "waiting_for_confirmation", "confirm-pending", "t2"
        ),
        _state_update("execution_status", "running", "confirm-resume", "t3"),
        _action_event("r2-resp-0", "r2-call-0", "t4"),
    ]
    monkeypatch.setattr(
        agent_conversation, "_search_events", lambda d, c, params=None: events
    )
    count, marker = agent_conversation.run_step_count(MagicMock(), "cid")
    assert count == 1  # only the one new response; no confirmed execution to count
    assert marker == "confirm-resume"


def test_run_step_count_confirmation_resume_execution_error_not_double_counted(monkeypatch):
    """When the confirmed execution errors, the AgentErrorEvent is already a
    standalone error step in the window; the confirmed-execution step must not add
    a second count for that same iteration."""
    events = [
        _state_update("execution_status", "running", "run-start", "t0"),
        _action_event("resp-0", "call-0", "t1"),
        _state_update(
            "execution_status", "waiting_for_confirmation", "confirm-pending", "t2"
        ),
        _state_update("execution_status", "running", "confirm-resume", "t3"),
        # The confirmed execution of call-0 errors; no ActionEvent for it in-window.
        {
            "kind": "AgentErrorEvent",
            "tool_call_id": "call-0",
            "timestamp": "t4",
        },
    ]
    monkeypatch.setattr(
        agent_conversation, "_search_events", lambda d, c, params=None: events
    )
    count, marker = agent_conversation.run_step_count(MagicMock(), "cid")
    assert count == 1  # the error step only; not counted twice
    assert marker == "confirm-resume"


def test_run_step_count_idle_resume_does_not_count_pre_window_actions(monkeypatch):
    """A run start from idle is not a confirmation resume: a pending ActionEvent
    from before it that resolves in the window is not an extra confirmed-execution
    step, so the pre-window accounting is unchanged."""
    events = [
        _state_update("execution_status", "running", "run-start", "t0"),
        _action_event("resp-0", "call-0", "t1"),
        _state_update("execution_status", "idle", "step-finished", "t2"),
        _state_update("execution_status", "running", "run-2-start", "t3"),
        _observation_event("act-0", "call-0", "t4"),
        _action_event("r2-resp-0", "r2-call-0", "t5"),
    ]
    monkeypatch.setattr(
        agent_conversation, "_search_events", lambda d, c, params=None: events
    )
    count, marker = agent_conversation.run_step_count(MagicMock(), "cid")
    assert count == 1  # only the new response; the idle resume adds nothing
    assert marker == "run-2-start"


def test_run_step_count_stop_hook_denial_is_not_a_run_start(monkeypatch):
    """A stop hook denied at finish moves the conversation back to `running`
    (finished -> running) so the same run keeps going; that is not a new run, and a
    genuine new run after a finished one always passes through idle first."""
    events = [
        _state_update("execution_status", "running", "run-start", "t0"),
        _action_event("resp-0", "call-0", "t1"),
        _state_update("execution_status", "finished", "step-finished", "t2"),
        _state_update("execution_status", "running", "stop-hook-denied", "t3"),
        _action_event("resp-1", "call-1", "t4"),
    ]
    monkeypatch.setattr(
        agent_conversation, "_search_events", lambda d, c, params=None: events
    )
    count, marker = agent_conversation.run_step_count(MagicMock(), "cid")
    assert count == 2
    assert marker == "run-start"


def test_run_step_count_raises_when_no_run_started(monkeypatch):
    """No run-start marker means the count is unknown. Guessing is worse than
    none, so the caller must skip the warning."""
    monkeypatch.setattr(
        agent_conversation,
        "_search_events",
        lambda d, c, params=None: [_action_event("resp-1", "call-a", "t1")],
    )
    with pytest.raises(RuntimeError, match="run-start"):
        agent_conversation.run_step_count(MagicMock(), "cid")


def test_new_conversation_launches_under_the_configured_limit(monkeypatch, tmp_path):
    """A developer conversation is started under the limit the station watches
    it against, and its prompt carries that limit (issue #10)."""
    state = {}
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", MagicMock(return_value=workspace)
    )
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing", request=MagicMock(), response=MagicMock(status_code=404)
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    create = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)

    dispatcher = _watch_dispatcher(monkeypatch)
    dispatcher.max_iterations = 20
    dispatcher._workspace = workspace
    result = dispatcher.deliver(
        "repo:issue:7",
        "revision-1",
        agent_conversation.budget_prompt_note(20) + "implement it",
        max_iterations=dispatcher.max_iterations,
    )

    request = create.call_args.args[1]
    assert request.max_iterations == 20
    assert result["disposition"] == "created"


def test_omitting_max_iterations_launches_under_the_server_default(monkeypatch, tmp_path):
    """The reviewer and triage stations omit it, so their conversations keep
    today's behaviour."""
    state = {}
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", MagicMock(return_value=workspace)
    )
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing", request=MagicMock(), response=MagicMock(status_code=404)
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    create = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)

    dispatcher = _watch_dispatcher(monkeypatch, budget_watch=False)
    dispatcher._workspace = workspace
    dispatcher.deliver("repo:pr:9", "revision-1", "review")

    request = create.call_args.args[1]
    # Not set: the Agent Server applies its own default, as before issue #10.
    assert request.max_iterations == agent_conversation.DEFAULT_MAX_ITERATIONS


def test_warning_sent_once_at_first_threshold_with_real_count(monkeypatch, tmp_path):
    """At 60% of a 20-step budget (step 12) exactly one warning arrives, naming
    the real steps used and remaining, carrying the splitting rules, and telling
    the agent to push and open the PR before filing."""
    cid = "22222222-2222-4222-8222-222222222222"
    state = {"agent-conversation-index-automation-1": {"conversations": [cid]}}
    events = [_state_update("execution_status", "running", "run-start", "t0")]
    # 13 steps taken: past the 12-step (60%) warning threshold, below final.
    for i in range(13):
        events.append(_action_event(f"resp-{i}", f"call-{i}", f"t{i + 1:04d}"))
    dispatcher, conversation = _budget_dispatcher(monkeypatch, tmp_path, state, events)

    dispatcher.watch_budgets()

    conversation.send_message.assert_called_once()
    (sent,) = conversation.send_message.call_args.args
    assert "13 of 20 steps" in sent
    assert "7 remain" in sent
    assert agent_conversation._SPLIT_RULES in sent
    assert "file the remainder" in sent
    record = state[f"agent-conversation-{cid}"]
    assert record["budget"]["warning"] == 13
    assert record["budget"]["final"] is None


def test_no_warning_below_the_first_threshold(monkeypatch, tmp_path):
    """A conversation that has not reached the first threshold is left alone."""
    cid = "22222222-2222-4222-8222-222222222222"
    state = {"agent-conversation-index-automation-1": {"conversations": [cid]}}
    events = [_state_update("execution_status", "running", "run-start", "t0")]
    for i in range(11):  # 11 steps: below the 12-step (60%) threshold.
        events.append(_action_event(f"resp-{i}", f"call-{i}", f"t{i + 1:04d}"))
    dispatcher, conversation = _budget_dispatcher(monkeypatch, tmp_path, state, events)

    dispatcher.watch_budgets()

    conversation.send_message.assert_not_called()
    assert f"agent-conversation-{cid}" not in state


def test_warning_not_repeated_on_a_later_tick(monkeypatch, tmp_path):
    """One warning per threshold crossed, never repeated: a later tick that sees
    the same run past the threshold does not nag again."""
    cid = "22222222-2222-4222-8222-222222222222"
    state = {"agent-conversation-index-automation-1": {"conversations": [cid]}}
    events = [_state_update("execution_status", "running", "run-start", "t0")]
    for i in range(13):
        events.append(_action_event(f"resp-{i}", f"call-{i}", f"t{i + 1:04d}"))
    dispatcher, conversation = _budget_dispatcher(monkeypatch, tmp_path, state, events)

    dispatcher.watch_budgets()
    dispatcher.watch_budgets()  # second tick, same run

    conversation.send_message.assert_called_once()


def test_final_warning_when_first_tick_sees_run_past_final(monkeypatch, tmp_path):
    """A tick that first sees a run already past the final threshold sends only
    the final warning; the first is never sent for that run."""
    cid = "22222222-2222-4222-8222-222222222222"
    state = {"agent-conversation-index-automation-1": {"conversations": [cid]}}
    events = [_state_update("execution_status", "running", "run-start", "t0")]
    for i in range(18):  # 18 steps: past the 17-step (85%) final threshold.
        events.append(_action_event(f"resp-{i}", f"call-{i}", f"t{i + 1:04d}"))
    dispatcher, conversation = _budget_dispatcher(monkeypatch, tmp_path, state, events)

    dispatcher.watch_budgets()

    conversation.send_message.assert_called_once()
    (sent,) = conversation.send_message.call_args.args
    assert "18 of 20 steps" in sent
    assert "2 remain" in sent
    assert "file nothing" in sent
    assert agent_conversation._SPLIT_RULES not in sent  # final carries no split rules
    record = state[f"agent-conversation-{cid}"]
    assert record["budget"]["final"] == 18
    assert record["budget"]["warning"] is None


def test_warning_then_final_warning_as_run_spends(monkeypatch, tmp_path):
    """The first warning crosses at 60%, the final at 85%; both arrive once, in
    order, as the same run spends further."""
    cid = "22222222-2222-4222-8222-222222222222"
    state = {"agent-conversation-index-automation-1": {"conversations": [cid]}}
    events = [_state_update("execution_status", "running", "run-start", "t0")]

    def add_steps(n, start):
        for i in range(n):
            events.append(
                _action_event(f"resp-{start + i}", f"call-{start + i}", f"t{start + i + 1}")
            )

    dispatcher, conversation = _budget_dispatcher(monkeypatch, tmp_path, state, events)
    add_steps(13, 0)  # 13 steps: first threshold crossed.
    dispatcher.watch_budgets()
    assert conversation.send_message.call_count == 1
    first = conversation.send_message.call_args.args[0]
    assert "13 of 20" in first
    assert agent_conversation._SPLIT_RULES in first

    add_steps(5, 13)  # 18 steps: final threshold crossed.
    dispatcher.watch_budgets()
    assert conversation.send_message.call_count == 2
    final = conversation.send_message.call_args.args[0]
    assert "18 of 20" in final
    assert "file nothing" in final

    add_steps(1, 18)  # 19 steps: nothing new to say.
    dispatcher.watch_budgets()
    assert conversation.send_message.call_count == 2


def test_new_run_restarts_the_warning_cycle(monkeypatch, tmp_path):
    """A later run of the same conversation counts from its own start and can be
    warned again: the warning already recorded for the previous run does not
    carry over."""
    cid = "22222222-2222-4222-8222-222222222222"
    state = {"agent-conversation-index-automation-1": {"conversations": [cid]}}
    events = [_state_update("execution_status", "running", "run-1-start", "t0")]
    for i in range(13):
        events.append(_action_event(f"r1-{i}", f"call-{i}", f"t{i + 1:04d}"))
    dispatcher, conversation = _budget_dispatcher(monkeypatch, tmp_path, state, events)

    dispatcher.watch_budgets()  # warns for run 1
    assert conversation.send_message.call_count == 1

    # A new run starts: a fresh `running` marker, and the counter is new.
    events.append(_state_update("execution_status", "idle", "run-1-end", "t0090"))
    events.append(_state_update("execution_status", "running", "run-2-start", "t0091"))
    events.append(_action_event("r2-0", "call-90", "t0092"))
    dispatcher.watch_budgets()  # run 2 at 1 step: below threshold, no warning
    assert conversation.send_message.call_count == 1

    for i in range(17):  # push run 2 to 18 steps, past its final threshold
        events.append(_action_event(f"r2-{i + 1}", f"call-{91 + i}", f"t{93 + i:04d}"))
    dispatcher.watch_budgets()  # warns again for run 2
    assert conversation.send_message.call_count == 2
    (second,) = conversation.send_message.call_args_list[1].args
    assert "18 of 20" in second
    record = state[f"agent-conversation-{cid}"]
    assert record["budget"]["run_marker"] == "run-2-start"


def test_idle_conversation_is_never_warned(monkeypatch, tmp_path):
    """Only a run that is executing can spend the budget a warning is about."""
    cid = "22222222-2222-4222-8222-222222222222"
    state = {"agent-conversation-index-automation-1": {"conversations": [cid]}}
    events = [_state_update("execution_status", "running", "run-start", "t0")]
    for i in range(18):
        events.append(_action_event(f"resp-{i}", f"call-{i}", f"t{i + 1:04d}"))
    dispatcher, conversation = _budget_dispatcher(
        monkeypatch, tmp_path, state, events, status="idle"
    )

    dispatcher.watch_budgets()

    conversation.send_message.assert_not_called()


@pytest.mark.parametrize("status", ["finished", "error", "stuck"])
def test_finished_errored_or_stuck_conversation_is_never_warned(
    monkeypatch, tmp_path, status
):
    cid = "22222222-2222-4222-8222-222222222222"
    state = {"agent-conversation-index-automation-1": {"conversations": [cid]}}
    events = [_state_update("execution_status", "running", "run-start", "t0")]
    for i in range(18):
        events.append(_action_event(f"resp-{i}", f"call-{i}", f"t{i + 1:04d}"))
    dispatcher, conversation = _budget_dispatcher(
        monkeypatch, tmp_path, state, events, status=status
    )

    dispatcher.watch_budgets()

    conversation.send_message.assert_not_called()


def test_unreadable_event_stream_skips_the_warning(monkeypatch, tmp_path):
    """If the event stream cannot be read, no warning is sent - never a guessed
    number - and the tick continues."""
    cid = "22222222-2222-4222-8222-222222222222"
    state = {"agent-conversation-index-automation-1": {"conversations": [cid]}}

    def broken_search(dispatcher, conversation_id, params=None):
        raise RuntimeError("event stream unavailable")

    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)

    def server_get(self, path):
        return {"execution_status": "running", "max_iterations": 20, "id": cid}

    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher, "_agent_server_get", server_get
    )
    monkeypatch.setattr(agent_conversation, "_search_events", broken_search)
    dispatcher = _watch_dispatcher(monkeypatch)
    dispatcher._workspace = MagicMock()
    conversation = MagicMock()
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(return_value=conversation)
    )

    dispatcher.watch_budgets()  # must not raise

    conversation.send_message.assert_not_called()
    assert f"agent-conversation-{cid}" not in state


def test_unreadable_limit_skips_the_warning(monkeypatch, tmp_path):
    """A conversation whose limit cannot be read is skipped, never warned
    against a guessed limit."""
    cid = "22222222-2222-4222-8222-222222222222"
    state = {"agent-conversation-index-automation-1": {"conversations": [cid]}}
    events = [_state_update("execution_status", "running", "run-start", "t0")]
    for i in range(18):
        events.append(_action_event(f"resp-{i}", f"call-{i}", f"t{i + 1:04d}"))

    def no_limit(self, path):
        if "/events/search" in path:
            return {"items": events, "next_page_id": None}
        return {"execution_status": "running", "id": cid}  # no max_iterations

    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setattr(agent_conversation.AgentConversationDispatcher, "_agent_server_get", no_limit)
    dispatcher = _watch_dispatcher(monkeypatch)
    dispatcher._workspace = MagicMock()
    conversation = MagicMock()
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(return_value=conversation)
    )

    dispatcher.watch_budgets()  # must not raise

    conversation.send_message.assert_not_called()


def test_gone_conversation_is_skipped(monkeypatch, tmp_path):
    """A conversation the Agent Server no longer knows is skipped, not crashed on."""
    cid = "22222222-2222-4222-8222-222222222222"
    state = {"agent-conversation-index-automation-1": {"conversations": [cid]}}
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)

    def gone(self, path):
        raise HTTPError(path, 404, "missing", {}, None)

    monkeypatch.setattr(agent_conversation.AgentConversationDispatcher, "_agent_server_get", gone)
    dispatcher = _watch_dispatcher(monkeypatch)
    dispatcher._workspace = MagicMock()

    dispatcher.watch_budgets()  # must not raise


def test_cloud_dispatcher_never_watches_budget(monkeypatch, tmp_path):
    """The OpenHands Cloud path has no per-conversation step limit to warn
    against, so Cloud conversations keep today's behaviour."""
    cid = "22222222-2222-4222-8222-222222222222"
    state = {
        "agent-conversation-index-automation-1": {"conversations": [cid]},
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    cloud = _FakeCloud({"execution_status": "running", "max_iterations": 20})
    monkeypatch.delenv("AGENT_SERVER_URL", raising=False)
    monkeypatch.setenv("SESSION_API_KEY", "session")
    monkeypatch.setenv(
        "AUTOMATION_AGENT_PROFILE_ID", "11111111-1111-4111-8111-111111111111"
    )
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "automation-1"})
    )
    monkeypatch.setattr(agent_conversation, "CloudConversations", lambda: cloud)
    dispatcher = agent_conversation.AgentConversationDispatcher(budget_watch=True)

    dispatcher.watch_budgets()

    # No conversation was attached and no message sent on the Cloud path.
    assert cloud.sent == []


def test_invalid_budget_config_raises_naming_the_key(monkeypatch, tmp_path):
    """An invalid config fails before any conversation is started or messaged,
    naming the key."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.json").write_text(
        json.dumps({"max_iterations": "not-a-number"})
    )
    with pytest.raises(agent_conversation.BudgetConfigError, match="max_iterations"):
        agent_conversation.budget_config()


def test_budget_config_rejects_fractions_out_of_order(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "max_iterations": 20,
                "budget_warning_fraction": 0.9,
                "budget_final_warning_fraction": 0.8,
            }
        )
    )
    with pytest.raises(agent_conversation.BudgetConfigError):
        agent_conversation.budget_config()


def test_budget_config_defaults(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.json").write_text(json.dumps({}))
    limit, warning, final = agent_conversation.budget_config()
    assert limit == agent_conversation.DEFAULT_MAX_ITERATIONS
    assert warning == agent_conversation.DEFAULT_BUDGET_WARNING_FRACTION
    assert final == agent_conversation.DEFAULT_BUDGET_FINAL_WARNING_FRACTION


def test_budget_config_reads_configured_values(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "max_iterations": 20,
                "budget_warning_fraction": 0.5,
                "budget_final_warning_fraction": 0.75,
            }
        )
    )
    limit, warning, final = agent_conversation.budget_config()
    assert (limit, warning, final) == (20, 0.5, 0.75)


def test_prompt_note_names_the_limit_and_the_loss(monkeypatch, tmp_path):
    note = agent_conversation.budget_prompt_note(20)
    assert "20" in note
    assert "lost" in note


def test_host_skills_note_is_added_once_and_names_the_forgejo_route():
    note = agent_conversation.FORGEJO_HOST_SKILLS_NOTE
    once = agent_conversation.with_host_skills_note("do the work")
    assert once == "do the work" + note
    assert agent_conversation.with_host_skills_note(once) == once
    for skill in ("verify-the-effect", "split-oversized-work", "investigate-before-fixing",
                  "host-rules", "factory-issue-readiness"):
        assert skill in note
    assert "Never run `gh`" in note and "api.github.com" in note
    # Organisation labels come off by name only: by id Forgejo answers 422 (task 7.1, run 2).
    assert "<label name>" in note and "status%2Fready" in note and "<label id>" not in note
    assert "never clear every label" in note


def test_cloud_start_carries_the_note_and_a_later_turn_does_not(monkeypatch):
    cloud = agent_conversation.CloudConversations.__new__(agent_conversation.CloudConversations)
    calls = []
    monkeypatch.setattr(cloud, "_request", lambda method, url, body=None, headers=None: calls.append((url, body)) or {}, raising=False)
    cloud.start("33333333-3333-4333-8333-333333333333", None, "subject", "triage this")
    text = calls[0][1]["initial_message"]["content"][0]["text"]
    assert text == "triage this" + agent_conversation.FORGEJO_HOST_SKILLS_NOTE
    monkeypatch.setattr(cloud, "get", lambda cid: {"execution_status": "idle"}, raising=False)
    cloud.send({"id": "33333333-3333-4333-8333-333333333333", "sandbox_status": "RUNNING"}, "next turn")
    assert calls[1][1]["content"][0]["text"] == "next turn"


# ── Usage limits hold the profile instead of giving up ───────────────────────

LIMIT_DETAIL = (
    "[-32603] Internal error: You've hit your 5-hour limit · resets 1:20pm "
    '(America/New_York): {"errorKind": "rate_limit"}'
)
LIMIT_KEY = "agent-usage-limit-11111111-1111-4111-8111-111111111111"


def _limit_event(at, detail=LIMIT_DETAIL):
    return ConversationErrorEvent(
        source="environment", code="ACPPromptError", detail=detail, timestamp=at
    )


def _holding_dispatcher(monkeypatch):
    dispatcher = _dispatcher(monkeypatch)
    dispatcher.usage_limit_hold = True
    return dispatcher


def _at(monkeypatch, iso):
    from datetime import datetime

    now = datetime.fromisoformat(iso).timestamp()
    monkeypatch.setattr(agent_conversation.time, "time", lambda: now)
    return now


def test_reset_time_is_the_next_occurrence_in_the_named_zone():
    from datetime import datetime, timezone

    now = datetime(2026, 12, 24, 17, 36, tzinfo=timezone.utc).timestamp()
    until = agent_conversation.usage_limit_reset(LIMIT_DETAIL, now)
    assert datetime.fromtimestamp(until, timezone.utc) == datetime(
        2026, 12, 24, 18, 20, tzinfo=timezone.utc
    )
    # Already past today: tomorrow.
    later = datetime(2026, 12, 24, 19, 0, tzinfo=timezone.utc).timestamp()
    until = agent_conversation.usage_limit_reset(LIMIT_DETAIL, later)
    assert datetime.fromtimestamp(until, timezone.utc) == datetime(
        2026, 12, 25, 18, 20, tzinfo=timezone.utc
    )


@pytest.mark.parametrize(
    "detail",
    [
        "You've hit your limit",
        "limit resets 25:99pm (America/New_York)",
        "limit resets 1:20pm (Not/AZone)",
    ],
)
def test_missing_or_unparseable_reset_holds_for_thirty_minutes(detail):
    assert agent_conversation.usage_limit_reset(detail, 1000.0) == 1000.0 + 1800


def test_usage_limit_detection_ignores_other_errors():
    limit = _error_event("ACPPromptError", LIMIT_DETAIL)
    assert agent_conversation.is_usage_limit(limit)
    assert agent_conversation.is_usage_limit(
        _error_event("ACPPromptError", "You've hit your weekly limit")
    )
    assert not agent_conversation.is_usage_limit(
        _error_event("ACPPromptError", "insufficient balance")
    )
    assert not agent_conversation.is_usage_limit(
        _error_event("LLMRateLimitError", "429 too many requests")
    )


def test_usage_limit_is_a_wait_not_a_give_up(monkeypatch, tmp_path):
    now = _at(monkeypatch, "2026-12-24T17:36:00+00:00")
    state = {}
    _fake_kv(monkeypatch, state)
    _subject_state(state, "repo:issue:9", "9:u9")
    limit = _limit_event("2026-12-24T17:36:00+00:00")
    conversation, create = _local_conversation(
        monkeypatch, tmp_path, ConversationExecutionStatus.ERROR, [limit]
    )
    confirm = MagicMock()

    with _holding_dispatcher(monkeypatch) as dispatcher:
        first = dispatcher.deliver(
            "repo:issue:9", "9:u9", "work", work_present=True, confirm_give_up=confirm
        )
        # Until the reset, nothing is started, resumed or sent, on any scan.
        second = dispatcher.deliver("repo:issue:9", "9:u9", "work", work_present=True)
        other = dispatcher.deliver("repo:issue:10", "10:u10", "work")

    assert first["disposition"] == "limited"
    assert second["disposition"] == "limited"
    assert other["disposition"] == "limited"
    confirm.assert_not_called()
    create.assert_not_called()
    conversation.send_message.assert_not_called()
    conversation.run.assert_not_called()
    # The delivery's record is untouched: no retry, recreation or give-up.
    record = state[_state_key("repo:issue:9")]
    assert not {"error_retries", "recreated", "given_up"} & set(record)
    assert state[LIMIT_KEY]["until"] == now + 44 * 60


def test_usage_limit_without_a_reset_holds_for_thirty_minutes(monkeypatch, tmp_path):
    now = _at(monkeypatch, "2026-12-24T17:36:00+00:00")
    state = {}
    _fake_kv(monkeypatch, state)
    _subject_state(state, "repo:issue:9", "9:u9")
    _local_conversation(
        monkeypatch,
        tmp_path,
        ConversationExecutionStatus.ERROR,
        [_limit_event("2026-12-24T17:36:00+00:00", "You've hit your limit")],
    )
    with _holding_dispatcher(monkeypatch) as dispatcher:
        dispatcher.deliver("repo:issue:9", "9:u9", "work")
    assert state[LIMIT_KEY]["until"] == now + 1800


def test_every_conversation_that_hit_the_limit_resumes_after_the_reset(
    monkeypatch, tmp_path
):
    """Several conversations fail with the same limit. After the reset each
    still carries its own stale error, and none of them extends the hold."""
    _at(monkeypatch, "2026-12-24T18:21:00+00:00")
    state = {LIMIT_KEY: {"until": 1798136400.0}}
    _fake_kv(monkeypatch, state)
    conversations = {}
    for number in (9, 10):
        _subject_state(
            state, f"repo:issue:{number}", f"{number}:u", error_retries=2, recreated=True
        )
    conversation, create = _local_conversation(
        monkeypatch,
        tmp_path,
        ConversationExecutionStatus.ERROR,
        [_limit_event("2026-12-24T17:38:00+00:00")],
    )

    with _holding_dispatcher(monkeypatch) as dispatcher:
        # (the hold's own `until` is past: a record from before the reset)
        state[LIMIT_KEY]["until"] = 1.0
        results = [
            dispatcher.deliver(f"repo:issue:{n}", f"{n}:u", "work", work_present=True)
            for n in (9, 10)
        ]

    assert [r["disposition"] for r in results] == ["resumed", "resumed"]
    create.assert_not_called()
    assert conversation.send_message.call_count == 2
    assert state[LIMIT_KEY]["until"] == 1.0
    for number in (9, 10):
        assert state[_state_key(f"repo:issue:{number}")]["error_retries"] == 2


def test_a_limit_on_one_profile_does_not_hold_another(monkeypatch, tmp_path):
    _at(monkeypatch, "2026-12-24T17:36:00+00:00")
    state = {LIMIT_KEY: {"until": 9e12, "event_id": "x"}}
    _fake_kv(monkeypatch, state)
    _local_conversation(monkeypatch, tmp_path, ConversationExecutionStatus.IDLE)
    monkeypatch.setenv(
        "AUTOMATION_AGENT_PROFILE_ID", "33333333-3333-4333-8333-333333333333"
    )
    with _holding_dispatcher(monkeypatch) as dispatcher:
        monkeypatch.setenv(
            "AUTOMATION_AGENT_PROFILE_ID", "33333333-3333-4333-8333-333333333333"
        )
        dispatcher.profile_id = UUID("33333333-3333-4333-8333-333333333333")
        result = dispatcher.deliver("repo:issue:9", "9:u9", "work")
    assert result["disposition"] != "limited"


def test_a_usage_limit_error_is_still_dead_for_stations_without_the_hold(
    monkeypatch, tmp_path
):
    state = {}
    _fake_kv(monkeypatch, state)
    _subject_state(state, "repo:issue:9", "9:u9")
    _local_conversation(
        monkeypatch,
        tmp_path,
        ConversationExecutionStatus.ERROR,
        [_error_event("ACPPromptError", LIMIT_DETAIL)],
    )
    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:9", "9:u9", "work", work_present=True)
    assert result["disposition"] == "recreated"
    assert LIMIT_KEY not in state


def test_other_acp_errors_still_recreate_then_give_up_under_the_hold(
    monkeypatch, tmp_path
):
    state = {}
    _fake_kv(monkeypatch, state)
    _subject_state(state, "repo:issue:9", "9:u9", recreated=True)
    _local_conversation(
        monkeypatch,
        tmp_path,
        ConversationExecutionStatus.ERROR,
        [_error_event("ACPPromptError", "boom")],
    )
    confirm = MagicMock()
    with _holding_dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver(
            "repo:issue:9", "9:u9", "work", work_present=True, confirm_give_up=confirm
        )
    assert result["disposition"] == "give_up"
    confirm.assert_called_once()


def test_an_old_naive_utc_stamp_resumes_on_a_host_west_of_utc(monkeypatch, tmp_path):
    """The Agent Server stamps events with naive UTC. On a New York host an error
    older than the offset reads as a past time either way; the earliest reading
    wins, so a reset that has passed resumes the conversation, holds nothing and
    writes no hold."""
    import time as real_time

    monkeypatch.setenv("TZ", "America/New_York")
    real_time.tzset()
    try:
        _at(monkeypatch, "2026-12-24T23:40:00+00:00")
        state = {}
        _fake_kv(monkeypatch, state)
        _subject_state(state, "repo:issue:9", "9:u9")
        detail = LIMIT_DETAIL  # resets 1:20pm America/New_York = 18:20Z, long past
        conversation, create = _local_conversation(
            monkeypatch,
            tmp_path,
            ConversationExecutionStatus.ERROR,
            [_limit_event("2026-12-24T17:36:00", detail)],
        )
        with _holding_dispatcher(monkeypatch) as dispatcher:
            result = dispatcher.deliver("repo:issue:9", "9:u9", "work", work_present=True)
        assert result["disposition"] == "resumed"
        assert LIMIT_KEY not in state
        create.assert_not_called()
        conversation.send_message.assert_called_once()
    finally:
        monkeypatch.undo()
        real_time.tzset()


def _finished_state(**extra):
    return {
        _state_key("repo:issue:7"): {
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "d:undecided",
            **extra,
        }
    }


@pytest.mark.parametrize(
    ("status", "extra", "expected"),
    [
        ("finished", {}, True),
        ("running", {}, False),
        ("idle", {}, False),
        ("paused", {}, False),
        ("", {}, False),
        ("error", {}, False),
        ("stuck", {"error_retries": 1}, False),
        ("error", {"error_retries": agent_conversation._MAX_ERROR_RETRIES}, True),
        ("stuck", {"given_up": True}, True),
    ],
)
def test_local_delivery_finished_matches_the_dispatchers_terminal_states(
    monkeypatch, status, extra, expected
):
    _fake_kv(monkeypatch, _finished_state(**extra))
    dispatcher = _dispatcher(monkeypatch)
    dispatcher._agent_server_get = lambda path: {"execution_status": status}
    assert dispatcher.delivery_finished("repo:issue:7", "d:undecided") is expected


def test_local_delivery_finished_treats_a_gone_conversation_as_finished(monkeypatch):
    _fake_kv(monkeypatch, _finished_state())
    dispatcher = _dispatcher(monkeypatch)

    def gone(path):
        raise HTTPError(path, 404, "Not Found", {}, None)

    dispatcher._agent_server_get = gone
    assert dispatcher.delivery_finished("repo:issue:7", "d:undecided") is True


def test_delivery_finished_needs_the_same_delivery(monkeypatch):
    _fake_kv(monkeypatch, _finished_state())
    dispatcher = _dispatcher(monkeypatch)
    dispatcher._agent_server_get = lambda path: {"execution_status": "finished"}
    assert dispatcher.delivery_finished("repo:issue:7", "d") is False
    assert dispatcher.delivery_finished("repo:issue:other", "d:undecided") is False


@pytest.mark.parametrize(
    ("conversation", "extra", "expected"),
    [
        ({"sandbox_status": "PAUSED"}, {}, True),
        ({"sandbox_status": "MISSING"}, {}, True),
        ({"sandbox_status": "RUNNING", "execution_status": "finished"}, {}, True),
        ({"sandbox_status": "RUNNING", "execution_status": "running"}, {}, False),
        ({"sandbox_status": "RUNNING", "execution_status": "idle"}, {}, False),
        ({"sandbox_status": "STARTING"}, {}, False),
        ({"sandbox_status": "RUNNING", "execution_status": "error"}, {}, False),
        (
            {"sandbox_status": "RUNNING", "execution_status": "error"},
            {"error_retries": agent_conversation._MAX_ERROR_RETRIES},
            True,
        ),
        (None, {}, False),
    ],
)
def test_cloud_delivery_finished_matches_the_dispatchers_terminal_states(
    monkeypatch, conversation, extra, expected
):
    _fake_kv(monkeypatch, _finished_state(**extra))
    with _cloud_dispatcher(monkeypatch, _FakeCloud(conversation)) as dispatcher:
        assert dispatcher.delivery_finished("repo:issue:7", "d:undecided") is expected


def test_delivery_sent_needs_the_same_delivery(monkeypatch):
    _fake_kv(monkeypatch, _finished_state())
    dispatcher = _dispatcher(monkeypatch)
    assert dispatcher.delivery_sent("repo:issue:7", "d:undecided") is True
    assert dispatcher.delivery_sent("repo:issue:7", "d") is False
    assert dispatcher.delivery_sent("repo:issue:other", "d:undecided") is False


def _busy_attach(monkeypatch, rest):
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
    timeout = agent_conversation.WebSocketConnectionError("c", 30.0)
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(side_effect=timeout),
    )
    dispatcher = _dispatcher(monkeypatch)
    dispatcher._agent_server_get = rest
    return state, dispatcher


def test_websocket_timeout_on_a_running_conversation_is_in_progress(monkeypatch):
    state, dispatcher = _busy_attach(
        monkeypatch, lambda path: {"execution_status": "running"}
    )
    before = json.dumps(state, sort_keys=True)
    with dispatcher:
        result = dispatcher.deliver("repo:pr:9", "43:head-2", "new", head="head-2")

    assert result["disposition"] == "in_progress"
    assert result["conversation_id"] == "22222222-2222-4222-8222-222222222222"
    assert json.dumps(state, sort_keys=True) == before


@pytest.mark.parametrize("rest", ["idle", "unreadable"])
def test_websocket_timeout_without_running_state_still_raises(monkeypatch, rest):
    def get(path):
        if rest == "unreadable":
            raise OSError("unreachable")
        return {"execution_status": rest}

    _state, dispatcher = _busy_attach(monkeypatch, get)
    with dispatcher, pytest.raises(agent_conversation.WebSocketConnectionError):
        dispatcher.deliver("repo:pr:9", "43:head-2", "new", head="head-2")
