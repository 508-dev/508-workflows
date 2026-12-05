"""Exercise the Discord SSO password command through its registered callback."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import pytest

from five08.clients.authentik import AuthentikAPIError
from five08.clients.espo import EspoAPIError
from five08.discord_bot.cogs.crm import CRMCog
from five08.discord_bot.config import settings

GUILD_ID = 34567
CONTACT_ID = "65c71b78e836351d2"
PASSWORD = "generated-password-for-this-test"


@pytest.fixture
def contact() -> dict:
    return {
        "id": CONTACT_ID,
        "name": "Jane Doe",
        "emailAddress": "jane@example.com",
        "c508Email": "jane@508.dev",
        "cDiscordUserID": "123456789012345678",
        "cSsoID": "42",
    }


@pytest.fixture
def user() -> dict:
    return {
        "pk": 42,
        "username": "jane",
        "email": "jane@508.dev",
        "is_superuser": False,
        "is_active": True,
        "type": "internal",
    }


@pytest.fixture
def interaction() -> Mock:
    return Mock(
        guild_id=GUILD_ID,
        user=Mock(roles=[SimpleNamespace(name="Admin")]),
        response=AsyncMock(),
        followup=AsyncMock(),
    )


@pytest.fixture
def authentik(user: dict) -> Mock:
    return Mock(
        base_url="https://authentik.example.invalid/api/v3",
        status_code=None,
        **{
            "get_user.return_value": user,
            "find_users_by_username_or_email.return_value": [],
            "create_user.return_value": user,
            "resolve_email_stage_id.return_value": "recovery-stage",
        },
    )


@pytest.fixture
def cog(contact: dict, authentik: Mock, monkeypatch: pytest.MonkeyPatch) -> CRMCog:
    monkeypatch.setattr(settings, "discord_server_id", str(GUILD_ID))
    with patch("five08.discord_bot.cogs.crm.EspoClient") as espo:
        crm = CRMCog(Mock())
    espo.return_value.list_contacts.return_value = {"list": [contact]}
    espo.return_value.get_contact.return_value = contact
    monkeypatch.setattr(crm, "_authentik_client", Mock(return_value=authentik))
    monkeypatch.setattr(crm, "_audit_command_safe", Mock())
    monkeypatch.setattr(
        "five08.discord_bot.cogs.crm.core.secrets.token_urlsafe", lambda _: PASSWORD
    )
    return crm


async def invoke(cog: CRMCog, interaction: Mock, term: str = "jane") -> None:
    await cog.reset_sso_password.callback(cog, interaction, search_term=term)


def reply(interaction: Mock) -> str:
    assert interaction.followup.send.call_args.kwargs["ephemeral"] is True
    return interaction.followup.send.call_args.args[0]


@pytest.mark.parametrize(
    ("role", "guild_id", "configured_guild"),
    [
        ("Member", GUILD_ID, str(GUILD_ID)),
        ("Admin", None, str(GUILD_ID)),
        ("Admin", 67890, str(GUILD_ID)),
        ("Admin", GUILD_ID, None),
    ],
)
async def test_rejects_unauthorized_invocations(
    cog, interaction, monkeypatch, role, guild_id, configured_guild
):
    monkeypatch.setattr(settings, "discord_server_id", configured_guild)
    interaction.user.roles[0].name = role
    interaction.guild_id = guild_id

    await invoke(cog, interaction)

    cog.espo_api.list_contacts.assert_not_called()
    cog._authentik_client.assert_not_called()
    assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True


@pytest.mark.parametrize(
    ("term", "field", "value"),
    [
        ("jane", "c508Email", "jane@508.dev"),
        ("JANE@EXAMPLE.COM", "emailAddress", "jane@example.com"),
        ("<@123456789012345678>", "cDiscordUserID", "123456789012345678"),
        (CONTACT_ID, None, None),
    ],
)
async def test_resets_account_for_exact_contact(
    cog, interaction, authentik, term, field, value
):
    interaction.user.roles[0].name = "Owner"

    await invoke(cog, interaction, term)

    if field is None:
        cog.espo_api.get_contact.assert_called_once_with(CONTACT_ID)
    else:
        filters = cog.espo_api.list_contacts.call_args.args[0]["where"][0]["value"]
        assert {"type": "equals", "attribute": field, "value": value} in filters
    authentik.get_user.assert_called_once_with(42)
    authentik.set_user_password.assert_called_once_with(user_id=42, password=PASSWORD)
    authentik.create_user.assert_not_called()
    authentik.send_recovery_email.assert_not_called()
    cog.espo_api.request.assert_not_called()
    assert PASSWORD in reply(interaction)
    assert PASSWORD not in repr(cog._audit_command_safe.mock_calls)


@pytest.mark.parametrize("count", [0, 2])
async def test_unmatched_or_ambiguous_contact_does_not_mutate(
    cog, interaction, contact, count
):
    cog.espo_api.list_contacts.return_value = {
        "list": [contact, {**contact, "id": CONTACT_ID + "f"}][:count]
    }

    await invoke(cog, interaction)

    cog._authentik_client.assert_not_called()
    expected = "CRM contact ID" if count else "No exact"
    assert expected in reply(interaction)


async def test_rejects_fuzzy_match(cog, interaction):
    await invoke(cog, interaction, "jan")

    cog._authentik_client.assert_not_called()
    assert "No exact" in reply(interaction)


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"pk": 43}, "wrong ID"),
        ({"is_superuser": True}, "superuser"),
        ({"is_active": False}, "inactive"),
        ({"type": "service_account"}, "human"),
        ({"email": "other@508.dev"}, "email"),
    ],
)
async def test_rejects_protected_or_mismatched_account(
    cog, interaction, authentik, user, fields, message
):
    user.update(fields)
    await invoke(cog, interaction)

    authentik.set_user_password.assert_not_called()
    authentik.create_user.assert_not_called()
    assert message in reply(interaction)


@pytest.mark.parametrize("status", [404, 403, None])
async def test_only_confirmed_missing_link_triggers_fallback(
    cog, interaction, authentik, user, status
):
    authentik.get_user.side_effect = AuthentikAPIError("could not retrieve account")
    authentik.status_code = status
    authentik.find_users_by_username_or_email.return_value = [{**user, "pk": 43}]

    await invoke(cog, interaction)

    if status == 404:
        authentik.set_user_password.assert_called_once_with(
            user_id=43, password=PASSWORD
        )
        cog.espo_api.request.assert_called_once_with(
            "PUT", f"Contact/{CONTACT_ID}", {"cSsoID": "43"}
        )
        assert PASSWORD in reply(interaction)
    else:
        authentik.find_users_by_username_or_email.assert_not_called()
        authentik.set_user_password.assert_not_called()
        assert PASSWORD not in reply(interaction)
    authentik.send_recovery_email.assert_not_called()


async def test_creates_missing_account_sets_password_and_sends_recovery_email(
    cog, interaction, authentik, contact
):
    contact["cSsoID"] = None

    await invoke(cog, interaction)

    assert authentik.mock_calls == [
        call.find_users_by_username_or_email(username="jane", email="jane@508.dev"),
        call.create_user(username="jane", name="Jane Doe", email="jane@508.dev"),
        call.set_user_password(user_id=42, password=PASSWORD),
        call.resolve_email_stage_id(stage_id=None, stage_name="default-recovery-email"),
        call.send_recovery_email(user_id=42, email_stage="recovery-stage"),
    ]
    cog.espo_api.request.assert_called_once_with(
        "PUT", f"Contact/{CONTACT_ID}", {"cSsoID": "42"}
    )
    assert "Created" in reply(interaction)
    assert "sent the recovery email" in reply(interaction)
    assert PASSWORD in reply(interaction)


async def test_creating_a_user_reconciles_an_account_created_concurrently(
    cog, interaction, authentik, contact, user
):
    contact["cSsoID"] = None
    authentik.create_user.side_effect = AuthentikAPIError("conflict")
    authentik.find_users_by_username_or_email.side_effect = [[], [user]]

    await invoke(cog, interaction)

    authentik.set_user_password.assert_called_once_with(user_id=42, password=PASSWORD)
    authentik.send_recovery_email.assert_not_called()
    assert "Found" in reply(interaction)


async def test_email_and_crm_failure_still_return_the_password(
    cog, interaction, authentik, contact
):
    contact["cSsoID"] = None
    authentik.send_recovery_email.side_effect = AuthentikAPIError("email unavailable")
    cog.espo_api.request.side_effect = EspoAPIError("CRM unavailable")

    await invoke(cog, interaction)

    assert PASSWORD in reply(interaction)
    assert "Could not confirm that Authentik sent" in reply(interaction)
    assert "Could not confirm the Authentik ID update" in reply(interaction)
    assert cog._audit_command_safe.call_args.kwargs["result"] == "error"


async def test_unconfirmed_password_is_withheld_but_new_user_gets_recovery_email(
    cog, interaction, authentik, contact, caplog
):
    contact["cSsoID"] = None
    authentik.set_user_password.side_effect = AuthentikAPIError(PASSWORD)

    await invoke(cog, interaction)

    assert "Could not confirm the password change" in reply(interaction)
    assert PASSWORD not in reply(interaction)
    assert PASSWORD not in caplog.text
    assert PASSWORD not in repr(cog._audit_command_safe.mock_calls)
    authentik.send_recovery_email.assert_called_once_with(
        user_id=42, email_stage="recovery-stage"
    )


async def test_discord_error_cannot_echo_the_password(cog, interaction, caplog):
    interaction.followup.send.side_effect = [RuntimeError(PASSWORD), None]

    await invoke(cog, interaction)

    assert "could not confirm delivery" in reply(interaction)
    assert PASSWORD not in reply(interaction)
    assert PASSWORD not in caplog.text
    assert PASSWORD not in repr(cog._audit_command_safe.mock_calls)


async def test_overlapping_invocations_cannot_issue_a_second_password(
    cog, interaction, authentik
):
    start = asyncio.Event()
    release = asyncio.Event()

    async def hold_reply(*args, **kwargs):
        start.set()
        await release.wait()

    first = Mock(
        guild_id=GUILD_ID,
        user=interaction.user,
        response=AsyncMock(),
        followup=AsyncMock(),
    )
    first.followup.send.side_effect = hold_reply
    task = asyncio.create_task(invoke(cog, first))
    try:
        await asyncio.wait_for(start.wait(), timeout=2)
        await invoke(cog, interaction)
        assert "already in progress" in reply(interaction)
        authentik.set_user_password.assert_called_once()
    finally:
        release.set()
        await task
