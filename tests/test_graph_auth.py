"""The service must start before Microsoft settings exist (the deployment guide step 4),
and a missing/failed sign-in must reach the MD as 'can't reach your mailbox'."""

from datetime import timedelta

import pytest

from concierge.platform.config import Settings
from concierge.connectors.mail.outlook_auth import GraphAuthError, GraphTokenProvider
from concierge.connectors.mail.outlook import GraphMailbox, MailboxError


def test_provider_can_be_built_without_settings():
    GraphTokenProvider(Settings(_env_file=None, ms_tenant_id="", mail_client_id=""))  # must not raise


async def test_token_without_settings_is_a_clear_error():
    provider = GraphTokenProvider(Settings(_env_file=None))
    with pytest.raises(GraphAuthError, match="not configured"):
        await provider.get_token()


async def test_mailbox_turns_sign_in_failure_into_mailbox_error(clock):
    mailbox = GraphMailbox(GraphTokenProvider(Settings(_env_file=None)), "md@example.com")
    with pytest.raises(MailboxError, match="Microsoft sign-in failed"):
        await mailbox.list_messages(clock() - timedelta(days=1), clock(), limit=5)
