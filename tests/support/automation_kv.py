"""Create an automation in a throwaway automation service's database, or mint a KV token.

Run by ``tests/test_agent_server_e2e.py`` in the virtualenv that has
``openhands-automation`` (the repository's test environment does not):

    automation_kv.py create <sqlite-file> <kv-secret>   -> prints the automation id
    automation_kv.py token <kv-secret> <automation-id>  -> prints a signed KV token

The row is inserted with the service's own models into the database the
service created and migrated, and the token is signed by the service's own
``create_kv_token``; the service verifies it as it does a station's.
"""

import sys
import uuid

from openhands.automation.utils.kv import create_kv_token

command = sys.argv[1]
if command == "create":
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from openhands.automation.models import Automation

    automation_id = uuid.uuid4()
    with Session(create_engine("sqlite:///" + sys.argv[2])) as session:
        session.add(Automation(
            id=automation_id, user_id=uuid.uuid4(), org_id=uuid.uuid4(),
            name="checkout-recovery-e2e", tarball_path="oh-internal://uploads/e2e",
            entrypoint="main.py", timeout=60, enabled=False,
            trigger={"type": "cron", "schedule": "0 0 1 1 *"},
        ))
        session.commit()
    print(automation_id)
elif command == "token":
    print(create_kv_token(sys.argv[2], uuid.UUID(sys.argv[3])))
else:
    raise SystemExit(f"unknown command {command}")
