"""One developer-station scan: a single real ``deliver()`` call, printed as JSON.

``tests/test_agent_server_e2e.py`` runs this in a virtualenv that has the
Agent Server's own packages (the repository's test environment does not), once
per scan, so overlapping scans are overlapping processes. Everything it needs
arrives through the environment a station gets, plus ``SCAN`` (JSON):
``subject``, ``delivery``, ``head``, ``guard`` (null, or the reason the source
check reports) and ``blocker_log`` (a file that gets one line per blocker).
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills" / "github" / "scripts"))

import agent_conversation  # noqa: E402

scan = json.loads(os.environ["SCAN"])


def guard():
    return scan["guard"]


def blocker(reason):
    with open(scan["blocker_log"], "a") as log:
        log.write(reason.replace("\n", " ") + "\n")


with agent_conversation.AgentConversationDispatcher(isolated_workspaces=True) as dispatcher:
    result = dispatcher.deliver(
        subject=scan["subject"],
        delivery=scan["delivery"],
        prompt="Revise the pull request.",
        head=scan["head"],
        checkout_guard=guard,
        checkout_blocker=blocker,
    )
print("RESULT " + json.dumps(result), flush=True)
