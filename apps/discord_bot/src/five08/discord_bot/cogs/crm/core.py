"""
CRM integration cog for the 508.dev Discord bot.

This cog provides commands for interacting with EspoCRM through Discord slash commands.
It allows team members to quickly access CRM data without leaving Discord.
"""

import asyncio
import ast
import io
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime
import re
import secrets
from typing import Any, Literal
from urllib.parse import urlsplit

import discord
import requests
from discord import app_commands
from discord.ext import commands

from five08.discord_bot.config import settings
from five08.clients.authentik import AuthentikAPIError, AuthentikClient
from five08.clients import espo
from five08.clients.docuseal import (
    DocusealAPIError,
    create_member_agreement_submission,
)
from five08.clients.migadu import (
    MigaduAPIError,
    MigaduClient,
    MigaduMailboxCreateRequest,
    normalize_migadu_mailbox_domain,
)
from five08.clients.outline import OutlineAPIError
from five08.document_text import document_file_extension, extract_document_text
from five08.crm_normalization import (
    format_seniority_label as shared_format_seniority_label,
    normalized_website_identity_key,
    normalize_roles,
    normalize_website_url,
)
from five08.resume_extractor import (
    ResumeExtractedProfile,
    ResumeProfileExtractor,
    is_reserved_resume_name_token,
    normalize_resume_name_token,
)
from five08.resume_profile_processor import (
    ResumeProcessorConfig,
    ResumeProfileProcessor,
)
from five08.newsletter_sync import (
    format_newsletter_sync_warning,
    sync_newsletter_contacts,
)
from five08.onboarding import mark_onboarder_assigned
from five08.redaction import redact_email_addresses
from five08.skills import normalize_skill, normalize_skill_list
from five08.discord_bot.utils.audit import DiscordAuditCogMixin
from five08.discord_bot.utils.role_decorators import (
    require_role,
    check_user_roles_with_hierarchy,
)
from five08.tls import default_ca_bundle_path
from five08.wiki_editing.assertions import (
    WIKI_ASSERTION_HEADER,
    create_wiki_action_assertion,
)
from five08.job_match import (
    DISCORD_ROLES_NEVER_SUGGEST,
    suggest_technical_discord_roles,
    suggest_locality_discord_roles,
)
from five08.audit import (
    get_discord_user_id_for_contact,
    upsert_person_discord_link,
)

logger = logging.getLogger(__name__)

ID_VERIFIED_AT_FIELD = "cIdVerifiedAt"
ID_VERIFIED_BY_FIELD = "cIdVerifiedBy"
ID_VERIFIED_TYPE_FIELD = "cVerifiedIdType"
MEMBER_AGREEMENT_SIGNED_AT_FIELD = "cMemberAgreementSignedAt"
ONBOARDING_STATUS_FIELD = "cOnboardingState"
ONBOARDER_FIELD = "cOnboarder"
SSO_ID_FIELD = "cSsoID"
SSO_PASSWORD_RESET_ACTION = "crm.reset_sso_password"
_DISCORD_ROLES_PROTECTED_FROM_APPLY: frozenset[str] = frozenset(
    {"Member", "Admin", "Steering Committee", "Workflows Engineer"}
)
_DISCORD_ROLES_PROTECTED_FROM_APPLY_CASEFOLDED: frozenset[str] = frozenset(
    name.casefold() for name in _DISCORD_ROLES_PROTECTED_FROM_APPLY
)
EXCLUDED_ONBOARDING_STATES = frozenset({"onboarded", "waitlist", "rejected"})
ONBOARDING_QUEUE_MAX_SIZE = 200
ONBOARDING_QUEUE_PAGE_SIZE = 1
ESPO_DATE_FORMAT = "%Y-%m-%d"
ESPO_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"
LINKEDIN_FIELD = "cLinkedIn"
EspoClient = espo.EspoClient
EspoAPI = EspoClient
EspoAPIError = espo.EspoAPIError


@dataclass(frozen=True, slots=True)
class SSOProvisioningResult:
    """Result from creating or linking one Authentik SSO user."""

    contact_id: str
    contact_name: str
    username: str
    email: str
    user_id: int
    created: bool
    freshly_created: bool
    recovered_existing_after_create_error: bool
    crm_updated: bool
    recovery_email_error: str | None


class SSOProvisioningPartialError(RuntimeError):
    """Raised when Authentik succeeded but a later local/CRM step failed."""

    def __init__(
        self,
        message: str,
        *,
        partial_user_id: int | None,
        partial_success: str,
    ) -> None:
        super().__init__(message)
        self.partial_user_id = partial_user_id
        self.partial_success = partial_success


class MailboxProvisioningPartialError(RuntimeError):
    """Raised when Migadu created a mailbox but a later local/CRM step failed."""

    def __init__(
        self,
        message: str,
        *,
        mailbox_email: str,
        partial_success: str,
        newsletter_error: str | None = None,
    ) -> None:
        super().__init__(message)
        self.mailbox_email = mailbox_email
        self.partial_success = partial_success
        self.newsletter_error = newsletter_error


class OutlineInvitationPreflightError(OutlineAPIError):
    """The backend could not guarantee the required invite before writes."""


@dataclass(frozen=True, slots=True)
class MailboxProvisioningResult:
    """Result from creating or reusing one 508 mailbox."""

    email: str
    created: bool
    crm_updated: bool
    backup_email: str
    newsletter_error: str | None = None


@dataclass(frozen=True, slots=True)
class UserAccountsProvisioningResult:
    """Combined account provisioning result for Discord output."""

    contact_id: str
    contact_name: str
    email: str
    mailbox: MailboxProvisioningResult
    sso: SSOProvisioningResult
    outline_invited: bool


def _format_seniority_label(value: str | None) -> str:
    return shared_format_seniority_label(value) or "Unknown"


def _extract_parsed_seniority(extracted_profile: Any) -> str | None:
    raw_value: Any = None
    if isinstance(extracted_profile, dict):
        raw_value = extracted_profile.get("seniority_level")
    else:
        raw_value = getattr(extracted_profile, "seniority_level", None)
    if raw_value is None:
        return None
    normalized = str(raw_value).strip()
    if not normalized:
        return None
    if normalized.lower() == "unknown":
        return None
    return normalized


def _truncate_component_placeholder(value: str, *, limit: int = 150) -> str:
    if len(value) <= limit:
        return value
    if limit <= 3:
        return value[:limit]
    return value[: limit - 3] + "..."


def _truncate_component_label(value: str, *, limit: int = 80) -> str:
    if len(value) <= limit:
        return value
    if limit <= 3:
        return value[:limit]
    return value[: limit - 3].rstrip() + "..."


def _format_reprocess_profile_button_label(
    contact_name: str, *, has_resume: bool, has_profile_sources: bool
) -> str:
    if has_resume or has_profile_sources:
        return _truncate_component_label(contact_name)
    prefix = "Upload Resume: "
    return prefix + _truncate_component_label(
        contact_name,
        limit=max(1, 80 - len(prefix)),
    )


class ResumeButtonView(discord.ui.View):
    """View containing resume download buttons for contact search results."""

    def __init__(self) -> None:
        super().__init__(timeout=300)  # 5 minute timeout

    def add_resume_button(self, contact_name: str, resume_id: str) -> None:
        """Add a resume download button for a contact."""
        if len(self.children) >= 5:  # Discord limit of 5 buttons per row
            return

        button = ResumeDownloadButton(contact_name, resume_id)
        self.add_item(button)


class ResumeDownloadButton(discord.ui.Button[discord.ui.View]):
    """Button for downloading a specific contact's resume."""

    def __init__(self, contact_name: str, resume_id: str) -> None:
        self.contact_name = contact_name
        self.resume_id = resume_id

        # Truncate long names for button label
        label = f"📄 Resume: {contact_name}"
        if len(label) > 80:  # Discord button label limit
            # Account for "📄 Resume: " (11 chars) + "..." (3 chars) = 14 chars
            max_name_length = 80 - 14
            label = f"📄 Resume: {contact_name[:max_name_length]}..."

        super().__init__(
            label=label,
            style=discord.ButtonStyle.secondary,
            custom_id=f"resume_{resume_id}",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        """Handle resume download button click."""
        try:
            # Get the CRM cog to access the API
            cog = interaction.client.get_cog("CRMCog")  # type: ignore[attr-defined]
            if not cog:
                await interaction.response.send_message(
                    "❌ CRM functionality not available.", ephemeral=True
                )
                return

            # Check if user has Member role
            if not cog._check_member_role(interaction):
                cog._audit_command(
                    interaction=interaction,
                    action="crm.resume_download_button",
                    result="denied",
                    metadata={"reason": "missing_member_role"},
                    resource_type="discord_ui_action",
                    resource_id=self.resume_id,
                )
                await interaction.response.send_message(
                    "❌ You must have the Member role to download resumes.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=True)

            # Use shared download method
            download_ok = await cog._download_and_send_resume(
                interaction, self.contact_name, self.resume_id
            )
            cog._audit_command(
                interaction=interaction,
                action="crm.resume_download_button",
                result="success" if download_ok else "error",
                metadata={"contact_name": self.contact_name},
                resource_type="crm_contact",
                resource_id=self.resume_id,
            )

        except Exception as e:
            logger.error(f"Unexpected error in resume button callback: {e}")
            if "cog" in locals() and cog:
                cog._audit_command(
                    interaction=interaction,
                    action="crm.resume_download_button",
                    result="error",
                    metadata={"error": str(e)},
                    resource_type="discord_ui_action",
                    resource_id=self.resume_id,
                )
            await interaction.followup.send(
                "❌ An unexpected error occurred while downloading the resume.",
                ephemeral=True,
            )


class ContactSelectionView(discord.ui.View):
    """View containing contact selection buttons for Discord linking."""

    def __init__(self, user: discord.Member, search_term: str) -> None:
        super().__init__(timeout=300)  # 5 minute timeout
        self.user = user
        self.search_term = search_term

    def add_contact_button(self, contact: dict[str, Any]) -> None:
        """Add a contact selection button."""
        if len(self.children) >= 5:  # Discord limit of 5 buttons per row
            return

        button = ContactSelectionButton(contact, self.user)
        self.add_item(button)


class ContactSelectionButton(discord.ui.Button[ContactSelectionView]):
    """Button for selecting a contact to link to Discord user."""

    def __init__(self, contact: dict[str, Any], user: discord.Member) -> None:
        # Create button label from contact name (truncate if too long)
        contact_name = contact.get("name", "Unknown")
        label = contact_name[:80] if len(contact_name) > 80 else contact_name

        super().__init__(style=discord.ButtonStyle.primary, label=label, emoji="🔗")
        self.contact = contact
        self.user = user

    async def callback(self, interaction: discord.Interaction) -> None:
        """Handle contact selection and perform the Discord linking."""
        try:
            # Check if user has required role
            if not hasattr(
                interaction.user, "roles"
            ) or not check_user_roles_with_hierarchy(
                interaction.user.roles, ["Steering Committee"]
            ):
                await interaction.response.send_message(
                    "❌ You must have Steering Committee role or higher to use this command.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=True)

            # Get the CRM cog to perform the linking
            if not self.view:
                await interaction.followup.send("❌ View not found.", ephemeral=True)
                return

            from discord.ext import commands

            bot = interaction.client
            assert isinstance(bot, commands.Bot)
            cog = bot.get_cog("CRMCog")
            if not cog or not isinstance(cog, CRMCog):
                await interaction.followup.send("❌ CRM cog not found.", ephemeral=True)
                return

            # Perform the Discord linking
            success = await cog._perform_discord_linking(
                interaction, self.user, self.contact
            )

            if success and self.view:
                # Disable all buttons in the view
                for item in self.view.children:
                    if isinstance(item, discord.ui.Button):
                        item.disabled = True

                # Update the original message to show selection was made
                embed = discord.Embed(
                    title="✅ Contact Selected",
                    description=f"Selected **{self.contact.get('name', 'Unknown')}** for linking.",
                    color=0x00FF00,
                )

                # Edit the original message with disabled buttons
                if interaction.message:
                    try:
                        await interaction.message.edit(embed=embed, view=self.view)
                    except discord.NotFound:
                        # Message was deleted or not found, ignore this error
                        logger.debug(
                            "Original message not found when trying to update button view"
                        )
                    except discord.HTTPException as e:
                        # Other Discord API errors
                        logger.warning(f"Failed to update original message: {e}")

        except Exception as e:
            logger.error(f"Error in contact selection callback: {e}")
            await interaction.followup.send(
                "❌ An error occurred while linking the contact.",
                ephemeral=True,
            )


class RequesterContactSelectionView(discord.ui.View):
    """Base view for requester-scoped CRM contact selections."""

    button_cls: type["RequesterContactSelectionButton"]
    timeout_log_message = "Failed to disable contact selection view: %s"

    def __init__(
        self,
        crm_cog: "CRMCog",
        requester_id: int,
        search_term: str | None = None,
    ) -> None:
        super().__init__(timeout=300)
        self.crm_cog = crm_cog
        self.requester_id = requester_id
        self.search_term = search_term or ""
        self._message: discord.Message | None = None
        self._selection_started = False

    def add_contact_button(self, contact: dict[str, Any]) -> None:
        """Add a contact selection button."""
        if len(self.children) >= 5:
            return
        self.add_item(self.create_contact_button(contact))

    def create_contact_button(
        self, contact: dict[str, Any]
    ) -> "RequesterContactSelectionButton":
        """Build the button for one contact."""
        return self.button_cls(contact=contact, requester_id=self.requester_id)

    def set_message(self, message: discord.Message | None) -> None:
        """Store the sent message so timeout can disable its controls."""
        self._message = message

    def try_start_selection(self) -> bool:
        """Mark this view as processing one selection if it has not started."""
        if self._selection_started:
            return False
        self._selection_started = True
        return True

    def disable_controls(self) -> None:
        """Disable all controls in the view."""
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True

    def enable_controls(self) -> None:
        """Re-enable all controls in the view."""
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = False

    def reset_selection_state(self) -> None:
        """Allow another selection attempt after a failed callback."""
        self._selection_started = False
        self.enable_controls()

    async def edit_selection_message(
        self, interaction: discord.Interaction, *, log_message: str
    ) -> None:
        """Update the original Discord message after controls change."""
        if interaction.message:
            try:
                await interaction.message.edit(view=self)
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                logger.warning(log_message, exc)

    async def on_timeout(self) -> None:
        """Disable controls when the selection times out and update the message."""
        self.disable_controls()
        if self._message:
            try:
                await self._message.edit(view=self)
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                logger.warning(self.timeout_log_message, exc)


class RequesterContactSelectionButton(discord.ui.Button[RequesterContactSelectionView]):
    """Base button for requester-scoped CRM contact selections."""

    emoji_value = "✅"
    style_value = discord.ButtonStyle.primary
    callback_error_log = "Error in contact selection callback: %s"
    callback_error_message = "❌ An error occurred while handling the selection."
    edit_error_log = "Failed to update contact selection view: %s"
    selection_already_processing_message = (
        "⚠️ This selection is already being processed."
    )
    audit_action: str | None = None
    use_selection_lock = False
    disable_before_handle = False
    reset_selection_on_error = True

    def __init__(self, contact: dict[str, Any], requester_id: int) -> None:
        super().__init__(
            style=self.button_style(contact),
            label=self.button_label(contact),
            emoji=self.button_emoji(contact),
        )
        self.contact = contact
        self.requester_id = requester_id

    def button_label(self, contact: dict[str, Any]) -> str:
        """Return the Discord button label for a contact."""
        contact_name = str(contact.get("name", "Unknown"))
        return contact_name[:80] if len(contact_name) > 80 else contact_name

    def button_emoji(self, contact: dict[str, Any]) -> str:
        """Return the Discord button emoji for a contact."""
        return self.emoji_value

    def button_style(self, contact: dict[str, Any]) -> discord.ButtonStyle:
        """Return the Discord button style for a contact."""
        return self.style_value

    async def callback(self, interaction: discord.Interaction) -> None:
        """Validate a contact selection and run the concrete action."""
        try:
            view = self.view
            if not isinstance(view, RequesterContactSelectionView):
                await interaction.response.send_message(
                    "❌ View not found.",
                    ephemeral=True,
                )
                return
            if interaction.user.id != self.requester_id:
                await self.handle_requester_mismatch(interaction, view)
                return
            if self.use_selection_lock and not view.try_start_selection():
                await self.handle_selection_already_processing(interaction, view)
                return

            await interaction.response.defer(ephemeral=True)
            if self.disable_before_handle:
                view.disable_controls()
                await view.edit_selection_message(
                    interaction,
                    log_message=self.edit_error_log,
                )

            await self.handle_selection(interaction, view)

            if not self.disable_before_handle:
                view.disable_controls()
                await view.edit_selection_message(
                    interaction,
                    log_message=self.edit_error_log,
                )
        except Exception as exc:
            logger.error(self.callback_error_log, exc)
            if self.reset_selection_on_error and isinstance(
                self.view, RequesterContactSelectionView
            ):
                self.view.reset_selection_state()
                await self.view.edit_selection_message(
                    interaction,
                    log_message=self.edit_error_log,
                )
            await self.handle_callback_error(interaction, exc)

    def _audit_selection_event(
        self,
        view: RequesterContactSelectionView,
        interaction: discord.Interaction,
        *,
        result: str,
        metadata: dict[str, Any],
    ) -> None:
        if not self.audit_action:
            return
        view.crm_cog._audit_command_safe(
            interaction=interaction,
            action=self.audit_action,
            result=result,
            metadata={
                **metadata,
                "selected_contact_id": str(self.contact.get("id") or ""),
            },
            resource_type="crm_contact",
            resource_id=str(self.contact.get("id") or ""),
        )

    async def handle_requester_mismatch(
        self,
        interaction: discord.Interaction,
        view: RequesterContactSelectionView,
    ) -> None:
        """Handle clicks by a user other than the original requester."""
        self._audit_selection_event(
            interaction=interaction,
            view=view,
            result="denied",
            metadata={"reason": "requester_mismatch"},
        )
        await interaction.response.send_message(
            "❌ Only the command requester can confirm this action.",
            ephemeral=True,
        )

    async def handle_selection_already_processing(
        self,
        interaction: discord.Interaction,
        view: RequesterContactSelectionView,
    ) -> None:
        """Handle duplicate clicks while a selection is already processing."""
        self._audit_selection_event(
            interaction=interaction,
            view=view,
            result="denied",
            metadata={"reason": "selection_already_processing"},
        )
        await interaction.response.send_message(
            self.selection_already_processing_message,
            ephemeral=True,
        )

    async def handle_callback_error(
        self, interaction: discord.Interaction, exc: Exception
    ) -> None:
        """Send a user-facing callback failure message."""
        if isinstance(self.view, RequesterContactSelectionView):
            self._audit_selection_event(
                interaction=interaction,
                view=self.view,
                result="error",
                metadata={
                    "stage": "selection_callback",
                    "error": str(exc),
                },
            )
        if interaction.response.is_done():
            await interaction.followup.send(
                self.callback_error_message,
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                self.callback_error_message,
                ephemeral=True,
            )

    async def handle_selection(
        self,
        interaction: discord.Interaction,
        view: RequesterContactSelectionView,
    ) -> None:
        """Run the concrete CRM action for the selected contact."""
        raise NotImplementedError


class CreateSSOUserSelectionButton(RequesterContactSelectionButton):
    """Button for selecting a contact to continue SSO provisioning."""

    emoji_value = "🔐"
    callback_error_log = "Error in create_sso_user selection callback: %s"
    edit_error_log = "Failed to update SSO user selection view: %s"
    audit_action = "crm.create_sso_user"
    use_selection_lock = True

    async def handle_selection(
        self,
        interaction: discord.Interaction,
        view: RequesterContactSelectionView,
    ) -> None:
        await view.crm_cog._create_or_link_sso_user_for_contact(
            interaction=interaction,
            contact=self.contact,
            search_term=view.search_term,
        )


class CreateSSOUserSelectionView(RequesterContactSelectionView):
    """View containing contact selection buttons for SSO provisioning."""

    button_cls = CreateSSOUserSelectionButton
    timeout_log_message = "Failed to disable create_sso_user selection view: %s"

    def __init__(
        self,
        crm_cog: "CRMCog",
        requester_id: int,
        search_term: str,
        original_interaction: discord.Interaction,
    ) -> None:
        super().__init__(
            crm_cog=crm_cog, requester_id=requester_id, search_term=search_term
        )
        self.original_interaction = original_interaction


class CreateUserAccountsSelectionButton(RequesterContactSelectionButton):
    """Button for selecting a contact to continue all-in-one provisioning."""

    emoji_value = "👤"
    callback_error_log = "Error in create_user_accounts selection callback: %s"
    edit_error_log = "Failed to update create_user_accounts selection view: %s"
    audit_action = "crm.create_user_accounts"
    use_selection_lock = True

    async def handle_selection(
        self,
        interaction: discord.Interaction,
        view: RequesterContactSelectionView,
    ) -> None:
        assert isinstance(view, CreateUserAccountsSelectionView)
        await view.crm_cog._create_user_accounts_for_contact(
            interaction=interaction,
            contact=self.contact,
            search_term=view.search_term,
            mailbox_username=view.mailbox_username,
        )


class CreateUserAccountsSelectionView(RequesterContactSelectionView):
    """View containing contact selection buttons for combined account provisioning."""

    button_cls = CreateUserAccountsSelectionButton
    timeout_log_message = "Failed to disable create_user_accounts selection view: %s"

    def __init__(
        self,
        crm_cog: "CRMCog",
        requester_id: int,
        search_term: str,
        mailbox_username: str,
    ) -> None:
        super().__init__(
            crm_cog=crm_cog, requester_id=requester_id, search_term=search_term
        )
        self.mailbox_username = mailbox_username


class OutlineInviteSelectionButton(RequesterContactSelectionButton):
    """Button for selecting a contact to invite to Outline."""

    emoji_value = "📨"
    callback_error_log = "Error in invite_outline_user selection callback: %s"
    edit_error_log = "Failed to update invite_outline_user selection view: %s"
    audit_action = "crm.invite_outline_user"
    use_selection_lock = True

    async def handle_selection(
        self,
        interaction: discord.Interaction,
        view: RequesterContactSelectionView,
    ) -> None:
        await view.crm_cog._invite_outline_user_for_contact_flow(
            interaction=interaction,
            contact=self.contact,
            search_term=view.search_term,
        )


class OutlineInviteSelectionView(RequesterContactSelectionView):
    """View containing contact selection buttons for Outline invitations."""

    button_cls = OutlineInviteSelectionButton
    timeout_log_message = "Failed to disable invite_outline_user selection view: %s"


class MemberAgreementSelectionButton(RequesterContactSelectionButton):
    """Button for selecting a contact to send the member agreement to."""

    emoji_value = "📄"
    callback_error_log = "Error in send_member_agreement selection callback: %s"
    callback_error_message = "❌ An error occurred while handling the selection."
    edit_error_log = "Failed to update send_member_agreement selection view: %s"
    selection_already_processing_message = (
        "⚠️ This member agreement selection is already being processed."
    )
    audit_action = "crm.send_member_agreement"
    use_selection_lock = True
    disable_before_handle = True
    reset_selection_on_error = False

    async def handle_selection(
        self,
        interaction: discord.Interaction,
        view: RequesterContactSelectionView,
    ) -> None:
        await view.crm_cog._send_member_agreement_for_contact_flow(
            interaction=interaction,
            contact=self.contact,
            search_term=view.search_term,
        )


class MemberAgreementSelectionView(RequesterContactSelectionView):
    """View containing contact selection buttons for member agreements."""

    button_cls = MemberAgreementSelectionButton
    timeout_log_message = "Failed to disable send_member_agreement selection view: %s"


class MarkIdVerifiedSelectionButton(RequesterContactSelectionButton):
    """Button for selecting a contact to mark ID verification on."""

    emoji_value = "✅"
    style_value = discord.ButtonStyle.success
    callback_error_log = "Error in ID verified selection callback: %s"
    callback_error_message = "❌ An error occurred while marking ID verification."
    edit_error_log = "Failed to update ID verification selection view: %s"
    audit_action = "crm.mark_id_verified"
    use_selection_lock = True

    async def handle_selection(
        self,
        interaction: discord.Interaction,
        view: RequesterContactSelectionView,
    ) -> None:
        assert isinstance(view, MarkIdVerifiedSelectionView)
        await view.crm_cog._mark_id_verified_for_contact(
            interaction=interaction,
            contact=self.contact,
            verified_by=view.verified_by,
            verified_at=view.verified_at,
            id_type=view.id_type,
        )


class MarkIdVerifiedSelectionView(RequesterContactSelectionView):
    """View containing contact selection buttons for ID verification."""

    button_cls = MarkIdVerifiedSelectionButton
    timeout_log_message = "Failed to disable ID verification selection view: %s"

    def __init__(
        self,
        crm_cog: "CRMCog",
        requester_id: int,
        verified_by: str,
        verified_at: str,
        id_type: str | None,
    ) -> None:
        super().__init__(crm_cog=crm_cog, requester_id=requester_id)
        self.verified_by = verified_by
        self.verified_at = verified_at
        self.id_type = id_type


class ReprocessResumeSelectionButton(RequesterContactSelectionButton):
    """Button for selecting a contact to reprocess a profile."""

    callback_error_log = "Error in reprocess resume selection callback: %s"
    edit_error_log = "Failed to update reprocess resume selection view: %s"
    audit_action = "crm.reprocess_profile"
    use_selection_lock = True

    def __init__(self, contact: dict[str, Any], requester_id: int) -> None:
        resume_ids = contact.get("resumeIds")
        self.has_resume = isinstance(resume_ids, list) and any(
            str(item).strip() for item in resume_ids
        )
        self.has_profile_sources = CRMCog._contact_has_external_profile_sources(contact)
        super().__init__(contact=contact, requester_id=requester_id)

    def button_label(self, contact: dict[str, Any]) -> str:
        contact_name = str(contact.get("name", "Unknown"))
        return _format_reprocess_profile_button_label(
            contact_name,
            has_resume=self.has_resume,
            has_profile_sources=self.has_profile_sources,
        )

    def button_emoji(self, contact: dict[str, Any]) -> str:
        if self.has_resume or self.has_profile_sources:
            return "🔄"
        return "📤"

    def button_style(self, contact: dict[str, Any]) -> discord.ButtonStyle:
        if self.has_resume or self.has_profile_sources:
            return discord.ButtonStyle.primary
        return discord.ButtonStyle.secondary

    async def handle_selection(
        self,
        interaction: discord.Interaction,
        view: RequesterContactSelectionView,
    ) -> None:
        if self.has_resume or self.has_profile_sources:
            await view.crm_cog._start_resume_reprocess_from_contact(
                interaction=interaction,
                contact=self.contact,
                search_term=view.search_term,
            )
        else:
            await view.crm_cog._prompt_upload_resume_for_contact(
                interaction=interaction,
                contact=self.contact,
                search_term=view.search_term,
            )


class ReprocessResumeSelectionView(RequesterContactSelectionView):
    """View containing contact selection buttons for resume reprocessing."""

    button_cls = ReprocessResumeSelectionButton
    timeout_log_message = "Failed to disable reprocess resume selection view: %s"


class MarkIdVerifiedOverwriteConfirmationView(discord.ui.View):
    """View for confirming overwrite of existing ID verification values."""

    def __init__(
        self,
        crm_cog: "CRMCog",
        interaction: discord.Interaction,
        contact: dict[str, Any],
        verified_by: str,
        verified_at: str,
        id_type: str | None,
    ) -> None:
        super().__init__(timeout=300)  # 5 minute timeout
        self.crm_cog = crm_cog
        self.original_interaction = interaction
        self.contact = contact
        self.verified_by = verified_by
        self.verified_at = verified_at
        self.id_type = id_type
        self.requester_id = interaction.user.id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Allow only the original requester to confirm/cancel."""
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "❌ Only the command requester can confirm this action.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Overwrite", style=discord.ButtonStyle.danger, emoji="⚠️")
    async def confirm_overwrite(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button["MarkIdVerifiedOverwriteConfirmationView"],
    ) -> None:
        """Overwrite existing verification metadata and continue."""
        await interaction.response.defer(ephemeral=True)
        await self.crm_cog._mark_id_verified_for_contact(
            interaction=interaction,
            contact=self.contact,
            verified_by=self.verified_by,
            verified_at=self.verified_at,
            id_type=self.id_type,
            allow_overwrite=True,
        )
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True

        if interaction.message:
            try:
                await interaction.message.edit(view=self)
            except discord.NotFound:
                pass

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, emoji="❌")
    async def cancel_overwrite(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button["MarkIdVerifiedOverwriteConfirmationView"],
    ) -> None:
        """Cancel overwrite and leave contact unchanged."""
        await interaction.response.send_message(
            "✅ ID verification overwrite cancelled. No changes were made.",
            ephemeral=True,
        )
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True

        if interaction.message:
            try:
                await interaction.message.edit(view=self)
            except discord.NotFound:
                pass


class DiscordLinkOverwriteConfirmationView(discord.ui.View):
    """View for confirming Discord link overwrite when the stored ID differs."""

    def __init__(
        self,
        crm_cog: "CRMCog",
        contact: dict[str, Any],
        user: discord.Member,
        requester_id: int,
    ) -> None:
        super().__init__(timeout=300)
        self.crm_cog = crm_cog
        self.contact = contact
        self.user = user
        self.requester_id = requester_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Allow only the original requester to confirm/cancel."""
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "❌ Only the command requester can confirm this action.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Overwrite", style=discord.ButtonStyle.danger, emoji="⚠️")
    async def confirm_overwrite(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button["DiscordLinkOverwriteConfirmationView"],
    ) -> None:
        """Overwrite the existing Discord link."""
        await interaction.response.defer(ephemeral=True)
        await self.crm_cog._perform_discord_linking(
            interaction=interaction,
            user=self.user,
            contact=self.contact,
            allow_overwrite=True,
        )
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True

        if interaction.message:
            try:
                await interaction.message.edit(view=self)
            except discord.NotFound:
                pass

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, emoji="❌")
    async def cancel_overwrite(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button["DiscordLinkOverwriteConfirmationView"],
    ) -> None:
        """Cancel overwrite and leave the contact unchanged."""
        await interaction.response.send_message(
            "✅ Discord link overwrite cancelled. No changes were made.",
            ephemeral=True,
        )
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True

        if interaction.message:
            try:
                await interaction.message.edit(view=self)
            except discord.NotFound:
                pass


class ResumeConfirmationView(discord.ui.View):
    """View for confirming resume upload when duplicate is detected."""

    def __init__(
        self,
        crm_cog: "CRMCog",
        interaction: discord.Interaction,
        file: discord.Attachment,
        contact_id: str,
        contact_name: str,
        existing_resume_id: str,
        overwrite: bool = False,
    ) -> None:
        super().__init__(timeout=300)  # 5 minute timeout
        self.crm_cog = crm_cog
        self.original_interaction = interaction
        self.file = file
        self.contact_id = contact_id
        self.contact_name = contact_name
        self.existing_resume_id = existing_resume_id
        self.overwrite = overwrite

    @discord.ui.button(
        label="Yes, Upload Anyway", style=discord.ButtonStyle.primary, emoji="📄"
    )
    async def confirm_upload(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button["ResumeConfirmationView"],
    ) -> None:
        """Proceed with the upload despite duplicate."""
        await interaction.response.defer(ephemeral=True)

        try:
            # Download file content from Discord
            file_content = await self.file.read()

            # Upload file to EspoCRM
            attachment = self.crm_cog.espo_api.upload_file(
                file_content=file_content,
                filename=self.file.filename,
                related_type="Contact",
                related_id=self.contact_id,
                field="resume",
            )

            attachment_id = attachment.get("id")
            if not attachment_id:
                await interaction.followup.send(
                    "❌ Failed to upload file to CRM.", ephemeral=True
                )
                return

            # Update contact's resume field (use original overwrite setting)
            if await self.crm_cog._update_contact_resume(
                self.contact_id, attachment_id, self.overwrite
            ):
                # Create success embed
                embed = discord.Embed(
                    title="✅ Resume Uploaded Successfully",
                    description="Resume has been uploaded and linked to the contact.",
                    color=0x00FF00,
                )
                embed.add_field(name="👤 Contact", value=self.contact_name, inline=True)
                embed.add_field(name="📄 File", value=self.file.filename, inline=True)
                embed.add_field(
                    name="📁 Size", value=f"{self.file.size / 1024:.1f} KB", inline=True
                )

                # Add CRM link
                profile_url = f"{self.crm_cog.base_url}/#Contact/view/{self.contact_id}"
                embed.add_field(
                    name="🔗 CRM Profile",
                    value=f"[View in CRM]({profile_url})",
                    inline=False,
                )

                await interaction.followup.send(embed=embed, ephemeral=True)

                logger.info(
                    f"Resume uploaded for {self.contact_name} (ID: {self.contact_id}) "
                    f"by {self.original_interaction.user.name}: {self.file.filename}"
                )
            else:
                await interaction.followup.send(
                    "⚠️ File uploaded but failed to link to contact. Please check CRM manually.",
                    ephemeral=True,
                )

        except Exception as e:
            logger.error(f"Error during confirmed resume upload: {e}")
            await interaction.followup.send(
                "❌ An error occurred while uploading the resume.",
                ephemeral=True,
            )

        # Disable all buttons
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True

        # Update the original message
        try:
            if interaction.message:
                await interaction.message.edit(view=self)
        except discord.NotFound:
            pass

    @discord.ui.button(
        label="No, Cancel", style=discord.ButtonStyle.secondary, emoji="❌"
    )
    async def cancel_upload(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button["ResumeConfirmationView"],
    ) -> None:
        """Cancel the upload."""
        await interaction.response.send_message(
            "📄 Resume upload cancelled. No changes were made.", ephemeral=True
        )

        # Disable all buttons
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True

        # Update the original message
        try:
            if interaction.message:
                await interaction.message.edit(view=self)
        except discord.NotFound:
            pass


class ResumeSeniorityOverrideSelect(discord.ui.Select):
    """Select menu for overriding parsed seniority level."""

    def __init__(self, *, parsed_seniority: str) -> None:
        parsed_label = _format_seniority_label(parsed_seniority)
        placeholder = _truncate_component_placeholder(
            f"Override seniority (parsed: {parsed_label})"
        )
        options = [
            discord.SelectOption(label="Junior", value="junior"),
            discord.SelectOption(label="Mid-level", value="midlevel"),
            discord.SelectOption(label="Senior", value="senior"),
            discord.SelectOption(label="Staff", value="staff"),
        ]
        super().__init__(
            placeholder=placeholder,
            min_values=1,
            max_values=1,
            options=options,
            custom_id="resume_seniority_override",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, ResumeUpdateConfirmationView):
            await interaction.response.send_message(
                "❌ Unable to update seniority override.",
                ephemeral=True,
            )
            return

        selected = self.values[0]
        formatted = view._set_seniority_override(selected)
        await interaction.response.send_message(
            f"✅ Seniority override set to `{formatted}`. "
            "Click Confirm Updates to apply.",
            ephemeral=True,
        )


class ResumeEditWebsitesModal(discord.ui.Modal, title="Edit Websites"):
    """Modal for editing proposed website links before confirmation."""

    websites_input: discord.ui.TextInput = discord.ui.TextInput(
        label="Websites (one per line)",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=1000,
    )

    def __init__(self, *, confirmation_view: "ResumeUpdateConfirmationView") -> None:
        super().__init__()
        self.confirmation_view = confirmation_view
        current = confirmation_view.proposed_updates.get("cWebsiteLink")
        if current is None:
            current = confirmation_view.existing_websites
        if isinstance(current, list):
            default = "\n".join(str(u) for u in current if str(u).strip())
        elif isinstance(current, str):
            default = current.strip()
        else:
            default = ""
        self.websites_input.default = default

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        raw = self.websites_input.value or ""
        links = [line.strip() for line in raw.splitlines() if line.strip()]
        submitted_links = self.confirmation_view._normalize_website_links_for_reparse(
            links
        )
        existing_links = self.confirmation_view._normalize_website_links_for_reparse(
            self.confirmation_view.existing_websites
        )
        submitted_keys = {
            normalized_website_identity_key(url)
            for url in submitted_links
            if normalized_website_identity_key(url)
        }
        existing_keys = {
            normalized_website_identity_key(url)
            for url in existing_links
            if normalized_website_identity_key(url)
        }
        if submitted_keys == existing_keys:
            self.confirmation_view.website_edits_override_inferred_candidates = False
            self.confirmation_view.proposed_updates.pop("cWebsiteLink", None)
            count = len(existing_links)
            success_message = (
                f"✅ Websites unchanged at {count} link{'s' if count != 1 else ''}."
            )
        elif submitted_links:
            self.confirmation_view.website_edits_override_inferred_candidates = True
            self.confirmation_view.proposed_updates["cWebsiteLink"] = submitted_links
            count = len(submitted_links)
            success_message = (
                f"✅ Websites updated to {count} link{'s' if count != 1 else ''}."
            )
        else:
            self.confirmation_view.website_edits_override_inferred_candidates = True
            self.confirmation_view.proposed_updates.pop("cWebsiteLink", None)
            count = 0
            success_message = "✅ Websites cleared."
        self.confirmation_view._refresh_website_reparse_candidates()
        await self.confirmation_view._sync_message_view()
        if self.confirmation_view.has_reparse_candidates:
            action_hint = (
                " Click **Reparse With New Sources** to refresh the extraction."
            )
        else:
            action_hint = " Click **Confirm Updates** to apply."
        await interaction.followup.send(
            success_message + action_hint,
            ephemeral=True,
        )


class ResumeEditSocialLinksModal(discord.ui.Modal, title="Edit Social Links"):
    """Modal for editing proposed social links before confirmation."""

    social_links_input: discord.ui.TextInput = discord.ui.TextInput(
        label="Social Links (one per line)",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=1000,
    )

    def __init__(self, *, confirmation_view: "ResumeUpdateConfirmationView") -> None:
        super().__init__()
        self.confirmation_view = confirmation_view
        current = confirmation_view.proposed_updates.get("cSocialLinks", [])
        if isinstance(current, list):
            default = "\n".join(str(u) for u in current if str(u).strip())
        elif isinstance(current, str):
            default = current.strip()
        else:
            default = ""
        self.social_links_input.default = default

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.social_links_input.value or ""
        links = [line.strip() for line in raw.splitlines() if line.strip()]
        if links:
            self.confirmation_view.proposed_updates["cSocialLinks"] = links
        else:
            self.confirmation_view.proposed_updates.pop("cSocialLinks", None)
        count = len(links)
        await interaction.response.send_message(
            f"✅ Social links updated to {count} link{'s' if count != 1 else ''}. "
            "Click **Confirm Updates** to apply.",
            ephemeral=True,
        )


class ResumeEditSkillsModal(discord.ui.Modal, title="Edit Skills"):
    """Modal for editing proposed skills before confirmation."""

    skills_input: discord.ui.TextInput = discord.ui.TextInput(
        label="Skills (one per line, optional :strength)",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=1000,
    )

    def __init__(self, *, confirmation_view: "ResumeUpdateConfirmationView") -> None:
        super().__init__()
        self.confirmation_view = confirmation_view
        default_lines = self._build_default_lines()
        default_text = "\n".join(default_lines)
        max_length = self.skills_input.max_length
        if max_length:
            default_text = default_text[:max_length]
        self.skills_input.default = default_text

    def _build_default_lines(self) -> list[str]:
        skills = self.confirmation_view._normalize_skills_value(
            self.confirmation_view.proposed_updates.get("skills")
        )
        strengths = self.confirmation_view._parse_skill_strengths(
            self.confirmation_view.proposed_updates.get("cSkillAttrs")
        )
        lines: list[str] = []
        seen: set[str] = set()
        for skill in skills:
            key = skill.casefold()
            if key in seen:
                continue
            seen.add(key)
            strength = strengths.get(key)
            if strength is not None:
                lines.append(f"{skill}: {strength}")
            else:
                lines.append(skill)
        for key, strength in strengths.items():
            if key in seen:
                continue
            lines.append(f"{key}: {strength}")
        return lines

    def _parse_skill_lines(self, raw: str) -> tuple[list[str], dict[str, int]]:
        line_tokens = [line.strip() for line in raw.splitlines() if line.strip()]
        flattened = ", ".join(line_tokens)
        parsed_skills, requested_strengths, _invalid = (
            self.confirmation_view.crm_cog._parse_skill_updates(flattened)
        )
        return parsed_skills, requested_strengths

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.skills_input.value or ""
        requested_skills, requested_strengths = self._parse_skill_lines(raw)

        if not requested_skills and not requested_strengths:
            self.confirmation_view.proposed_updates.pop("skills", None)
            self.confirmation_view.proposed_updates.pop("cSkillAttrs", None)
            await interaction.response.send_message(
                "✅ Skills updates cleared. Click **Confirm Updates** to apply.",
                ephemeral=True,
            )
            return

        final_skills = requested_skills

        current_strengths = self.confirmation_view._parse_skill_strengths(
            self.confirmation_view.proposed_updates.get("cSkillAttrs")
        )
        final_strengths: dict[str, int] = {}
        for skill in final_skills:
            key = skill.casefold()
            strength = requested_strengths.get(key)
            if strength is None:
                strength = current_strengths.get(key)
            if strength is not None:
                final_strengths[key] = strength

        if final_skills:
            self.confirmation_view.proposed_updates["skills"] = final_skills
        else:
            self.confirmation_view.proposed_updates.pop("skills", None)

        if final_strengths:
            self.confirmation_view.proposed_updates["cSkillAttrs"] = (
                self.confirmation_view.crm_cog._serialize_skill_attrs(final_strengths)
            )
        else:
            self.confirmation_view.proposed_updates.pop("cSkillAttrs", None)

        count = len(final_skills)
        await interaction.response.send_message(
            f"✅ Skills updated to {count} skill{'s' if count != 1 else ''}. "
            "Click **Confirm Updates** to apply.",
            ephemeral=True,
        )


class ResumeEditRolesModal(discord.ui.Modal, title="Edit Roles"):
    """Modal for editing proposed roles before confirmation."""

    roles_input: discord.ui.TextInput = discord.ui.TextInput(
        label="Roles (one per line)",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=1000,
    )

    def __init__(self, *, confirmation_view: "ResumeUpdateConfirmationView") -> None:
        super().__init__()
        self.confirmation_view = confirmation_view
        normalized = confirmation_view._normalize_roles_value(
            confirmation_view.proposed_updates.get("cRoles")
        )
        default = "\n".join(normalized)
        self.roles_input.default = default

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.roles_input.value or ""
        normalized_roles = normalize_roles(raw)

        if normalized_roles:
            self.confirmation_view.proposed_updates["cRoles"] = normalized_roles
            count = len(normalized_roles)
            await interaction.response.send_message(
                f"✅ Roles updated to {count} role{'s' if count != 1 else ''}. "
                "Click **Confirm Updates** to apply.",
                ephemeral=True,
            )
            return

        self.confirmation_view.proposed_updates.pop("cRoles", None)
        await interaction.response.send_message(
            "✅ Roles updates cleared. Click **Confirm Updates** to apply.",
            ephemeral=True,
        )


class ResumeEditDiscordRolesModal(discord.ui.Modal, title="Edit Discord Roles"):
    """Modal for editing suggested Discord roles before applying."""

    discord_roles_input: discord.ui.TextInput = discord.ui.TextInput(
        label="Discord Roles (one per line)",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=1000,
    )

    def __init__(self, *, confirmation_view: "ResumeUpdateConfirmationView") -> None:
        super().__init__()
        self.confirmation_view = confirmation_view
        self.discord_roles_input.default = "\n".join(
            confirmation_view.discord_role_suggestions
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.discord_roles_input.value or ""
        normalized: list[str] = []
        blocked: list[str] = []
        seen: set[str] = set()
        for role in raw.splitlines():
            role_name = role.strip()
            if not role_name:
                continue
            key = role_name.casefold()
            if key in _DISCORD_ROLES_PROTECTED_FROM_APPLY_CASEFOLDED:
                blocked.append(role_name)
                continue
            if key in seen:
                continue
            seen.add(key)
            normalized.append(role_name)

        self.confirmation_view.discord_role_suggestions = normalized
        for item in self.confirmation_view.children:
            if isinstance(item, ResumeApplyDiscordRolesButton):
                item.disabled = not (
                    self.confirmation_view.can_apply_discord_roles and bool(normalized)
                )

        if normalized:
            count = len(normalized)
            await interaction.response.send_message(
                f"✅ Discord roles updated to {count} role{'s' if count != 1 else ''}.",
                ephemeral=True,
            )
            return

        if blocked:
            protected_roles_text = ", ".join(
                sorted(_DISCORD_ROLES_PROTECTED_FROM_APPLY)
            )
            await interaction.response.send_message(
                "✅ No assignable Discord roles specified. "
                f"Protected roles ({protected_roles_text}) cannot be added.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "✅ Discord role suggestions cleared. Add roles above to enable apply.",
            ephemeral=True,
        )


class ResumeEditLocationModal(discord.ui.Modal, title="Edit Location"):
    """Modal for editing proposed location fields before confirmation."""

    city_input: discord.ui.TextInput = discord.ui.TextInput(
        label="City",
        required=False,
        max_length=100,
    )
    state_input: discord.ui.TextInput = discord.ui.TextInput(
        label="State / Region",
        required=False,
        max_length=100,
    )
    country_input: discord.ui.TextInput = discord.ui.TextInput(
        label="Country",
        required=False,
        max_length=100,
    )
    timezone_input: discord.ui.TextInput = discord.ui.TextInput(
        label="Timezone",
        required=False,
        max_length=100,
    )

    def __init__(self, *, confirmation_view: "ResumeUpdateConfirmationView") -> None:
        super().__init__()
        self.confirmation_view = confirmation_view
        self.city_input.default = str(
            confirmation_view.proposed_updates.get("addressCity") or ""
        ).strip()
        self.state_input.default = str(
            confirmation_view.proposed_updates.get("addressState") or ""
        ).strip()
        self.country_input.default = str(
            confirmation_view.proposed_updates.get("addressCountry") or ""
        ).strip()
        self.timezone_input.default = str(
            confirmation_view.proposed_updates.get("cTimezone") or ""
        ).strip()

    async def on_submit(self, interaction: discord.Interaction) -> None:
        from five08.crm_normalization import (
            normalize_city,
            normalize_country,
            normalize_state,
            normalize_timezone,
        )

        raw_city = (self.city_input.value or "").strip()
        raw_state = (self.state_input.value or "").strip()
        raw_country = (self.country_input.value or "").strip()
        raw_timezone = (self.timezone_input.value or "").strip()

        city = normalize_city(raw_city) if raw_city else None
        state = normalize_state(raw_state) if raw_state else None
        country = normalize_country(raw_country) if raw_country else None
        timezone = normalize_timezone(raw_timezone) if raw_timezone else None
        if raw_timezone and not timezone:
            timezone = self.confirmation_view.crm_cog._LOCATION_TIMEZONE_ABBREV_MAP.get(
                raw_timezone.upper()
            )

        invalid_fields: list[str] = []
        if raw_city and not city:
            invalid_fields.append("City")
        if raw_state and not state:
            invalid_fields.append("State / Region")
        if raw_country and not country:
            invalid_fields.append("Country")
        if raw_timezone and not timezone:
            invalid_fields.append("Timezone")

        if invalid_fields:
            invalid_list = ", ".join(f"`{field}`" for field in invalid_fields)
            await interaction.response.send_message(
                f"❌ Invalid location fields: {invalid_list}.",
                ephemeral=True,
            )
            return

        updates = self.confirmation_view.proposed_updates
        if city:
            updates["addressCity"] = city
        else:
            updates.pop("addressCity", None)
        if state:
            updates["addressState"] = state
        else:
            updates.pop("addressState", None)
        if country:
            updates["addressCountry"] = country
        else:
            updates.pop("addressCountry", None)
        if timezone:
            updates["cTimezone"] = timezone
        else:
            updates.pop("cTimezone", None)

        summary = self.confirmation_view._format_location_summary(updates)
        if summary == "None":
            message = "✅ Location updates cleared. Click **Confirm Updates** to apply."
        else:
            message = (
                f"✅ Location updated to `{summary}`. "
                "Click **Confirm Updates** to apply."
            )
        await interaction.response.send_message(message, ephemeral=True)


class ResumeEditWebsitesButton(discord.ui.Button["ResumeUpdateConfirmationView"]):
    """Button that opens the Edit Websites modal."""

    def __init__(self) -> None:
        super().__init__(
            label="Edit Websites",
            style=discord.ButtonStyle.secondary,
            custom_id="resume_edit_websites",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, ResumeUpdateConfirmationView):
            await interaction.response.send_message(
                "❌ Unable to edit websites.", ephemeral=True
            )
            return
        await interaction.response.send_modal(
            ResumeEditWebsitesModal(confirmation_view=view)
        )


class ResumeEditSocialLinksButton(discord.ui.Button["ResumeUpdateConfirmationView"]):
    """Button that opens the Edit Social Links modal."""

    def __init__(self) -> None:
        super().__init__(
            label="Edit Social Links",
            style=discord.ButtonStyle.secondary,
            custom_id="resume_edit_social_links",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, ResumeUpdateConfirmationView):
            await interaction.response.send_message(
                "❌ Unable to edit social links.", ephemeral=True
            )
            return
        await interaction.response.send_modal(
            ResumeEditSocialLinksModal(confirmation_view=view)
        )


class ResumeEditSkillsButton(discord.ui.Button["ResumeUpdateConfirmationView"]):
    """Button that opens the Edit Skills modal."""

    def __init__(self) -> None:
        super().__init__(
            label="Edit Skills",
            style=discord.ButtonStyle.secondary,
            custom_id="resume_edit_skills",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, ResumeUpdateConfirmationView):
            await interaction.response.send_message(
                "❌ Unable to edit skills.", ephemeral=True
            )
            return
        await interaction.response.send_modal(
            ResumeEditSkillsModal(confirmation_view=view)
        )


class ResumeEditRolesButton(discord.ui.Button["ResumeUpdateConfirmationView"]):
    """Button that opens the Edit Roles modal."""

    def __init__(self) -> None:
        super().__init__(
            label="Edit Roles",
            style=discord.ButtonStyle.secondary,
            custom_id="resume_edit_roles",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, ResumeUpdateConfirmationView):
            await interaction.response.send_message(
                "❌ Unable to edit roles.", ephemeral=True
            )
            return
        await interaction.response.send_modal(
            ResumeEditRolesModal(confirmation_view=view)
        )


class ResumeEditDiscordRolesButton(discord.ui.Button["ResumeUpdateConfirmationView"]):
    """Button that opens the Discord role editor modal."""

    def __init__(self) -> None:
        super().__init__(
            label="Edit Discord Roles",
            style=discord.ButtonStyle.secondary,
            custom_id="resume_edit_discord_roles",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, ResumeUpdateConfirmationView):
            await interaction.response.send_message(
                "❌ Unable to edit Discord roles.", ephemeral=True
            )
            return
        await interaction.response.send_modal(
            ResumeEditDiscordRolesModal(confirmation_view=view)
        )


class ResumeApplyDiscordRolesButton(discord.ui.Button["ResumeUpdateConfirmationView"]):
    """Button that applies suggested Discord roles to the linked member."""

    def __init__(self, *, disabled: bool = False) -> None:
        super().__init__(
            label="Apply Discord Roles",
            style=discord.ButtonStyle.success,
            custom_id="resume_apply_discord_roles",
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, ResumeUpdateConfirmationView):
            await interaction.response.send_message(
                "❌ Unable to apply Discord roles.", ephemeral=True
            )
            return

        target_user_id_raw: str | None = None

        def _audit_apply_roles_event(
            result: str,
            stage: str,
            metadata: dict[str, Any] | None = None,
        ) -> None:
            view.crm_cog._audit_command_safe(
                interaction=interaction,
                action="apply_discord_roles",
                result=result,
                metadata={
                    "contact_id": view.contact_id,
                    "action_by_user_id": str(interaction.user.id),
                    "target_user_id": target_user_id_raw,
                    "stage": stage,
                    **(metadata or {}),
                },
                resource_type="crm_contact",
                resource_id=view.contact_id,
            )

        if not view.can_apply_discord_roles:
            _audit_apply_roles_event(
                "denied",
                "missing_linked_user",
                {"reason": "button_disabled_for_role_application"},
            )
            await interaction.response.send_message(
                "❌ Discord roles can only be applied after linking this contact to a Discord user.",
                ephemeral=True,
            )
            return

        if not interaction.guild:
            await interaction.response.send_message(
                "❌ Discord roles can only be managed inside a server.",
                ephemeral=True,
            )
            _audit_apply_roles_event(
                "denied",
                "missing_guild",
                {"reason": "callback must be used in guild context"},
            )
            return

        target_user_id = view.discord_role_target_user_id
        if not target_user_id and isinstance(view.link_discord, dict):
            target_user_id = view.link_discord.get("user_id")
        target_user_id_raw = target_user_id
        if not target_user_id:
            await interaction.response.send_message(
                "❌ No linked Discord user found for role assignment.",
                ephemeral=True,
            )
            _audit_apply_roles_event(
                "denied",
                "missing_linked_user",
                {"reason": "no_linked_discord_user"},
            )
            return

        try:
            target_user_id_int = int(target_user_id)
        except (TypeError, ValueError):
            await interaction.response.send_message(
                "❌ Invalid linked Discord user ID.", ephemeral=True
            )
            _audit_apply_roles_event(
                "error",
                "invalid_target_user_id",
                {
                    "reason": "invalid_linked_discord_user_id",
                    "value": str(target_user_id),
                },
            )
            return

        target_member = interaction.guild.get_member(target_user_id_int)
        if not target_member:
            try:
                target_member = await interaction.guild.fetch_member(target_user_id_int)
            except Exception:
                target_member = None
        if not target_member:
            await interaction.response.send_message(
                "❌ Linked Discord user is not in this server.",
                ephemeral=True,
            )
            _audit_apply_roles_event(
                "denied",
                "target_not_in_server",
                {"reason": "member_not_in_guild"},
            )
            return

        bot_member = interaction.guild.me
        if not bot_member:
            await interaction.response.send_message(
                "❌ Unable to resolve bot member for role validation.",
                ephemeral=True,
            )
            _audit_apply_roles_event(
                "error",
                "missing_bot_member",
                {"reason": "bot_member_unresolved"},
            )
            return

        if not bot_member.guild_permissions.manage_roles:
            await interaction.response.send_message(
                "❌ Bot missing **Manage Roles** permission.",
                ephemeral=True,
            )
            _audit_apply_roles_event(
                "error",
                "missing_manage_roles_permission",
                {"reason": "manage_roles_permission_missing"},
            )
            return

        if not (bot_member.top_role > target_member.top_role):
            await interaction.response.send_message(
                "❌ Bot role position is not high enough to edit this member.",
                ephemeral=True,
            )
            _audit_apply_roles_event(
                "denied",
                "bot_role_too_low",
                {"reason": "hierarchy_check_failed"},
            )
            return

        suggested_roles = view.discord_role_suggestions
        if not suggested_roles:
            await interaction.response.send_message(
                "ℹ️ No Discord role suggestions to apply.",
                ephemeral=True,
            )
            _audit_apply_roles_event(
                "denied",
                "no_suggestions",
                {"reason": "no_discord_role_suggestions"},
            )
            return

        guild_roles: list[discord.Role] = list(interaction.guild.roles)
        name_to_role: dict[str, discord.Role] = {
            role.name: role for role in guild_roles
        }
        existing = {role.name for role in target_member.roles}

        role_add: list[discord.Role] = []
        already_assigned: list[str] = []
        missing: list[str] = []
        blocked: list[str] = []
        protected: list[str] = []
        for role_name in suggested_roles:
            if role_name.casefold() in _DISCORD_ROLES_PROTECTED_FROM_APPLY_CASEFOLDED:
                protected.append(role_name)
                continue
            if role_name in existing:
                already_assigned.append(role_name)
                continue
            role = name_to_role.get(role_name)
            if not role:
                missing.append(role_name)
                continue
            if not (bot_member.top_role > role):
                blocked.append(role_name)
                continue
            role_add.append(role)

        if (
            not role_add
            and not already_assigned
            and not protected
            and not missing
            and not blocked
        ):
            await interaction.response.send_message(
                "⚠️ None of the suggested roles are assignable right now.",
                ephemeral=True,
            )
            _audit_apply_roles_event(
                "denied",
                "no_assignable_roles",
                {"reason": "all_suggestions_filtered", "suggestions": suggested_roles},
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            if role_add:
                await target_member.add_roles(
                    *role_add,
                    reason=(
                        f"Resume role suggestions applied via bot for "
                        f"contact {view.contact_id}"
                    ),
                )
        except discord.HTTPException as exc:
            logger.error(
                "Failed to apply Discord roles for contact_id=%s user=%s: %s",
                view.contact_id,
                target_user_id_int,
                exc,
            )
            await interaction.followup.send(
                "⚠️ Failed to apply Discord roles. Verify bot permissions and try again.",
                ephemeral=True,
            )
            _audit_apply_roles_event(
                "error",
                "role_apply_failed",
                {
                    "reason": "discord_http_exception",
                    "error": str(exc),
                    "roles_requested": [role.name for role in role_add],
                },
            )
            return

        if role_add:
            for item in view.children:
                if isinstance(item, ResumeApplyDiscordRolesButton):
                    item.disabled = True

            if interaction.message:
                try:
                    await interaction.message.edit(view=view)
                except discord.HTTPException as exc:
                    logger.warning("Failed to update role apply button: %s", exc)

        summary_lines: list[str] = []
        if role_add:
            summary_lines.append(
                f"✅ Applied: {', '.join(role.name for role in role_add)}"
            )
        else:
            summary_lines.append("✅ No new roles to apply.")
        if already_assigned:
            summary_lines.append(f"Already present: {', '.join(already_assigned)}")
        if missing:
            summary_lines.append(f"Not found: {', '.join(missing)}")
        if blocked:
            summary_lines.append(f"Blocked by hierarchy: {', '.join(blocked)}")
        if protected:
            summary_lines.append(f"Protected roles blocked: {', '.join(protected)}")

        await interaction.followup.send(
            "\n".join(summary_lines),
            ephemeral=True,
        )
        _audit_apply_roles_event(
            "success",
            "apply_complete",
            {
                "applied": [role.name for role in role_add],
                "already_assigned": already_assigned,
                "missing": missing,
                "blocked": blocked,
                "protected": protected,
                "summary": "\n".join(summary_lines),
            },
        )


class ResumeEditLocationButton(discord.ui.Button["ResumeUpdateConfirmationView"]):
    """Button that opens the Edit Location modal."""

    def __init__(self) -> None:
        super().__init__(
            label="Edit Location",
            style=discord.ButtonStyle.secondary,
            custom_id="resume_edit_location",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, ResumeUpdateConfirmationView):
            await interaction.response.send_message(
                "❌ Unable to edit location.", ephemeral=True
            )
            return
        await interaction.response.send_modal(
            ResumeEditLocationModal(confirmation_view=view)
        )


class ResumeConfirmInferredWebsitesButton(
    discord.ui.Button["ResumeUpdateConfirmationView"]
):
    """Button that re-runs extraction using newly confirmed external sources."""

    def __init__(self) -> None:
        super().__init__(
            label="Reparse With New Sources",
            style=discord.ButtonStyle.primary,
            custom_id="resume_reparse_with_websites",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, ResumeUpdateConfirmationView):
            await interaction.response.send_message(
                "❌ Unable to confirm inferred websites.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        link_member = view.link_member
        if (
            link_member is None
            and interaction.guild is not None
            and isinstance(view.link_discord, dict)
        ):
            user_id = str(view.link_discord.get("user_id", "")).strip()
            if user_id.isdigit():
                link_member = interaction.guild.get_member(int(user_id))
        reparse_succeeded = await view.crm_cog._run_resume_extract_and_preview(
            interaction=interaction,
            contact_id=view.contact_id,
            contact_name=view.contact_name,
            attachment_id=view.attachment_id,
            filename=view.filename,
            link_member=link_member,
            action=view.preview_action,
            status_message=(
                "🔄 Re-running profile extraction with confirmed profile-source content..."
            ),
            confirmed_personal_websites=view.website_reparse_candidates,
            confirmed_github_usernames=view.github_reparse_candidates,
            link_discord_payload=view.link_discord,
        )
        if not reparse_succeeded:
            return
        for item in view.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if interaction.message:
            try:
                await interaction.message.edit(view=view)
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                logger.warning("Failed to update confirmation view: %s", exc)


class ResumeUpdateConfirmationView(discord.ui.View):
    """Confirm extracted profile updates before writing to CRM."""

    _EMBED_FIELD_LIMIT = 1024
    _APPLIED_VALUE_LIMIT = 150
    _APPLIED_FIELD_TOTAL_LIMIT = 900

    _FIELD_LABELS: dict[str, str] = {
        "emailAddress": "Email Address",
        "emailAddressData": "Email Address",
        "cRoles": "Roles",
        "cGitHubUsername": "GitHub",
        "description": "Description",
        "phoneNumber": "Phone",
        "skills": "Skills",
        "cSkillAttrs": "Skill Strengths",
        "cWebsiteLink": "Website",
        "cSocialLinks": "Social Links",
        "cSeniority": "Seniority",
        "addressCity": "City",
        "addressState": "State",
        "addressCountry": "Country",
        "cTimezone": "Timezone",
        "location": "Location",
        "cDiscordUserID": "Discord User ID",
        "cDiscordUsername": "Discord Username",
    }
    _LOCATION_FIELDS = frozenset(
        {"addressCity", "addressState", "addressCountry", "cTimezone"}
    )

    def __init__(
        self,
        *,
        crm_cog: "CRMCog",
        requester_id: int,
        contact_id: str,
        contact_name: str,
        proposed_updates: dict[str, Any],
        attachment_id: str = "",
        filename: str = "",
        link_discord: dict[str, str] | None = None,
        link_member: discord.Member | None = None,
        preview_action: str = "crm.upload_resume",
        parsed_seniority: str | None = None,
        existing_websites: list[str] | None = None,
        source_enrichments: list[dict[str, Any]] | None = None,
        preview_result: dict[str, Any] | None = None,
        discord_role_suggestions: list[str] | None = None,
        discord_role_target_user_id: str | None = None,
        can_apply_discord_roles: bool = False,
    ) -> None:
        super().__init__(timeout=300)
        self.crm_cog = crm_cog
        self.requester_id = requester_id
        self.contact_id = contact_id
        self.contact_name = contact_name
        self.attachment_id = attachment_id
        self.filename = filename
        self.proposed_updates = proposed_updates
        self.link_discord = link_discord
        self.link_member = link_member
        self.preview_action = preview_action
        self.parsed_seniority = parsed_seniority
        self.existing_websites = existing_websites or []
        self.source_enrichments = source_enrichments or []
        self.preview_result = dict(preview_result or {})
        self.discord_role_target_user_id = discord_role_target_user_id
        self.can_apply_discord_roles = bool(
            can_apply_discord_roles
            or discord_role_target_user_id
            or (isinstance(link_discord, dict) and bool(link_discord.get("user_id")))
        )
        self.discord_role_suggestions = list(
            dict.fromkeys(discord_role_suggestions or [])
        )
        self.preview_message: discord.Message | discord.WebhookMessage | None = None
        self.preview_embeds: list[discord.Embed] = []
        self.website_reparse_candidates: list[str] = []
        self.github_reparse_candidates: list[str] = []
        self.website_edits_override_inferred_candidates = False
        self.seniority_override: str | None = None
        self.current_field_values = self._extract_current_field_values()

        self._refresh_website_reparse_candidates()
        self.add_item(ResumeEditWebsitesButton())
        if proposed_updates.get("cSocialLinks"):
            self.add_item(ResumeEditSocialLinksButton())
        if proposed_updates.get("skills") or proposed_updates.get("cSkillAttrs"):
            self.add_item(ResumeEditSkillsButton())
        if proposed_updates.get("cRoles"):
            self.add_item(ResumeEditRolesButton())
        if self.discord_role_suggestions:
            self.add_item(ResumeEditDiscordRolesButton())
            self.add_item(
                ResumeApplyDiscordRolesButton(disabled=not self.can_apply_discord_roles)
            )
        self.add_item(ResumeEditLocationButton())

        if parsed_seniority:
            self.add_item(
                ResumeSeniorityOverrideSelect(
                    parsed_seniority=parsed_seniority,
                )
            )

    @staticmethod
    def _normalize_website_links_for_reparse(value: Any) -> list[str]:
        if isinstance(value, str):
            raw_values = [item.strip() for item in value.split(",") if item.strip()]
        elif isinstance(value, (list, tuple, set)):
            raw_values = [str(item).strip() for item in value if str(item).strip()]
        else:
            raw_values = []

        normalized: list[str] = []
        seen: set[str] = set()
        for raw_value in raw_values:
            normalized_url = normalize_website_url(raw_value, allow_scheme_less=True)
            if not normalized_url:
                continue
            identity_key = normalized_website_identity_key(normalized_url)
            if not identity_key or identity_key in seen:
                continue
            seen.add(identity_key)
            normalized.append(normalized_url)
        return normalized

    def _current_inferred_reparse_websites(self) -> list[str]:
        return [
            str(item.get("url", "")).strip()
            for item in self.source_enrichments
            if isinstance(item, dict)
            and str(item.get("label", "")).strip().casefold() == "personal website"
            and str(item.get("status", "")).strip().casefold() == "confirmation_needed"
            and str(item.get("url", "")).strip()
        ]

    @staticmethod
    def _normalize_github_usernames_for_reparse(value: Any) -> list[str]:
        if isinstance(value, str):
            raw_values = [item.strip() for item in value.split(",") if item.strip()]
        elif isinstance(value, (list, tuple, set)):
            raw_values = [str(item).strip() for item in value if str(item).strip()]
        else:
            raw_values = []

        normalized: list[str] = []
        seen: set[str] = set()
        for raw_value in raw_values:
            normalized_username = ResumeProfileProcessor._normalize_github_username(
                raw_value
            )
            if not normalized_username:
                continue
            normalized_key = normalized_username.casefold()
            if normalized_key in seen:
                continue
            seen.add(normalized_key)
            normalized.append(normalized_username)
        return normalized

    def _current_inferred_reparse_github_usernames(self) -> list[str]:
        github_urls = [
            str(item.get("url", "")).strip()
            for item in self.source_enrichments
            if isinstance(item, dict)
            and str(item.get("label", "")).strip().casefold() == "github profile"
            and str(item.get("status", "")).strip().casefold() == "confirmation_needed"
            and str(item.get("url", "")).strip()
        ]
        return self._normalize_github_usernames_for_reparse(github_urls)

    def _refresh_website_reparse_candidates(self) -> None:
        existing_by_key = {
            normalized_website_identity_key(url): url
            for url in self._normalize_website_links_for_reparse(self.existing_websites)
        }
        proposed_links = self._normalize_website_links_for_reparse(
            self.proposed_updates.get("cWebsiteLink")
        )
        proposed_keys = {
            normalized_website_identity_key(url)
            for url in proposed_links
            if normalized_website_identity_key(url)
        }
        proposed_additions = [
            url
            for url in proposed_links
            if normalized_website_identity_key(url) not in existing_by_key
        ]
        inferred_candidates = self._normalize_website_links_for_reparse(
            self._current_inferred_reparse_websites()
        )
        if self.website_edits_override_inferred_candidates:
            inferred_candidates = [
                url
                for url in inferred_candidates
                if normalized_website_identity_key(url) in proposed_keys
            ]
        combined = self._normalize_website_links_for_reparse(
            [*proposed_additions, *inferred_candidates]
        )
        self.website_reparse_candidates = combined
        self.github_reparse_candidates = (
            self._current_inferred_reparse_github_usernames()
        )
        self._ensure_website_reparse_button()

    @property
    def has_reparse_candidates(self) -> bool:
        return bool(self.website_reparse_candidates or self.github_reparse_candidates)

    def _ensure_website_reparse_button(self) -> None:
        existing_button = next(
            (
                child
                for child in self.children
                if isinstance(child, ResumeConfirmInferredWebsitesButton)
            ),
            None,
        )
        if self.has_reparse_candidates:
            if existing_button is None:
                self.add_item(ResumeConfirmInferredWebsitesButton())
            return
        if existing_button is not None:
            self.remove_item(existing_button)

    async def _sync_message_view(self) -> None:
        if self.preview_message is None:
            return
        try:
            preview_embed = self._build_preview_embed()
            embeds = [preview_embed, *self.preview_embeds[1:]]
            self.preview_embeds = embeds
            await self.preview_message.edit(view=self, embeds=embeds)
        except discord.NotFound:
            self.preview_message = None
        except discord.HTTPException as exc:
            logger.warning("Failed to update confirmation view: %s", exc)

    def _extract_current_field_values(self) -> dict[str, Any]:
        values: dict[str, Any] = {}
        proposed_changes = self.preview_result.get("proposed_changes")
        if isinstance(proposed_changes, list):
            for change in proposed_changes:
                if not isinstance(change, dict):
                    continue
                field_name = str(change.get("field", "")).strip()
                if not field_name:
                    continue
                values[field_name] = change.get("current")
        if "cWebsiteLink" not in values and self.existing_websites:
            values["cWebsiteLink"] = list(self.existing_websites)
        return values

    def _build_current_proposed_changes(self) -> list[dict[str, Any]]:
        changes: list[dict[str, Any]] = []
        for field_name, proposed in self.proposed_updates.items():
            if proposed is None:
                continue
            if isinstance(proposed, str) and not proposed.strip():
                continue
            if isinstance(proposed, (list, tuple, set, dict)) and len(proposed) == 0:
                continue
            current = self.current_field_values.get(field_name)
            if field_name == "cWebsiteLink" and current is None:
                current = list(self.existing_websites)
            changes.append(
                {
                    "field": field_name,
                    "current": current,
                    "proposed": proposed,
                }
            )
        return changes

    def _current_source_enrichments(self) -> list[dict[str, Any]]:
        enrichments = [
            dict(item) for item in self.source_enrichments if isinstance(item, dict)
        ]
        if not self.website_edits_override_inferred_candidates:
            return enrichments

        proposed_keys = {
            normalized_website_identity_key(url)
            for url in self._normalize_website_links_for_reparse(
                self.proposed_updates.get("cWebsiteLink")
            )
            if normalized_website_identity_key(url)
        }
        filtered: list[dict[str, Any]] = []
        for item in enrichments:
            is_inferred_website = (
                str(item.get("label", "")).strip().casefold() == "personal website"
                and str(item.get("status", "")).strip().casefold()
                == "confirmation_needed"
            )
            if not is_inferred_website:
                filtered.append(item)
                continue
            url_key = normalized_website_identity_key(str(item.get("url", "")).strip())
            if url_key and url_key in proposed_keys:
                filtered.append(item)
        return filtered

    def _build_preview_embed(self) -> discord.Embed:
        result = dict(self.preview_result)
        result["proposed_updates"] = dict(self.proposed_updates)
        result["proposed_changes"] = self._build_current_proposed_changes()
        result["existing_websites"] = list(self.existing_websites)
        result["source_enrichments"] = self._current_source_enrichments()
        embed, _ = self.crm_cog._build_resume_preview_embed(
            contact_id=self.contact_id,
            contact_name=self.contact_name,
            result=result,
            link_member=self.link_member,
            link_discord=self.link_discord,
        )
        return embed

    def _set_seniority_override(self, value: str) -> str:
        self.seniority_override = value
        self.proposed_updates["cSeniority"] = value
        return _format_seniority_label(value)

    @classmethod
    def _is_location_field(cls, field: str) -> bool:
        return field in cls._LOCATION_FIELDS

    @classmethod
    def _has_location_updates(cls, values: dict[str, Any]) -> bool:
        return any(values.get(field) for field in cls._LOCATION_FIELDS)

    @staticmethod
    def _location_component(value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text or text.casefold() in {"none", "null"}:
            return None
        return text

    @classmethod
    def _format_location_summary(cls, values: dict[str, Any]) -> str:
        city = cls._location_component(values.get("addressCity"))
        state = cls._location_component(values.get("addressState"))
        country = cls._location_component(values.get("addressCountry"))
        timezone = cls._location_component(values.get("cTimezone"))
        location_parts = [part for part in (city, state, country) if part]
        location_value = ", ".join(location_parts)
        if timezone:
            return (
                f"{location_value} (Timezone: {timezone})"
                if location_value
                else f"Timezone: {timezone}"
            )
        return location_value or "None"

    @classmethod
    def _field_label(cls, field: str) -> str:
        if field == LINKEDIN_FIELD:
            return "LinkedIn"
        return cls._FIELD_LABELS.get(field, field)

    @staticmethod
    def _truncate_embed_field(value: str, limit: int = 1024) -> str:
        if len(value) <= limit:
            return value
        if limit <= 3:
            return value[:limit]
        return value[: limit - 3] + "..."

    @staticmethod
    def _is_link_like_field(field: str, label: str) -> bool:
        key = f"{field} {label}".casefold()
        return any(token in key for token in ("website", "social", "linkedin", "url"))

    @staticmethod
    def _normalize_preview_value(value: Any) -> str:
        text = str(value).strip()
        if not text:
            return "None"

        # Prevent Discord from parsing mentions in preview text.
        text = text.replace("@everyone", "@\u200beveryone")
        text = text.replace("@here", "@\u200bhere")
        text = text.replace("<@", "<@\u200b")
        return text

    @staticmethod
    def _decode_json_like_mapping(value: Any) -> dict[str, Any] | None:
        candidate = value
        if isinstance(candidate, str):
            raw = candidate.strip()
            if not raw:
                return None
            try:
                candidate = json.loads(raw)
            except Exception:
                try:
                    candidate = ast.literal_eval(raw)
                except Exception:
                    return None
            if isinstance(candidate, str):
                nested = candidate.strip()
                if not nested:
                    return None
                try:
                    candidate = json.loads(nested)
                except Exception:
                    try:
                        candidate = ast.literal_eval(nested)
                    except Exception:
                        return None
        if not isinstance(candidate, dict):
            return None
        return {str(key): item_value for key, item_value in candidate.items()}

    @classmethod
    def _parse_json_like_sequence(cls, value: Any) -> list[Any] | None:
        if not isinstance(value, str):
            return None
        raw = value.strip()
        if not raw:
            return None
        if raw[0] not in "[({" or raw[-1] not in "])}":
            return None
        for parser in (json.loads, ast.literal_eval):
            try:
                candidate = parser(raw)
            except Exception:
                continue
            if isinstance(candidate, (list, tuple, set)):
                return list(candidate)
            if isinstance(candidate, dict):
                return list(candidate.keys())
        return None

    @classmethod
    def _format_roles_value(cls, value: Any) -> str:
        normalized: list[str] = []
        seen: set[str] = set()
        values: list[Any]

        if isinstance(value, str):
            parsed = cls._parse_json_like_sequence(value)
            if parsed is not None:
                values = parsed
            else:
                raw_values = [item.strip() for item in value.split(",") if item.strip()]
                values = raw_values
        elif value is None:
            return "None"
        elif isinstance(value, dict):
            values = list(value.keys())
        elif isinstance(value, (list, tuple, set)):
            values = list(value)
        else:
            values = [value]

        for role in values:
            text = str(role).strip()
            if not text:
                continue
            key = text.casefold()
            if key in seen:
                continue
            seen.add(key)
            normalized.append(text)
        return ", ".join(normalized) if normalized else "None"

    @classmethod
    def _format_email_addresses_value(cls, value: Any) -> str:
        if value is None:
            return "None"

        items: list[Any]
        if isinstance(value, (list, tuple, set)):
            items = list(value)
        elif isinstance(value, dict):
            items = [value]
        elif isinstance(value, str):
            parsed = cls._parse_json_like_sequence(value)
            if parsed is not None:
                items = parsed
            else:
                items = [value]
        else:
            items = [value]

        if not items:
            return "None"

        ordered: list[tuple[str, bool]] = []
        seen: set[str] = set()
        for item in items:
            email: str | None = None
            is_primary = False
            if isinstance(item, dict):
                email = (
                    item.get("emailAddress")
                    or item.get("email")
                    or item.get("email_address")
                )
                if not email:
                    lower_email = item.get("lower")
                    if isinstance(lower_email, str):
                        email = lower_email
                raw_primary = item.get("primary", False)
                if isinstance(raw_primary, str):
                    is_primary = raw_primary.strip().casefold() in {
                        "true",
                        "1",
                        "yes",
                        "y",
                    }
                else:
                    is_primary = bool(raw_primary)
            else:
                email = str(item).strip() if item is not None else None

            if not email:
                continue
            normalized = email.strip()
            key = normalized.casefold()
            if key in seen:
                continue
            seen.add(key)
            ordered.append((normalized, is_primary))

        if not ordered:
            return "None"

        ordered.sort(key=lambda item: (not item[1],))
        values = [value for value, _ in ordered]
        if len(values) == 1:
            return values[0]
        return f"[{', '.join(values)}]"

    @classmethod
    def _format_field_value(cls, field: str, value: Any) -> str:
        if value is None:
            return "None"

        if field in {"emailAddress", "emailAddressData"}:
            return cls._truncate_embed_field(
                cls._format_email_addresses_value(value), cls._APPLIED_VALUE_LIMIT
            )

        if field == "cRoles":
            return cls._truncate_embed_field(
                cls._format_roles_value(value), cls._APPLIED_VALUE_LIMIT
            )

        if field == "cGitHubUsername":
            username = str(value).strip().lstrip("@")
            return f"@{username}" if username else "None"

        if field == "skills":
            if isinstance(value, str):
                return cls._truncate_embed_field(value, cls._APPLIED_VALUE_LIMIT)
            if isinstance(value, (list, tuple, set)):
                items = [str(item).strip() for item in value if str(item).strip()]
                joined = ", ".join(items) if items else "None"
                return cls._truncate_embed_field(joined, cls._APPLIED_VALUE_LIMIT)

        if field == "cSkillAttrs":
            parsed = cls._decode_json_like_mapping(value)
            if parsed:
                formatted: list[str] = []
                for raw_skill, raw_payload in parsed.items():
                    strength_value = (
                        raw_payload.get("strength")
                        if isinstance(raw_payload, dict)
                        else raw_payload
                    )
                    if strength_value is None:
                        strength = 0
                        skill = str(raw_skill).strip()
                        if not skill:
                            continue
                        formatted.append(skill)
                        continue
                    try:
                        strength = int(float(strength_value))
                    except Exception:
                        strength = 0
                    skill = str(raw_skill).strip()
                    if not skill:
                        continue
                    if 1 <= strength <= 5:
                        formatted.append(f"{skill} ({strength})")
                    else:
                        formatted.append(skill)
                joined = ", ".join(formatted) if formatted else "None"
                return cls._truncate_embed_field(joined, cls._APPLIED_VALUE_LIMIT)

        if isinstance(value, (list, tuple, set)):
            items = [str(item).strip() for item in value if str(item).strip()]
            joined = ", ".join(items) if items else "None"
            return cls._truncate_embed_field(joined, cls._APPLIED_VALUE_LIMIT)
        if isinstance(value, dict):
            try:
                encoded = json.dumps(value, sort_keys=True, separators=(",", ":"))
            except Exception:
                encoded = str(value)
            return cls._truncate_embed_field(encoded, cls._APPLIED_VALUE_LIMIT)

        text = str(value).strip()
        return cls._truncate_embed_field(text or "None", cls._APPLIED_VALUE_LIMIT)

    @staticmethod
    def _normalize_skills_value(value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            raw_skills = [item.strip() for item in value.split(",") if item.strip()]
        elif isinstance(value, (list, tuple, set)):
            raw_skills = [str(item).strip() for item in value if str(item).strip()]
        else:
            raw_skills = []
        return normalize_skill_list(raw_skills)

    @staticmethod
    def _normalize_roles_value(value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return normalize_roles(value)
        if isinstance(value, (list, tuple, set)):
            return normalize_roles(
                [str(item).strip() for item in value if item is not None]
            )
        return []

    @classmethod
    def _parse_skill_strengths(cls, value: Any) -> dict[str, int]:
        parsed = cls._decode_json_like_mapping(value) or {}
        strengths: dict[str, int] = {}
        for raw_skill, raw_payload in parsed.items():
            normalized_skill = normalize_skill(str(raw_skill))
            if not normalized_skill:
                continue
            strength_value = (
                raw_payload.get("strength")
                if isinstance(raw_payload, dict)
                else raw_payload
            )
            if strength_value is None:
                continue
            try:
                strength = int(float(strength_value))
            except Exception:
                continue
            if 1 <= strength <= 5:
                strengths[normalized_skill.casefold()] = strength
        return strengths

    def _build_applied_updates_lines(
        self,
        *,
        updated_fields: list[str],
        updated_values: dict[str, Any],
    ) -> list[str]:
        has_skills_field = "skills" in updated_fields
        has_skill_attrs_field = "cSkillAttrs" in updated_fields
        lines: list[str] = []
        if has_skills_field or has_skill_attrs_field:
            skills_value = updated_values.get(
                "skills", self.proposed_updates.get("skills")
            )
            attrs_value = updated_values.get(
                "cSkillAttrs",
                self.proposed_updates.get("cSkillAttrs"),
            )
            combined_skills = self._format_combined_skills_value(
                skills_value=skills_value,
                attrs_value=attrs_value,
            )
            truncated_combined_skills = self._truncate_embed_field(
                combined_skills, self._APPLIED_VALUE_LIMIT
            )
            lines.append(f"**Skills**: `{truncated_combined_skills}`")

        if any(self._is_location_field(field) for field in updated_fields):
            location_values = {
                field: updated_values.get(field, self.proposed_updates.get(field))
                for field in self._LOCATION_FIELDS
            }
            lines.append(
                f"**Location**: `{self._format_location_summary(location_values)}`"
            )

        for field in self._collapse_updated_fields(updated_fields):
            if field in {"skills", "location"}:
                continue
            label = self._field_label(field)
            value = updated_values.get(field, self.proposed_updates.get(field))
            formatted = self._format_field_value(field, value)
            if self._is_link_like_field(field, label):
                lines.append(f"**{label}**: {self._normalize_preview_value(formatted)}")
            else:
                lines.append(f"**{label}**: `{formatted}`")
        return lines

    @classmethod
    def _format_updated_fields_value(cls, labeled_fields: list[str]) -> str:
        if not labeled_fields:
            return "No field changes"

        full = ", ".join(labeled_fields)
        if len(full) <= cls._EMBED_FIELD_LIMIT:
            return full

        kept: list[str] = []
        for index, field in enumerate(labeled_fields):
            kept.append(field)
            remaining = len(labeled_fields) - index - 1
            suffix = f", and {remaining} more" if remaining > 0 else ""
            candidate = ", ".join(kept) + suffix
            if len(candidate) > cls._EMBED_FIELD_LIMIT:
                kept.pop()
                break

        if not kept:
            return cls._truncate_embed_field(full, cls._EMBED_FIELD_LIMIT)

        remaining = len(labeled_fields) - len(kept)
        if remaining > 0:
            candidate = ", ".join(kept) + f", and {remaining} more"
            return cls._truncate_embed_field(candidate, cls._EMBED_FIELD_LIMIT)
        return cls._truncate_embed_field(", ".join(kept), cls._EMBED_FIELD_LIMIT)

    @classmethod
    def _format_applied_updates_value(cls, applied_lines: list[str]) -> str:
        if not applied_lines:
            return "No applied updates"

        kept: list[str] = []
        total = 0
        for index, line in enumerate(applied_lines[:8]):
            line_len = len(line) + (1 if kept else 0)
            remaining = len(applied_lines[:8]) - index - 1
            suffix = f"... and {remaining} more" if remaining > 0 else ""
            projected = total + line_len
            if suffix:
                projected += len(suffix) + 1
            if projected > cls._APPLIED_FIELD_TOTAL_LIMIT:
                break
            kept.append(line)
            total += line_len

        if not kept:
            joined = "\n".join(applied_lines[:8])
            return cls._truncate_embed_field(joined, cls._APPLIED_FIELD_TOTAL_LIMIT)

        remaining = len(applied_lines[:8]) - len(kept)
        if remaining > 0:
            kept.append(f"... and {remaining} more")
        joined = "\n".join(kept)
        return cls._truncate_embed_field(joined, cls._APPLIED_FIELD_TOTAL_LIMIT)

    @classmethod
    def _collapse_updated_fields(cls, updated_fields: list[str]) -> list[str]:
        """Collapse skill fields into a single logical skills entry."""
        collapsed: list[str] = []
        seen: set[str] = set()
        has_skills = "skills" in updated_fields
        has_skill_attrs = "cSkillAttrs" in updated_fields
        has_location = any(field in cls._LOCATION_FIELDS for field in updated_fields)

        for field in updated_fields:
            normalized_field = field
            if field == "cSkillAttrs":
                if has_skills:
                    continue
                if has_skill_attrs:
                    normalized_field = "skills"
            elif field in cls._LOCATION_FIELDS:
                if has_location:
                    normalized_field = "location"
            key = normalized_field.casefold()
            if key in seen:
                continue
            seen.add(key)
            collapsed.append(normalized_field)
        return collapsed

    @classmethod
    def _format_combined_skills_value(
        cls,
        *,
        skills_value: Any,
        attrs_value: Any,
    ) -> str:
        skills: list[str] = []
        if isinstance(skills_value, str):
            skills = [item.strip() for item in skills_value.split(",") if item.strip()]
        elif isinstance(skills_value, (list, tuple, set)):
            skills = [str(item).strip() for item in skills_value if str(item).strip()]

        parsed_attrs = cls._decode_json_like_mapping(attrs_value) or {}
        strengths: dict[str, int] = {}
        display_by_key: dict[str, str] = {}
        for raw_skill, raw_payload in parsed_attrs.items():
            skill_name = str(raw_skill).strip()
            if not skill_name:
                continue
            key = skill_name.casefold()
            display_by_key.setdefault(key, skill_name)
            strength_value = (
                raw_payload.get("strength")
                if isinstance(raw_payload, dict)
                else raw_payload
            )
            if strength_value is None:
                continue
            try:
                strength = int(float(strength_value))
            except Exception:
                continue
            if 1 <= strength <= 5:
                strengths[key] = strength

        ordered: list[str] = []
        seen_order: set[str] = set()
        for raw_skill in skills:
            key = raw_skill.casefold()
            if key in seen_order:
                continue
            seen_order.add(key)
            ordered.append(raw_skill)
            display_by_key.setdefault(key, raw_skill)
        for key, display_name in display_by_key.items():
            if key in seen_order:
                continue
            seen_order.add(key)
            ordered.append(display_name)

        if not ordered:
            return "None"

        formatted: list[str] = []
        for skill_name in ordered:
            key = skill_name.casefold()
            skill_strength = strengths.get(key)
            if skill_strength is not None:
                formatted.append(f"{skill_name} ({skill_strength})")
            else:
                formatted.append(skill_name)
        return ", ".join(formatted) if formatted else "None"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Allow only the original requester to confirm/cancel."""
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "❌ Only the command requester can confirm these updates.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Confirm Updates", style=discord.ButtonStyle.primary)
    async def confirm_updates(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button["ResumeUpdateConfirmationView"],
    ) -> None:
        """Apply confirmed updates directly through shared CRM logic."""
        await interaction.response.defer(thinking=True, ephemeral=True)
        if not self.proposed_updates and not self.link_discord:
            await interaction.followup.send(
                "No updates selected yet. Use the seniority override dropdown or cancel.",
                ephemeral=True,
            )
            return

        def _audit_apply_event(result: str, metadata: dict[str, Any]) -> None:
            try:
                self.crm_cog._audit_command(
                    interaction=interaction,
                    action="crm.upload_resume.apply",
                    result=result,
                    metadata=metadata,
                    resource_type="crm_contact",
                    resource_id=self.contact_id,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to write resume apply audit event for contact_id=%s: %s",
                    self.contact_id,
                    exc,
                )

        await interaction.followup.send(
            "🛠️ Applying confirmed updates to CRM...",
            ephemeral=True,
        )
        try:
            result = await self.crm_cog._apply_resume_profile_direct(
                contact_id=self.contact_id,
                updates=self.proposed_updates,
                link_discord=self.link_discord,
            )
        except Exception as exc:
            logger.error(
                "Resume apply failed for contact_id=%s error=%s", self.contact_id, exc
            )
            _audit_apply_event(
                "error",
                {
                    "contact_id": self.contact_id,
                    "stage": "apply_execute",
                    "error": str(exc),
                    "updated_fields": [],
                    "link_discord_applied": None,
                },
            )
            await interaction.followup.send(
                "❌ Failed to apply CRM updates. Please try again.",
                ephemeral=True,
            )
            return
        updated_fields: list[str] = []
        updated_values: dict[str, Any] = {}
        link_discord_applied: bool | None = None
        warning_message = ""
        if isinstance(result, dict):
            raw_fields = result.get("updated_fields")
            if isinstance(raw_fields, list):
                updated_fields = [str(field) for field in raw_fields]
            raw_values = result.get("updated_values")
            if isinstance(raw_values, dict):
                updated_values = {
                    str(field): value for field, value in raw_values.items()
                }
            raw_link_applied = result.get("link_discord_applied")
            if isinstance(raw_link_applied, bool):
                link_discord_applied = raw_link_applied
            raw_warning = result.get("warning")
            if raw_warning is not None:
                warning_message = str(raw_warning).strip()

        if isinstance(result, dict) and result.get("success") is False:
            error_message = str(result.get("error") or "")
            if not error_message:
                error_message = "Unknown error"
            _audit_apply_event(
                "error",
                {
                    "contact_id": self.contact_id,
                    "stage": "apply_failed",
                    "updated_fields": updated_fields,
                    "link_discord_applied": link_discord_applied,
                },
            )
            await interaction.followup.send(
                f"❌ Failed to apply CRM updates. Error: {error_message}",
                ephemeral=True,
            )
            return

        if (
            isinstance(result, dict)
            and result.get("success") is True
            and not updated_fields
        ):
            _audit_apply_event(
                "error",
                {
                    "contact_id": self.contact_id,
                    "stage": "apply_no_updates",
                    "updated_fields": updated_fields,
                    "link_discord_applied": link_discord_applied,
                },
            )
            await interaction.followup.send(
                "❌ Apply reported success but no fields were updated. "
                "Please verify your permissions or contact field mapping and try again.",
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title="✅ CRM Updated",
            description=f"Applied updates for **{self.contact_name}**.",
            color=0x00FF00,
        )
        display_fields = self._collapse_updated_fields(updated_fields)
        labeled_fields = [self._field_label(field) for field in display_fields]
        updated_fields_value = self._format_updated_fields_value(labeled_fields)
        embed.add_field(
            name="Updated Fields",
            value=updated_fields_value,
            inline=False,
        )
        applied_lines = self._build_applied_updates_lines(
            updated_fields=updated_fields,
            updated_values=updated_values,
        )
        if applied_lines:
            applied_updates_value = self._format_applied_updates_value(applied_lines)
            embed.add_field(
                name="Applied Updates",
                value=applied_updates_value,
                inline=False,
            )
        if warning_message:
            embed.add_field(
                name="Warning",
                value=self.crm_cog._sanitize_error_message_for_discord(warning_message),
                inline=False,
            )
        profile_url = f"{self.crm_cog.base_url}/#Contact/view/{self.contact_id}"
        embed.add_field(name="🔗 CRM Profile", value=f"[View in CRM]({profile_url})")
        _audit_apply_event(
            "success",
            {
                "contact_id": self.contact_id,
                "stage": "apply_succeeded",
                "updated_fields": updated_fields,
                "proposed_updates_count": len(self.proposed_updates),
                "link_member_requested": bool(self.link_discord),
                "link_discord_applied": link_discord_applied,
                "warning": warning_message or None,
            },
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if interaction.message:
            try:
                await interaction.message.edit(view=self)
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                logger.warning("Failed to update confirmation view: %s", exc)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_updates(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button["ResumeUpdateConfirmationView"],
    ) -> None:
        """Cancel CRM updates after preview."""
        self.crm_cog._audit_command(
            interaction=interaction,
            action="crm.upload_resume",
            result="denied",
            metadata={
                "stage": "apply_cancelled",
                "proposed_updates_count": len(self.proposed_updates),
                "link_member_requested": bool(self.link_discord),
            },
            resource_type="crm_contact",
            resource_id=self.contact_id,
        )
        await interaction.response.send_message(
            "No CRM profile updates were applied.", ephemeral=True
        )
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if interaction.message:
            try:
                await interaction.message.edit(view=self)
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                logger.warning("Failed to update confirmation view: %s", exc)


class ResumeReprocessConfirmationView(discord.ui.View):
    """Confirm reprocessing a contact profile from a resume or CRM sources."""

    def __init__(
        self,
        *,
        crm_cog: "CRMCog",
        interaction: discord.Interaction,
        contact_id: str,
        contact_name: str,
        attachment_id: str,
        filename: str,
        has_resume: bool = True,
    ) -> None:
        super().__init__(timeout=180)
        self.crm_cog = crm_cog
        self.requester_id = getattr(interaction.user, "id", 0)
        self.contact_id = contact_id
        self.contact_name = contact_name
        self.attachment_id = attachment_id
        self.filename = filename
        self.has_resume = has_resume

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Allow only the original requester to confirm reprocessing."""
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "❌ Only the command requester can confirm reprocessing.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Reprocess Profile", style=discord.ButtonStyle.primary)
    async def confirm_reprocess(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button["ResumeReprocessConfirmationView"],
    ) -> None:
        """Re-run profile extraction for the selected contact inputs."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.crm_cog._run_resume_extract_and_preview(
            interaction=interaction,
            contact_id=self.contact_id,
            contact_name=self.contact_name,
            attachment_id=self.attachment_id,
            filename=self.filename,
            link_member=None,
            action="crm.reprocess_profile",
            status_message=(
                "🔄 Reprocessing profile inputs and extracting profile fields now..."
            ),
        )
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if interaction.message:
            try:
                await interaction.message.edit(view=self)
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                logger.warning("Failed to update confirmation view: %s", exc)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_reprocess(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button["ResumeReprocessConfirmationView"],
    ) -> None:
        """Cancel the reprocess request."""
        await interaction.response.send_message(
            "Reprocess cancelled. No changes were made.",
            ephemeral=True,
        )
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if interaction.message:
            try:
                await interaction.message.edit(view=self)
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                logger.warning("Failed to update confirmation view: %s", exc)


class ResumeCreateContactView(discord.ui.View):
    """Prompt to create a new contact from parsed resume data."""

    def __init__(
        self,
        crm_cog: "CRMCog",
        interaction: discord.Interaction,
        file_content: bytes,
        filename: str,
        file_size: int,
        search_term: str | None,
        overwrite: bool,
        link_user: discord.Member | None,
        inferred_contact_meta: dict[str, Any] | None,
        target_scope: str,
        create_payload_override: dict[str, Any] | None = None,
        created_target_scope: str = "created",
    ) -> None:
        super().__init__(timeout=180)
        self.crm_cog = crm_cog
        self.original_interaction = interaction
        self.file_content = file_content
        self.filename = filename
        self.file_size = file_size
        self.search_term = search_term
        self.overwrite = overwrite
        self.link_user = link_user
        self.inferred_contact_meta = inferred_contact_meta
        self.target_scope = target_scope
        self.create_payload_override = create_payload_override
        self.created_target_scope = created_target_scope

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.original_interaction.user.id:
            await interaction.response.send_message(
                "❌ Only the command requester can confirm contact creation.",
                ephemeral=True,
            )
            return False
        return True

    async def _finalize(
        self, interaction: discord.Interaction, *, error_message: str | None = None
    ) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if interaction.message:
            try:
                if error_message:
                    await interaction.followup.send(error_message, ephemeral=True)
                await interaction.message.edit(view=self)
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                logger.warning("Failed to update create-contact view: %s", exc)

    @discord.ui.button(label="Create Contact", style=discord.ButtonStyle.primary)
    async def confirm_create(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button["ResumeCreateContactView"],
    ) -> None:
        """Create the inferred contact and continue resume upload."""
        await interaction.response.defer(ephemeral=True)
        create_payload: dict[str, Any] | None = None
        try:
            if self.create_payload_override:
                create_payload = dict(self.create_payload_override)
            else:
                create_payload = (
                    await self.crm_cog._build_resume_create_contact_payload_async(
                        file_content=self.file_content,
                        filename=self.filename,
                    )
                )
            self.crm_cog._populate_name_fields(
                create_payload,
                source_name=str(create_payload.get("name", "")).strip(),
            )
            target_contact = self.crm_cog.espo_api.request(
                "POST", "Contact", create_payload
            )
            contact_id = (
                target_contact.get("id") if isinstance(target_contact, dict) else None
            )

            if not contact_id:
                raise ValueError("Created contact had no valid ID.")

            logger.info(
                "Created new contact %s from resume for %s",
                contact_id,
                interaction.user.name,
            )

            await self.crm_cog._upload_resume_attachment_to_contact(
                interaction=interaction,
                file_content=self.file_content,
                filename=self.filename,
                file_size=self.file_size,
                contact=target_contact,
                target_scope=self.created_target_scope,
                search_term=self.search_term,
                overwrite=self.overwrite,
                link_user=self.link_user,
                inferred_contact_meta=self.inferred_contact_meta,
            )
        except Exception as exc:
            status_code = getattr(self.crm_cog.espo_api, "status_code", None)
            error_detail = self.crm_cog._sanitize_error_message_for_discord(exc)
            status_note = f" (status {status_code})" if status_code else ""
            logger.exception(
                "Failed to create contact from resume filename=%s target_scope=%s inferred_meta=%s "
                "status_code=%s payload=%s error=%s",
                self.filename,
                self.target_scope,
                self.inferred_contact_meta,
                status_code,
                create_payload,
                error_detail,
            )
            audit_metadata: dict[str, Any] = {
                "filename": self.filename,
                "target_scope": self.target_scope,
                "reason": "contact_create_failed",
                "error": error_detail,
                "status_code": status_code,
            }
            if create_payload:
                audit_metadata["create_payload_keys"] = sorted(create_payload.keys())
            self.crm_cog._audit_command(
                interaction=interaction,
                action="crm.upload_resume",
                result="error",
                metadata=audit_metadata,
            )
            await interaction.followup.send(
                f"⚠️ Could not create a contact from this resume: `{error_detail}`{status_note}. "
                "Please provide `search_term` or `link_user`.",
                ephemeral=True,
            )
        finally:
            await self._finalize(interaction)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_create(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button["ResumeCreateContactView"],
    ) -> None:
        """Cancel contact creation and keep the queue untouched."""
        self.crm_cog._audit_command(
            interaction=interaction,
            action="crm.upload_resume",
            result="denied",
            metadata={
                "filename": self.filename,
                "target_scope": self.target_scope,
                "reason": "create_contact_cancelled",
            },
            resource_type="crm_contact",
        )
        await interaction.response.send_message(
            "Contact creation cancelled. No changes were made.",
            ephemeral=True,
        )
        await self._finalize(interaction)


class OnboardingQueuePagerView(discord.ui.View):
    """View for paging through onboarding queue entries one person at a time."""

    def __init__(
        self,
        crm_cog: "CRMCog",
        interaction: discord.Interaction,
        queue_rows: list[dict[str, str]],
        *,
        page_size: int = ONBOARDING_QUEUE_PAGE_SIZE,
    ) -> None:
        super().__init__(timeout=300)
        self.crm_cog = crm_cog
        self.requester_id = getattr(interaction.user, "id", 0)
        self.queue_rows = queue_rows
        self.page_size = max(1, page_size)
        self.page_index = 0
        self._message: discord.Message | None = None
        self.total_pages = (
            (len(self.queue_rows) - 1) // self.page_size + 1 if self.queue_rows else 0
        )
        self._update_button_states()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Allow only the original command requester to page through the queue."""
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "❌ Only the command requester can page through this queue.",
                ephemeral=True,
            )
            return False
        return True

    def _build_embed(self) -> discord.Embed:
        return self.crm_cog._build_onboarding_queue_page_embed(
            self.queue_rows, page_index=self.page_index, page_size=self.page_size
        )

    def _set_message(self, message: discord.Message | None) -> None:
        self._message = message

    async def on_timeout(self) -> None:
        """Disable controls after pager timeout."""
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if self._message:
            try:
                await self._message.edit(view=self)
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                logger.warning("Failed to disable onboarding queue pager view: %s", exc)

    def _update_button_states(self) -> None:
        if not self.children:
            return
        if len(self.children) >= 1:
            next_button = self.children[0]
            if isinstance(next_button, discord.ui.Button):
                next_button.disabled = self.page_index >= self.total_pages - 1

    @discord.ui.button(label="Next", style=discord.ButtonStyle.primary, emoji="▶️")
    async def next_page(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button["OnboardingQueuePagerView"],
    ) -> None:
        """Show next contact in the onboarding queue."""
        if self.page_index >= self.total_pages - 1:
            return

        self.page_index += 1
        self._update_button_states()
        await interaction.response.edit_message(embed=self._build_embed(), view=self)


class CRMCog(DiscordAuditCogMixin, commands.Cog):
    """CRM integration cog for EspoCRM operations."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.espo_api = EspoClient(settings.espo_base_url, settings.espo_api_key)
        # Store base URL for profile links
        self.base_url = settings.espo_base_url.rstrip("/")
        self.resume_extractor = ResumeProfileExtractor(
            api_key=settings.resolved_resume_ai_api_key,
            base_url=settings.resolved_resume_ai_base_url,
            model=settings.resolved_resume_ai_model,
            max_tokens=settings.resume_extractor_max_tokens,
            provider_attempts=settings.resolved_resume_ai_provider_attempts,
        )
        self._resume_profile_cache: (
            tuple[tuple[int, str], ResumeExtractedProfile] | None
        ) = None
        self._sso_password_resets_in_progress: set[str] = set()
        self._init_audit_logger()

    @staticmethod
    def _sanitize_error_message_for_discord(
        raw_error: Any,
        max_length: int = 1900,
    ) -> str:
        """Normalize and truncate error text for safe Discord/log output."""
        text = str(raw_error).strip()
        if not text:
            return "Unknown error"

        text = text.replace("`", "'")
        text = re.sub(
            r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]",
            " ",
            text,
        )
        text = re.sub(r"\s+", " ", text).strip()

        if len(text) <= max_length:
            return text

        if max_length <= 1:
            return text[:max_length]

        return text[: max_length - 1].rstrip() + "…"

    @staticmethod
    def _contact_text_value(value: Any) -> str | None:
        """Normalize one optional contact field to stripped text."""
        normalized = str(value or "").strip()
        if not normalized:
            return None
        return normalized

    def _contact_has_signed_member_agreement(self, contact: dict[str, Any]) -> bool:
        """Return whether the contact already has a signed member agreement."""
        return bool(
            self._contact_text_value(contact.get(MEMBER_AGREEMENT_SIGNED_AT_FIELD))
        )

    def _contact_preferred_email(self, contact: dict[str, Any]) -> str | None:
        """Prefer the contact primary email, with 508 email as fallback."""
        for field_name in ("emailAddress", "c508Email"):
            value = self._contact_text_value(contact.get(field_name))
            if value:
                return value
        return None

    def _authentik_client(self) -> AuthentikClient:
        """Build an Authentik admin API client from shared settings."""
        base_url = self._contact_text_value(settings.authentik_api_base_url)
        if not base_url:
            raise ValueError("AUTHENTIK_API_BASE_URL is not configured.")

        api_token = self._contact_text_value(settings.authentik_api_token)
        if not api_token:
            raise ValueError("AUTHENTIK_API_TOKEN is not configured.")

        return AuthentikClient(
            base_url=base_url,
            api_token=api_token,
            timeout_seconds=max(1.0, float(settings.authentik_api_timeout_seconds)),
        )

    def _migadu_mailbox_domain(self) -> str:
        """Resolve the mailbox domain configured for new 508 addresses."""
        return normalize_migadu_mailbox_domain(settings.migadu_mailbox_domain)

    def _migadu_client(self) -> MigaduClient:
        """Build a Migadu client from the current runtime settings."""
        username = self._contact_text_value(settings.migadu_api_user)
        if not username:
            raise ValueError("MIGADU_API_USER is required to create Migadu mailboxes.")

        api_key = self._contact_text_value(settings.migadu_api_key)
        if not api_key:
            raise ValueError("MIGADU_API_KEY is required to create Migadu mailboxes.")

        return MigaduClient(
            username=username,
            api_key=api_key,
            domain=self._migadu_mailbox_domain(),
        )

    async def _add_emails_to_newsletter(self, emails: list[str]) -> str | None:
        """Best-effort subscribe mailbox and backup addresses to newsletter tools."""
        try:
            result = await asyncio.to_thread(
                sync_newsletter_contacts,
                settings,
                emails,
                source="discord_create_user_accounts",
            )
        except Exception as exc:
            error_warning = self._sanitize_error_message_for_discord(
                redact_email_addresses(f"Newsletter sync failed: {exc}"),
                max_length=500,
            )
            logger.warning("Newsletter sync warning: %s", error_warning, exc_info=True)
            return error_warning
        warning = format_newsletter_sync_warning(result)
        if warning:
            logger.warning("Newsletter sync warning: %s", warning)
        return warning

    def _normalize_mailbox_request(self, mailbox_username: str) -> tuple[str, str]:
        """Normalize a bare or full 508 mailbox request to email and local-part."""
        normalized = mailbox_username.strip().lower()
        if not normalized:
            raise ValueError("Please provide a mailbox username like `jane`.")
        if " " in normalized:
            raise ValueError("Mailbox username cannot include spaces.")

        configured_domain = self._migadu_mailbox_domain()
        if "@" not in normalized:
            local_part = normalized
        else:
            if normalized.count("@") != 1:
                raise ValueError(
                    "Mailbox username must be in the format `name@domain`."
                )
            local_part, username_domain = normalized.split("@", 1)
            if username_domain != configured_domain:
                raise ValueError(
                    f"Mailbox username must be omitted or use the @{configured_domain} domain."
                )

        if not local_part:
            raise ValueError("Mailbox username is missing a local part.")

        return f"{local_part}@{configured_domain}", local_part

    @staticmethod
    def _normalize_full_email(value: Any, *, field_label: str) -> str:
        """Normalize a required full email address."""
        normalized = str(value or "").strip().lower()
        if not normalized:
            raise ValueError(f"{field_label} is required.")
        if " " in normalized or normalized.count("@") != 1:
            raise ValueError(f"{field_label} must be a full email address.")
        return normalized

    def _normalize_508_email(self, value: Any) -> str | None:
        text = str(value or "").strip().lower()
        configured_domain = self._migadu_mailbox_domain()
        if not text or not text.endswith(f"@{configured_domain}"):
            return None
        return text

    def _contact_508_email(self, contact: dict[str, Any]) -> str | None:
        for field_name in ("c508Email", "emailAddress"):
            candidate = self._normalize_508_email(contact.get(field_name))
            if candidate:
                return candidate
        return None

    def _resolve_sso_identity_for_contact(
        self, contact: dict[str, Any]
    ) -> tuple[str, str]:
        """Derive the Authentik username and email from CRM's 508 email."""
        email = self._contact_508_email(contact)
        if not email:
            configured_domain = self._migadu_mailbox_domain()
            raise ValueError(
                f"Selected contact does not have a @{configured_domain} email in CRM."
            )

        username = self._normalize_508_username(email)
        if not username:
            raise ValueError("Unable to derive a 508 username from the CRM email.")
        return username, email

    @staticmethod
    def _authentik_user_pk(user: dict[str, Any]) -> int:
        raw_value = user.get("pk")
        if isinstance(raw_value, int) and not isinstance(raw_value, bool):
            return raw_value
        if isinstance(raw_value, str) and raw_value.strip().isdigit():
            return int(raw_value.strip())
        raise ValueError("Authentik response did not include a numeric user id.")

    def _crm_sso_id(self, contact: dict[str, Any]) -> int | None:
        raw_value = self._contact_text_value(contact.get(SSO_ID_FIELD))
        if raw_value is None:
            return None
        if raw_value.isdigit():
            return int(raw_value)
        raise ValueError(f"{SSO_ID_FIELD} must be a numeric Authentik user id.")

    def _validate_authentik_user_for_contact(
        self,
        user: dict[str, Any],
        *,
        expected_username: str,
        expected_email: str,
    ) -> int:
        """Ensure the located Authentik user matches the CRM-derived identity."""
        if bool(user.get("is_superuser")):
            raise ValueError("Refusing to use an Authentik superuser for this command.")

        actual_username = self._contact_text_value(user.get("username"))
        if actual_username != expected_username:
            raise ValueError(
                "Matched Authentik username does not match the CRM-derived 508 username."
            )

        actual_email = self._normalize_508_email(user.get("email"))
        if actual_email != expected_email:
            configured_domain = self._migadu_mailbox_domain()
            raise ValueError(
                "Matched Authentik email does not match the CRM-derived "
                f"@{configured_domain} email."
            )

        return self._authentik_user_pk(user)

    async def _create_member_agreement_submission_for_contact(
        self,
        contact: dict[str, Any],
    ) -> dict[str, Any]:
        """Create a DocuSeal submission for the selected contact."""
        base_url = self._contact_text_value(settings.docuseal_base_url)
        if not base_url:
            raise ValueError("DOCUSEAL_BASE_URL is not configured.")

        api_key = self._contact_text_value(settings.docuseal_api_key)
        if not api_key:
            raise ValueError("DOCUSEAL_API_KEY is not configured.")

        template_id = settings.docuseal_member_agreement_template_id
        if template_id is None:
            raise ValueError("DOCUSEAL_MEMBER_AGREEMENT_TEMPLATE_ID is not configured.")

        submitter_email = self._contact_preferred_email(contact)
        if not submitter_email:
            raise ValueError("Selected contact does not have an email address in CRM.")

        submitter_name = self._contact_text_value(contact.get("name"))
        return await asyncio.to_thread(
            create_member_agreement_submission,
            base_url=base_url,
            api_key=api_key,
            template_id=template_id,
            submitter_name=submitter_name,
            submitter_email=submitter_email,
            send_email=True,
        )

    def _backend_headers(self) -> dict[str, str]:
        """Build auth headers for internal backend API calls."""
        if not settings.api_shared_secret:
            raise ValueError("API_SHARED_SECRET is required for backend API requests.")
        return {
            "X-API-Secret": settings.api_shared_secret,
            "Content-Type": "application/json",
        }

    def _backend_url(self, path: str) -> str:
        """Resolve one fixed internal API path from the configured base URL."""
        base_url = str(settings.backend_api_base_url or "").strip().rstrip("/")
        if not base_url:
            raise ValueError(
                "BACKEND_API_BASE_URL is required for backend API requests."
            )
        return f"{base_url}{path}"

    @staticmethod
    def _outline_invitation_actor_payload(
        interaction: discord.Interaction,
    ) -> dict[str, object]:
        """Capture the current privileged Discord actor for one signed action."""
        user = getattr(interaction, "user", None)
        roles = getattr(user, "roles", None)
        user_id = getattr(user, "id", None)
        guild_id = getattr(interaction, "guild_id", None)
        configured_guild_id = str(settings.discord_server_id or "").strip()
        if (
            not isinstance(user_id, int)
            or user_id <= 0
            or not isinstance(guild_id, int)
            or guild_id <= 0
            or not configured_guild_id
            or str(guild_id) != configured_guild_id
            or not isinstance(roles, list)
            or not check_user_roles_with_hierarchy(roles, ["Admin"])
        ):
            raise ValueError(
                "A current Discord Admin or Owner in the configured server is required "
                "for Outline invitations."
            )

        role_names = sorted(
            {
                role_name
                for role in roles
                if (role_name := str(getattr(role, "name", "")).strip())
            },
            key=str.casefold,
        )
        if not role_names:
            raise ValueError(
                "A current Discord Admin or Owner in the configured server is required "
                "for Outline invitations."
            )
        return {
            "discord_user_id": str(user_id),
            "discord_guild_id": str(guild_id),
            "discord_roles": role_names,
        }

    @staticmethod
    def _outline_invitation_assertion_secret() -> str:
        """Return the bot/API-only secret for signed membership actions."""
        secret = str(settings.wiki_editing_assertion_secret or "").strip()
        if not secret:
            raise ValueError(
                "WIKI_EDITING_ASSERTION_SECRET is required for Outline invitation requests."
            )
        return secret

    def _outline_invitation_headers(
        self,
        *,
        method: str,
        path: str,
        payload: dict[str, object],
    ) -> dict[str, str]:
        """Authenticate one immutable, bot-authorized membership action."""
        headers = self._backend_headers()
        headers[WIKI_ASSERTION_HEADER] = create_wiki_action_assertion(
            self._outline_invitation_assertion_secret(),
            method=method,
            path=path,
            payload=payload,
        )
        return headers

    def _validate_outline_invitation_backend_config(
        self,
        *,
        interaction: discord.Interaction,
    ) -> None:
        """Fail before account provisioning when the bot cannot reach its proxy."""
        self._backend_url("/outline/invitations")
        self._backend_headers()
        self._outline_invitation_assertion_secret()
        self._outline_invitation_actor_payload(interaction)

    def _check_outline_invitation_backend_ready(
        self,
        *,
        actor: dict[str, object],
    ) -> None:
        """Check the backend's invitation credential before durable provisioning."""
        request_payload: dict[str, object] = {"actor": actor}
        try:
            response = requests.post(
                self._backend_url("/outline/invitations/ready"),
                headers=self._outline_invitation_headers(
                    method="POST",
                    path="/outline/invitations/ready",
                    payload=request_payload,
                ),
                json=request_payload,
                timeout=max(1.0, float(settings.outline_api_timeout_seconds) + 2.0),
                verify=default_ca_bundle_path(),
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise OutlineAPIError(
                "Backend request for the Outline invitation failed."
            ) from exc

        if 300 <= response.status_code < 400:
            raise OutlineAPIError("Backend request for the Outline invitation failed.")

        try:
            payload = response.json()
        except ValueError as exc:
            raise OutlineAPIError(
                "Backend returned an invalid response for the Outline invitation."
            ) from exc

        if (
            response.status_code == 200
            and isinstance(payload, dict)
            and payload.get("status") == "ready"
        ):
            return

        if response.status_code == 401:
            message = "Backend rejected the Outline invitation request."
        elif (
            response.status_code == 503
            and isinstance(payload, dict)
            and payload.get("error") == "outline_invite_unavailable"
        ):
            message = "Outline invitation service is unavailable."
        else:
            message = "Outline invitation request failed."
        raise OutlineAPIError(message)

    async def _ensure_outline_invitation_backend_ready(
        self,
        *,
        interaction: discord.Interaction,
    ) -> None:
        """Keep the synchronous backend readiness request off the event loop."""
        actor = self._outline_invitation_actor_payload(interaction)
        try:
            await asyncio.to_thread(
                self._check_outline_invitation_backend_ready,
                actor=actor,
            )
        except OutlineAPIError as exc:
            raise OutlineInvitationPreflightError(str(exc)) from exc

    def _post_outline_invitation(
        self,
        *,
        email: str,
        name: str,
        actor: dict[str, object],
    ) -> None:
        """Call the backend-owned, fixed-purpose Outline invitation endpoint."""
        request_payload: dict[str, object] = {
            "email": email,
            "name": name,
            "actor": actor,
        }
        try:
            response = requests.post(
                self._backend_url("/outline/invitations"),
                headers=self._outline_invitation_headers(
                    method="POST",
                    path="/outline/invitations",
                    payload=request_payload,
                ),
                json=request_payload,
                timeout=max(1.0, float(settings.outline_api_timeout_seconds) + 2.0),
                verify=default_ca_bundle_path(),
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise OutlineAPIError(
                "Backend request for the Outline invitation failed."
            ) from exc

        if 300 <= response.status_code < 400:
            raise OutlineAPIError("Backend request for the Outline invitation failed.")

        try:
            payload = response.json()
        except ValueError as exc:
            raise OutlineAPIError(
                "Backend returned an invalid response for the Outline invitation."
            ) from exc

        if (
            response.status_code == 201
            and isinstance(payload, dict)
            and payload.get("status") == "invited"
        ):
            return

        if response.status_code == 401:
            message = "Backend rejected the Outline invitation request."
        elif (
            response.status_code == 503
            and isinstance(payload, dict)
            and payload.get("error") == "outline_invite_unavailable"
        ):
            message = "Outline invitation service is unavailable."
        else:
            message = "Outline invitation request failed."
        raise OutlineAPIError(message)

    def _create_resume_profile_processor(self) -> ResumeProfileProcessor:
        return ResumeProfileProcessor(self._resume_processor_config())

    @staticmethod
    def _resume_processor_config() -> ResumeProcessorConfig:
        return ResumeProcessorConfig.from_settings(settings)

    async def _extract_resume_profile_direct(
        self,
        *,
        contact_id: str,
        attachment_id: str | None,
        filename: str | None,
        confirmed_personal_websites: list[str] | None = None,
        confirmed_github_usernames: list[str] | None = None,
    ) -> dict[str, Any]:
        processor = self._create_resume_profile_processor()
        result = await asyncio.to_thread(
            processor.extract_profile_proposal,
            contact_id=contact_id,
            attachment_id=attachment_id,
            filename=filename,
            confirmed_personal_websites=confirmed_personal_websites,
            confirmed_github_usernames=confirmed_github_usernames,
        )
        return result.model_dump()

    async def _apply_resume_profile_direct(
        self,
        *,
        contact_id: str,
        updates: dict[str, Any],
        link_discord: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        processor = self._create_resume_profile_processor()
        result = await asyncio.to_thread(
            processor.apply_profile_updates,
            contact_id=contact_id,
            updates=updates,
            link_discord=link_discord,
        )
        return result.model_dump()

    def _normalize_onboarding_state(self, value: Any) -> str:
        """Normalize onboarding state for comparisons."""
        if value is None:
            return ""
        return str(value).strip().lower()

    def _format_onboarding_updated_at(self, raw_value: Any) -> str:
        """Normalize the onboarding updated-at value for display."""
        if raw_value is None:
            return "Unknown"

        raw_value_text = str(raw_value).strip()
        if not raw_value_text:
            return "Unknown"

        try:
            return datetime.strptime(raw_value_text, ESPO_DATETIME_FORMAT).strftime(
                "%Y-%m-%d %H:%M UTC"
            )
        except ValueError:
            pass

        try:
            return datetime.strptime(raw_value_text, ESPO_DATE_FORMAT).strftime(
                ESPO_DATE_FORMAT
            )
        except ValueError:
            return raw_value_text

    async def _resolve_onboarder_username(
        self, interaction: discord.Interaction, raw_onboarder: str
    ) -> str | None:
        """Resolve onboarder input into a normalized 508 username."""
        candidate = (raw_onboarder or "").strip()
        if not candidate:
            return None

        mention_match = re.fullmatch(r"<@!?(?P<user_id>\d+)>", candidate)
        if mention_match:
            discord_id = mention_match.group("user_id")
            try:
                contact = None
                if interaction.guild:
                    member = interaction.guild.get_member(int(discord_id))
                    if member:
                        contact = await self._find_contact_by_discord_user(member)
                if not contact:
                    contact = await self._find_contact_by_discord_id(discord_id)
            except ValueError:
                contact = None

            if contact:
                linked_username = self._normalize_508_username(
                    contact.get("c508Email") or ""
                )
                if linked_username:
                    return linked_username
            return None

        return self._normalize_508_username(candidate)

    def _format_contact_card(
        self,
        contact: dict[str, Any],
        interaction: discord.Interaction | None = None,
        *,
        additional_fields: list[tuple[str, str]] | None = None,
    ) -> str:
        """Build a reusable contact card text with optional additional lines."""
        email = contact.get("emailAddress", "No email")
        contact_type = contact.get("type", "Unknown")
        email_508 = contact.get("c508Email", "None")
        discord_username = contact.get("cDiscordUsername") or "No Discord"
        discord_user_id = contact.get("cDiscordUserID")
        contact_id = contact.get("id", "")

        clean_discord_username = discord_username
        if discord_username and " (ID: " in discord_username:
            clean_discord_username = discord_username.split(" (ID: ")[0]

        discord_display = clean_discord_username
        if (
            discord_user_id
            and discord_user_id != "No Discord"
            and interaction
            and interaction.guild
        ):
            try:
                member = interaction.guild.get_member(int(discord_user_id))
                if member:
                    discord_display = f"{member.mention} ({clean_discord_username})"
            except (ValueError, AttributeError):
                pass

        contact_info = f"📧 {email}\n🏷️ Type: {contact_type}"
        if contact_type in ["Candidate / Member", "Member"]:
            contact_info += (
                f"\n🏢 508 Email: {email_508}\n💬 Discord: {discord_display}"
            )

        if additional_fields:
            for label, value in additional_fields:
                normalized_value = str(value).strip() if value is not None else ""
                if normalized_value:
                    contact_info += f"\n{label}: {normalized_value}"

        if contact_id:
            profile_url = f"{self.base_url}/#Contact/view/{contact_id}"
            contact_info = f"🔗 [View in CRM]({profile_url})\n{contact_info}"

        return contact_info

    def _build_onboarding_queue_row(
        self, contact_record: dict[str, Any], status: str
    ) -> dict[str, str]:
        """Build a compact dictionary for one onboarding queue row."""
        email = str(contact_record.get("emailAddress") or "No email")
        name = str(contact_record.get("name") or "Unknown")
        contact_id = str(contact_record.get("id") or "")

        discord_user_id = contact_record.get("cDiscordUserID")
        discord_username = contact_record.get("cDiscordUsername")
        clean_discord_username = "No Discord"
        if isinstance(discord_username, str) and discord_username.strip():
            clean_discord_username = (
                discord_username.split(" (ID: ")[0]
                if " (ID: " in discord_username
                else discord_username.strip()
            )

        onboarder_value = str(contact_record.get(ONBOARDER_FIELD, "")).strip()

        return {
            "name": name,
            "email": email,
            "status": status or "Unknown",
            "onboarder": onboarder_value or "Unassigned",
            "discord_user": clean_discord_username,
            "discord_user_id": str(discord_user_id or ""),
            "onboarding_updated_at": self._format_onboarding_updated_at(
                contact_record.get("cOnboardingUpdatedAt")
            ),
            "crm_url": f"{self.base_url}/#Contact/view/{contact_id}"
            if contact_id
            else "",
            "id": contact_id,
        }

    def _build_onboarding_queue_rows(
        self,
        interaction: discord.Interaction,
        queue_entries: list[tuple[dict[str, Any], str]],
    ) -> list[dict[str, str]]:
        """Build compact per-row onboarding data."""
        rows: list[dict[str, str]] = []
        for contact_record, status in queue_entries:
            row = self._build_onboarding_queue_row(contact_record, status)

            discord_user_id = row.get("discord_user_id")
            discord_display = row.get("discord_user", "No Discord")
            if discord_user_id and interaction.guild:
                try:
                    member = interaction.guild.get_member(int(discord_user_id))
                    if member:
                        discord_display = f"{member.mention} ({discord_display})"
                except (TypeError, ValueError):
                    pass
            row["discord_user"] = discord_display
            rows.append(row)
        return rows

    def _build_onboarding_queue_page_embed(
        self,
        queue_rows: list[dict[str, str]],
        *,
        page_index: int,
        page_size: int,
    ) -> discord.Embed:
        """Build one-page onboarding queue embed."""
        if not queue_rows:
            return discord.Embed(
                title="📋 Onboarding Queue",
                description="No onboarding contacts were found.",
                color=0x0099FF,
            )

        total_rows = len(queue_rows)
        start = max(0, page_index) * page_size
        end = min(start + page_size, total_rows)
        shown_rows = queue_rows[start:end]

        embed = discord.Embed(
            title="📋 Onboarding Queue",
            description=(
                "Contacts currently outside `onboarded`, `waitlist`, and "
                f"`rejected` states. Showing {start + 1}-{end} of {total_rows}."
            ),
            color=0x0099FF,
        )

        for row in shown_rows:
            details = [
                f"📧 **Email:** {row.get('email', 'No email')}",
                f"👤 **Name:** {row.get('name', 'Unknown')}",
                f"💬 **Linked Discord:** {row.get('discord_user', 'No Discord')}",
                f"🕘 **cOnboardingUpdatedAt:** {row.get('onboarding_updated_at', 'Unknown')}",
                f"📌 **cOnboardingState:** {row.get('status', 'Unknown')}",
                f"🧑‍💼 **cOnboarder:** {row.get('onboarder', 'Unassigned')}",
            ]
            crm_url = row.get("crm_url", "")
            if crm_url:
                details.append(f"🔗 [View in CRM]({crm_url})")
            else:
                details.append("🔗 **CRM:** Unavailable")

            embed.add_field(
                name=f"Contact: {row.get('name', 'Unknown')}",
                value="\n".join(details),
                inline=False,
            )

        total_pages = (total_rows - 1) // page_size + 1
        embed.set_footer(text=f"Page {page_index + 1} of {total_pages}")
        return embed

    def _build_resume_preview_embed(
        self,
        *,
        contact_id: str,
        contact_name: str,
        result: dict[str, Any],
        link_member: discord.Member | None,
        link_discord: dict[str, str] | None = None,
    ) -> tuple[discord.Embed, dict[str, Any]]:
        """Render backend extraction result as a Discord preview embed."""

        def preview_value_limit(field_name: str, label: str) -> int:
            key = f"{field_name} {label}".casefold()
            if "seniority" in key:
                return 60
            if "skill" in key:
                return 120
            if any(
                token in key for token in ("website", "social", "linkedin", "github")
            ):
                return 120
            if "url" in key:
                return 140
            return 200

        def truncate_preview_value(
            value: str,
            *,
            field_name: str = "",
            label: str = "",
        ) -> str:
            limit = preview_value_limit(field_name, label)
            return ResumeUpdateConfirmationView._truncate_embed_field(value, limit)

        def truncate_field_value(
            value: str,
            limit: int = ResumeUpdateConfirmationView._EMBED_FIELD_LIMIT,
        ) -> str:
            return ResumeUpdateConfirmationView._truncate_embed_field(value, limit)

        def parse_website_values(value: Any) -> list[str]:
            return ResumeUpdateConfirmationView._normalize_website_links_for_reparse(
                value
            )

        def parse_skill_snapshot(value: Any) -> dict[str, tuple[str, int | None]]:
            if value is None:
                return {}
            text = str(value).strip()
            if not text or text.casefold() == "none":
                return {}
            tokens = [item.strip() for item in text.split(",") if item.strip()]
            parsed: dict[str, tuple[str, int | None]] = {}
            for token in tokens:
                name = token
                strength: int | None = None
                match = re.match(r"^(.*)\((\d+)\)$", token)
                if match:
                    name = match.group(1).strip()
                    try:
                        strength = int(match.group(2))
                    except ValueError:
                        strength = None
                name = name.strip()
                if not name:
                    continue
                normalized = normalize_skill(name)
                if not normalized:
                    continue
                key = normalized.casefold()
                if key in parsed:
                    existing_name, existing_strength = parsed[key]
                    if existing_strength is None and strength is not None:
                        parsed[key] = (existing_name, strength)
                    continue
                parsed[key] = (name, strength)
            return parsed

        def format_skill_delta(current: Any, proposed: Any) -> str:
            current_map = parse_skill_snapshot(current)
            proposed_map = parse_skill_snapshot(proposed)

            added: list[str] = []
            removed: list[str] = []
            strength_updates: list[str] = []

            for key, (name, strength) in proposed_map.items():
                if key not in current_map:
                    if strength is not None:
                        added.append(f"{name} ({strength})")
                    else:
                        added.append(name)

            for key, (name, strength) in current_map.items():
                if key not in proposed_map:
                    if strength is not None:
                        removed.append(f"{name} ({strength})")
                    else:
                        removed.append(name)

            for key, (name, strength) in proposed_map.items():
                if key not in current_map:
                    continue
                current_strength = current_map[key][1]
                if current_strength == strength:
                    continue
                if current_strength is None and strength is None:
                    continue
                before = str(current_strength) if current_strength is not None else "?"
                after = str(strength) if strength is not None else "?"
                strength_updates.append(f"{name} ({before}->{after})")

            parts: list[str] = []
            if added:
                parts.append(f"Added: {', '.join(added)}")
            if strength_updates:
                parts.append(f"Strengths: {', '.join(strength_updates)}")
            if removed:
                parts.append(f"Removed: {', '.join(removed)}")
            return "; ".join(parts)

        proposed_updates_raw = result.get("proposed_updates")
        proposed_updates: dict[str, Any] = {}
        if isinstance(proposed_updates_raw, dict):
            proposed_updates = {
                str(field): value
                for field, value in proposed_updates_raw.items()
                if value is not None
                and not (
                    isinstance(value, (dict, list, tuple, set)) and len(value) == 0
                )
                and (not isinstance(value, str) or value.strip())
            }

        changes = result.get("proposed_changes")
        new_skills = result.get("new_skills")
        skipped = result.get("skipped")
        source_enrichments = result.get("source_enrichments") or []
        existing_websites = result.get("existing_websites")
        extracted_profile = result.get("extracted_profile")

        embed = discord.Embed(
            title="🧾 Profile Parsed",
            description=f"Review extracted updates for **{contact_name}**.",
            color=0x0099FF,
        )

        if isinstance(changes, list) and changes:
            lines: list[str] = []
            location_current: dict[str, Any] = {}
            location_proposed: dict[str, Any] = {}
            non_location_changes: list[dict[str, Any]] = []
            for change in changes:
                if not isinstance(change, dict):
                    continue
                field_name = str(change.get("field", ""))
                if ResumeUpdateConfirmationView._is_location_field(field_name):
                    location_current[field_name] = change.get("current")
                    location_proposed[field_name] = change.get("proposed")
                    continue
                non_location_changes.append(change)

            if location_current or location_proposed:
                current_location = truncate_preview_value(
                    ResumeUpdateConfirmationView._format_location_summary(
                        location_current
                    ),
                    field_name="location",
                    label="Location",
                )
                proposed_location = truncate_preview_value(
                    ResumeUpdateConfirmationView._format_location_summary(
                        location_proposed
                    ),
                    field_name="location",
                    label="Location",
                )
                lines.append(
                    f"**Location**: `{current_location}` → `{proposed_location}`"
                )

            for change in non_location_changes[:8]:
                if not isinstance(change, dict):
                    continue
                field_name = str(change.get("field", ""))
                label = (
                    ResumeUpdateConfirmationView._field_label(field_name)
                    if field_name
                    else str(change.get("label", "Field"))
                )
                current = truncate_preview_value(
                    ResumeUpdateConfirmationView._format_field_value(
                        field_name, change.get("current", "None")
                    ),
                    field_name=field_name,
                    label=label,
                )
                proposed = truncate_preview_value(
                    ResumeUpdateConfirmationView._format_field_value(
                        field_name, change.get("proposed", "")
                    ),
                    field_name=field_name,
                    label=label,
                )
                if field_name == "skills":
                    delta = format_skill_delta(
                        change.get("current"), change.get("proposed")
                    )
                    if delta:
                        truncated_delta = truncate_preview_value(
                            delta, field_name=field_name, label=label
                        )
                        lines.append(f"**{label}**: `{truncated_delta}`")
                        continue
                if ResumeUpdateConfirmationView._is_link_like_field(field_name, label):
                    lines.append(
                        f"**{label}**: "
                        f"{ResumeUpdateConfirmationView._normalize_preview_value(current)} "
                        f"→ {ResumeUpdateConfirmationView._normalize_preview_value(proposed)}"
                    )
                else:
                    lines.append(f"**{label}**: `{current}` → `{proposed}`")
            embed.add_field(
                name="Proposed Changes",
                value=truncate_field_value("\n".join(lines) if lines else "No changes"),
                inline=False,
            )
        else:
            embed.add_field(
                name="Proposed Changes",
                value="No CRM field updates were extracted.",
                inline=False,
            )

        if isinstance(new_skills, list) and new_skills:
            formatted_skills = ", ".join(str(skill) for skill in new_skills[:25])
            embed.add_field(
                name="New Skills",
                value=truncate_field_value(
                    ResumeUpdateConfirmationView._truncate_embed_field(
                        formatted_skills, preview_value_limit("skills", "skills")
                    )
                ),
                inline=False,
            )

        if isinstance(skipped, list) and skipped:
            skip_lines: list[str] = []
            for item in skipped[:4]:
                if not isinstance(item, dict):
                    continue
                field = str(item.get("field", "field"))
                reason = str(item.get("reason", "Skipped"))
                label = ResumeUpdateConfirmationView._field_label(field)
                skip_lines.append(f"{label}: ({reason})")
            if skip_lines:
                embed.add_field(
                    name="Skipped",
                    value=truncate_field_value("\n".join(skip_lines)),
                    inline=False,
                )

        if isinstance(source_enrichments, list) and source_enrichments:
            enrichment_lines: list[str] = []
            for item in source_enrichments[:4]:
                if not isinstance(item, dict):
                    continue
                label = str(item.get("label", "External Source")).strip()
                origin = str(item.get("origin", "external")).strip().replace("_", " ")
                status = str(item.get("status", "")).strip().lower()
                url = str(item.get("url", "")).strip()
                detail_raw = item.get("detail")
                detail = str(detail_raw).strip() if isinstance(detail_raw, str) else ""
                if status == "used":
                    line = f"Used {label}"
                elif status == "confirmation_needed":
                    line = f"Confirm {label}"
                    if origin:
                        line += f" from {origin}"
                else:
                    line = f"Failed {label}"
                    if origin:
                        line += f" from {origin}"
                if url:
                    line += f": {url}"
                if detail:
                    line += f" ({detail})"
                enrichment_lines.append(line)
            if enrichment_lines:
                embed.add_field(
                    name="External Sources",
                    value=truncate_field_value("\n".join(enrichment_lines)),
                    inline=False,
                )

        proposed_websites = parse_website_values(proposed_updates.get("cWebsiteLink"))
        baseline_websites = parse_website_values(existing_websites)
        baseline_website_keys = {
            normalized_website_identity_key(url) for url in baseline_websites
        }
        added_websites = [
            url
            for url in proposed_websites
            if normalized_website_identity_key(url) not in baseline_website_keys
        ]
        confirmable_source_labels = {
            str(item.get("label", "")).strip().casefold()
            for item in source_enrichments
            if isinstance(item, dict)
            and str(item.get("status", "")).strip().casefold() == "confirmation_needed"
        }
        if added_websites or confirmable_source_labels:
            embed.add_field(
                name="Source Reparse",
                value=truncate_field_value(
                    "New external sources were found. Use **Reparse With New Sources** "
                    "before confirming if you want profile-source content included."
                ),
                inline=False,
            )

        if isinstance(extracted_profile, dict):
            confidence = extracted_profile.get("confidence")
            source = extracted_profile.get("source")
            if confidence is not None or source:
                embed.add_field(
                    name="Extraction",
                    value=truncate_field_value(
                        f"Source: `{source or 'unknown'}` | Confidence: `{confidence}`"
                    ),
                    inline=False,
                )
            llm_fallback_reason = extracted_profile.get("llm_fallback_reason")
            if llm_fallback_reason:
                debug_value = " ".join(
                    [
                        "File: `resume-extract-debug.json`",
                        f"Fallback: {llm_fallback_reason}",
                    ]
                )
                embed.add_field(
                    name="Debug",
                    value=truncate_field_value(debug_value),
                    inline=False,
                )
            evidence_lines: list[str] = []
            current_location_raw = str(
                extracted_profile.get("current_location_raw") or ""
            ).strip()
            current_location_source = str(
                extracted_profile.get("current_location_source") or ""
            ).strip()
            if current_location_raw:
                location_line = (
                    "Current base: "
                    f"`{truncate_preview_value(current_location_raw, label='location')}`"
                )
                if current_location_source:
                    location_line += f" ({current_location_source.replace('_', ' ')})"
                evidence_lines.append(location_line)
            current_location_evidence = str(
                extracted_profile.get("current_location_evidence") or ""
            ).strip()
            if current_location_evidence:
                evidence_lines.append(
                    "Location evidence: "
                    f"`{truncate_preview_value(current_location_evidence, label='location evidence')}`"
                )
            role_rationale = str(extracted_profile.get("role_rationale") or "").strip()
            if role_rationale:
                evidence_lines.append(
                    "Role rationale: "
                    f"`{truncate_preview_value(role_rationale, label='role rationale')}`"
                )
            if evidence_lines:
                embed.add_field(
                    name="Inference Evidence",
                    value=truncate_field_value("\n".join(evidence_lines)),
                    inline=False,
                )

        parsed_seniority = _extract_parsed_seniority(extracted_profile)
        if parsed_seniority:
            embed.add_field(
                name="Seniority",
                value=truncate_field_value(
                    f"`{_format_seniority_label(parsed_seniority)}`"
                ),
                inline=True,
            )

        if link_member:
            embed.add_field(
                name="Discord Link",
                value=truncate_field_value(
                    f"Will link contact to {link_member.mention}"
                ),
                inline=False,
            )
        elif isinstance(link_discord, dict):
            username = str(link_discord.get("username", "")).strip()
            if username:
                embed.add_field(
                    name="Discord Link",
                    value=truncate_field_value(f"Will link contact to `{username}`"),
                    inline=False,
                )

        profile_url = f"{self.base_url}/#Contact/view/{contact_id}"
        embed.add_field(name="🔗 CRM Profile", value=f"[View in CRM]({profile_url})")
        return embed, proposed_updates

    @staticmethod
    def _build_resume_extract_debug_file(
        *,
        contact_id: str,
        contact_name: str,
        attachment_id: str,
        filename: str,
        result: dict[str, Any],
    ) -> discord.File:
        extracted_profile = result.get("extracted_profile")
        profile_payload = (
            dict(extracted_profile) if isinstance(extracted_profile, dict) else {}
        )
        debug_payload = {
            "contact_id": contact_id,
            "contact_name": contact_name,
            "attachment_id": attachment_id,
            "filename": filename,
            "success": bool(result.get("success", False)),
            "source": profile_payload.get("source"),
            "confidence": profile_payload.get("confidence"),
            "llm_fallback_reason": profile_payload.get("llm_fallback_reason"),
            "raw_llm_output": profile_payload.get("raw_llm_output"),
            "raw_llm_json": profile_payload.get("raw_llm_json"),
            "normalized_extracted_profile": {
                key: value
                for key, value in profile_payload.items()
                if key not in {"raw_llm_output", "raw_llm_json"}
            },
            "proposed_updates": result.get("proposed_updates") or {},
            "proposed_changes": result.get("proposed_changes") or [],
            "source_enrichments": result.get("source_enrichments") or [],
        }
        payload_bytes = json.dumps(
            debug_payload,
            indent=2,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
        return discord.File(
            io.BytesIO(payload_bytes),
            filename="resume-extract-debug.json",
        )

    @staticmethod
    def _build_discord_role_suggestions(
        extracted_profile: dict[str, Any],
        current_discord_roles: list[str] | None = None,
    ) -> tuple[list[str], list[str]]:
        skills = extracted_profile.get("skills") or []
        primary_roles = extracted_profile.get("primary_roles") or []
        country = extracted_profile.get("address_country") or extracted_profile.get(
            "addressCountry"
        )

        if not isinstance(skills, (list, tuple, set)):
            skills = []
        if not isinstance(primary_roles, (list, tuple, set)):
            primary_roles = []

        if isinstance(country, (list, tuple, set)):
            country = next(
                (
                    entry
                    for entry in country
                    if isinstance(entry, str) and entry.strip()
                ),
                None,
            )
        if not isinstance(country, str):
            country = None

        technical = suggest_technical_discord_roles(
            [str(role).strip() for role in skills],
            [str(role).strip() for role in primary_roles],
        )
        locality = suggest_locality_discord_roles(country)

        technical = [r for r in technical if r not in DISCORD_ROLES_NEVER_SUGGEST]
        locality = [r for r in locality if r not in DISCORD_ROLES_NEVER_SUGGEST]
        technical = [
            r
            for r in technical
            if r.casefold() not in _DISCORD_ROLES_PROTECTED_FROM_APPLY_CASEFOLDED
        ]
        locality = [
            r
            for r in locality
            if r.casefold() not in _DISCORD_ROLES_PROTECTED_FROM_APPLY_CASEFOLDED
        ]

        if current_discord_roles is not None:
            existing = {role.casefold() for role in current_discord_roles}
            technical = [r for r in technical if r.casefold() not in existing]
            locality = [r for r in locality if r.casefold() not in existing]

        return technical, locality

    def _build_role_suggestions_embed(
        self,
        *,
        contact_name: str,
        technical_roles: list[str] | None = None,
        locality_roles: list[str] | None = None,
        extracted_profile: dict[str, Any] | None = None,
        current_discord_roles: list[str] | None = None,
        can_apply_discord_roles: bool = False,
    ) -> discord.Embed | None:
        """Build a separate embed suggesting Discord roles to add based on resume data.

        Only ever suggests additions — roles are never removed.
        Never suggests roles in DISCORD_ROLES_NEVER_SUGGEST.
        """
        if technical_roles is None and locality_roles is None:
            technical_roles, locality_roles = self._build_discord_role_suggestions(
                extracted_profile or {},
                current_discord_roles=current_discord_roles,
            )
        technical = technical_roles or []
        locality = locality_roles or []

        if not technical and not locality:
            return None

        embed = discord.Embed(
            title="🏷️ Suggested Discord Roles",
            description=f"Roles to **add** for **{contact_name}** based on resume — never remove existing roles.",
            color=0x57F287,
        )
        if not can_apply_discord_roles:
            embed.add_field(
                name="🔒 Link required",
                value=(
                    "This contact is not currently linked to a Discord user, so suggested roles "
                    "cannot be applied automatically. Link them first in CRM or use "
                    "`/link-discord-user`."
                ),
                inline=False,
            )

        if technical:
            embed.add_field(
                name="Technical",
                value=ResumeUpdateConfirmationView._truncate_embed_field(
                    " ".join(f"`{r}`" for r in technical)
                ),
                inline=False,
            )
        if locality:
            embed.add_field(
                name="Locality",
                value=ResumeUpdateConfirmationView._truncate_embed_field(
                    " ".join(f"`{r}`" for r in locality)
                ),
                inline=False,
            )

        return embed

    async def _run_resume_extract_and_preview(
        self,
        interaction: discord.Interaction,
        contact_id: str,
        contact_name: str,
        attachment_id: str | None,
        filename: str | None,
        link_member: discord.Member | None,
        *,
        action: str = "crm.upload_resume",
        status_message: str | None = None,
        confirmed_personal_websites: list[str] | None = None,
        confirmed_github_usernames: list[str] | None = None,
        link_discord_payload: dict[str, str] | None = None,
    ) -> bool:
        """Run extraction directly and show confirmation preview."""
        action_name = action
        normalized_attachment_id = str(attachment_id or "")
        normalized_filename = str(filename or "")
        status_text = (
            status_message
            or "📥 Profile input received. Extracting profile fields with any fetchable profile sources now..."
        )
        if link_discord_payload is None and link_member is not None:
            link_discord_payload = {
                "user_id": str(link_member.id),
                "username": str(link_member),
            }

        await interaction.followup.send(
            status_text,
            ephemeral=True,
        )

        try:
            result = await self._extract_resume_profile_direct(
                contact_id=contact_id,
                attachment_id=attachment_id,
                filename=filename,
                confirmed_personal_websites=confirmed_personal_websites,
                confirmed_github_usernames=confirmed_github_usernames,
            )
        except Exception as exc:
            logger.error(
                "Resume extraction failed contact_id=%s attachment_id=%s error=%s",
                contact_id,
                attachment_id,
                exc,
            )
            self._audit_command(
                interaction=interaction,
                action=action_name,
                result="error",
                metadata={
                    "filename": filename,
                    "attachment_id": attachment_id,
                    "stage": "extract_execute",
                    "error": str(exc),
                },
                resource_type="crm_contact",
                resource_id=str(contact_id),
            )
            await interaction.followup.send(
                "⚠️ Profile input was received, but extraction failed.",
                ephemeral=True,
            )
            return False
        if not isinstance(result, dict):
            self._audit_command(
                interaction=interaction,
                action=action_name,
                result="error",
                metadata={
                    "filename": filename,
                    "attachment_id": attachment_id,
                    "stage": "extract_malformed_result",
                },
                resource_type="crm_contact",
                resource_id=str(contact_id),
            )
            await interaction.followup.send(
                "❌ Extraction result was empty or malformed.",
                ephemeral=True,
            )
            return False

        debug_file = self._build_resume_extract_debug_file(
            contact_id=contact_id,
            contact_name=contact_name,
            attachment_id=normalized_attachment_id,
            filename=normalized_filename,
            result=result,
        )

        if not result.get("success", False):
            self._audit_command(
                interaction=interaction,
                action=action_name,
                result="error",
                metadata={
                    "filename": filename,
                    "attachment_id": attachment_id,
                    "stage": "extract_unsuccessful",
                    "error": str(result.get("error", "")),
                },
                resource_type="crm_contact",
                resource_id=str(contact_id),
            )
            await interaction.followup.send(
                f"❌ Resume extraction failed: {result.get('error') or 'Unknown error'}",
                file=debug_file,
                ephemeral=True,
            )
            return False

        embed, proposed_updates = self._build_resume_preview_embed(
            contact_id=contact_id,
            contact_name=contact_name,
            result=result,
            link_member=link_member,
            link_discord=link_discord_payload,
        )
        parsed_seniority = _extract_parsed_seniority(result.get("extracted_profile"))
        existing_websites = result.get("existing_websites") or []
        source_enrichments = result.get("source_enrichments") or []
        proposed_websites = (
            ResumeUpdateConfirmationView._normalize_website_links_for_reparse(
                proposed_updates.get("cWebsiteLink")
            )
        )
        existing_website_keys = {
            normalized_website_identity_key(url)
            for url in ResumeUpdateConfirmationView._normalize_website_links_for_reparse(
                existing_websites
            )
        }
        has_added_websites = any(
            normalized_website_identity_key(url) not in existing_website_keys
            for url in proposed_websites
        )
        has_confirmable_external_sources = any(
            isinstance(item, dict)
            and str(item.get("label", "")).strip().casefold()
            in {"personal website", "github profile"}
            and str(item.get("status", "")).strip().casefold() == "confirmation_needed"
            for item in source_enrichments
        )

        # Build role suggestions embed for reprocess actions or uploads with a linked user.
        role_suggestions_embed: discord.Embed | None = None
        suggested_discord_roles: list[str] = []
        discord_role_target_user_id: str | None = None
        can_apply_discord_roles = False
        if action_name == "crm.reprocess_profile" or (
            action_name == "crm.upload_resume" and link_member
        ):
            extracted_profile = result.get("extracted_profile") or {}
            current_discord_roles: list[str] | None = None
            if action_name == "crm.reprocess_profile":
                try:
                    discord_user_id = await asyncio.to_thread(
                        get_discord_user_id_for_contact,
                        settings,
                        contact_id,
                    )
                    if discord_user_id:
                        discord_role_target_user_id = str(discord_user_id)
                    if discord_user_id and interaction.guild:
                        guild_member = interaction.guild.get_member(
                            int(discord_user_id)
                        )
                        if guild_member:
                            current_discord_roles = [r.name for r in guild_member.roles]
                except Exception as exc:
                    logger.warning(
                        "Could not look up Discord member for role suggestions: %s",
                        exc,
                    )
            elif link_member:
                discord_role_target_user_id = str(link_member.id)
                try:
                    current_discord_roles = [r.name for r in link_member.roles]
                except Exception as exc:
                    logger.warning(
                        "Could not read linked member roles for suggestions: %s", exc
                    )
            technical_suggestions, locality_suggestions = (
                self._build_discord_role_suggestions(
                    extracted_profile=extracted_profile,
                    current_discord_roles=current_discord_roles,
                )
            )
            suggested_discord_roles = list(
                dict.fromkeys(technical_suggestions + locality_suggestions)
            )
            can_apply_discord_roles = bool(discord_role_target_user_id or link_member)
            role_suggestions_embed = self._build_role_suggestions_embed(
                contact_name=contact_name,
                technical_roles=technical_suggestions,
                locality_roles=locality_suggestions,
                can_apply_discord_roles=can_apply_discord_roles,
            )

        if (
            not proposed_updates
            and not link_member
            and not link_discord_payload
            and not parsed_seniority
            and not has_added_websites
            and not has_confirmable_external_sources
        ):
            if role_suggestions_embed is None:
                if action_name != "crm.reprocess_profile":
                    self._audit_command(
                        interaction=interaction,
                        action=action_name,
                        result="success",
                        metadata={
                            "filename": normalized_filename,
                            "attachment_id": normalized_attachment_id,
                            "stage": "preview_no_changes",
                        },
                        resource_type="crm_contact",
                        resource_id=str(contact_id),
                    )
                await interaction.followup.send(
                    embeds=[embed],
                    file=debug_file,
                    ephemeral=True,
                )
                return True

            view = ResumeUpdateConfirmationView(
                crm_cog=self,
                requester_id=interaction.user.id,
                contact_id=contact_id,
                contact_name=contact_name,
                attachment_id=normalized_attachment_id,
                filename=normalized_filename,
                proposed_updates=proposed_updates,
                link_discord=link_discord_payload,
                link_member=link_member,
                preview_action=action_name,
                parsed_seniority=parsed_seniority,
                existing_websites=existing_websites,
                source_enrichments=source_enrichments,
                preview_result=result,
                discord_role_suggestions=suggested_discord_roles,
                discord_role_target_user_id=discord_role_target_user_id,
                can_apply_discord_roles=can_apply_discord_roles,
            )
            if action_name != "crm.reprocess_profile":
                self._audit_command(
                    interaction=interaction,
                    action=action_name,
                    result="success",
                    metadata={
                        "filename": normalized_filename,
                        "attachment_id": normalized_attachment_id,
                        "stage": "preview_ready",
                        "proposed_updates_count": len(proposed_updates),
                        "role_suggestions_count": len(suggested_discord_roles),
                    },
                    resource_type="crm_contact",
                    resource_id=str(contact_id),
                )
            embeds = [embed]
            if role_suggestions_embed:
                embeds.append(role_suggestions_embed)
            preview_message = await interaction.followup.send(
                embeds=embeds,
                file=debug_file,
                view=view,
                ephemeral=True,
                wait=True,
            )
            view.preview_message = preview_message
            view.preview_embeds = list(embeds)
            return True

        view = ResumeUpdateConfirmationView(
            crm_cog=self,
            requester_id=interaction.user.id,
            contact_id=contact_id,
            contact_name=contact_name,
            attachment_id=normalized_attachment_id,
            filename=normalized_filename,
            proposed_updates=proposed_updates,
            link_discord=link_discord_payload,
            link_member=link_member,
            preview_action=action_name,
            parsed_seniority=parsed_seniority,
            existing_websites=existing_websites,
            source_enrichments=source_enrichments,
            preview_result=result,
            discord_role_suggestions=suggested_discord_roles,
            discord_role_target_user_id=discord_role_target_user_id,
            can_apply_discord_roles=can_apply_discord_roles,
        )
        if action_name != "crm.reprocess_profile":
            self._audit_command(
                interaction=interaction,
                action=action_name,
                result="success",
                metadata={
                    "filename": normalized_filename,
                    "attachment_id": normalized_attachment_id,
                    "stage": "preview_ready",
                    "proposed_updates_count": len(proposed_updates),
                    "link_member_requested": bool(link_member),
                },
                resource_type="crm_contact",
                resource_id=str(contact_id),
            )
        embeds = [embed]
        if role_suggestions_embed:
            embeds.append(role_suggestions_embed)
        preview_message = await interaction.followup.send(
            embeds=embeds,
            file=debug_file,
            view=view,
            ephemeral=True,
            wait=True,
        )
        view.preview_message = preview_message
        view.preview_embeds = list(embeds)
        return True

    async def _download_and_send_resume(
        self, interaction: discord.Interaction, contact_name: str, resume_id: str
    ) -> bool:
        """Download and send a resume file as a Discord attachment."""
        try:
            # Download the resume file
            file_content = self.espo_api.download_file(f"Attachment/file/{resume_id}")

            # Get file metadata to determine filename
            file_info = self.espo_api.request("GET", f"Attachment/{resume_id}")
            filename = file_info.get("name", f"{contact_name}_resume.pdf")

            # Create Discord file object
            file_buffer = io.BytesIO(file_content)
            discord_file = discord.File(file_buffer, filename=filename)

            await interaction.followup.send(
                f"📄 Resume for **{contact_name}**:", file=discord_file, ephemeral=True
            )
            return True

        except EspoAPIError as e:
            logger.error(f"Failed to download resume {resume_id}: {e}")
            await interaction.followup.send(
                f"❌ Failed to download resume: {str(e)}", ephemeral=True
            )
            return False

    def _check_member_role(self, interaction: discord.Interaction) -> bool:
        """Check if user has Member role or higher for resume access."""
        if not hasattr(interaction.user, "roles"):
            return False
        return check_user_roles_with_hierarchy(interaction.user.roles, ["Member"])

    def _parse_contact_skill_attrs(self, value: Any) -> dict[str, int]:
        """Parse skill attributes from a contact record into normalized strengths."""
        if value is None:
            return {}

        candidate = value
        if isinstance(candidate, str):
            raw_value = candidate.strip()
            if not raw_value:
                return {}
            parsed_payload = self._parse_json_object_with_recovery(raw_value)
            if parsed_payload is None:
                return {}
            candidate = parsed_payload

        if not isinstance(candidate, dict):
            return {}

        parsed: dict[str, int] = {}
        for raw_skill, payload in candidate.items():
            normalized_skill = self._normalize_skill(str(raw_skill))
            if not normalized_skill:
                continue

            if not isinstance(payload, dict):
                continue

            raw_strength = payload.get("strength")
            if raw_strength is None:
                continue
            try:
                strength = int(float(raw_strength))
            except (TypeError, ValueError):
                continue

            if not 1 <= strength <= 5:
                continue

            parsed[normalized_skill.casefold()] = strength

        return parsed

    def _normalize_skill(self, value: str) -> str:
        """Normalize one skill name from source data."""
        normalized = normalize_skill_list([value])
        return normalized[0] if normalized else ""

    def _parse_skill_updates(
        self, skills: str
    ) -> tuple[list[str], dict[str, int], list[str]]:
        """Parse comma-separated skills with optional `skill:level` syntax."""
        parsed_skills: list[str] = []
        requested_strengths: dict[str, int] = {}
        invalid_entries: list[str] = []
        seen: set[str] = set()

        for raw_token in skills.replace(";", ",").split(","):
            token = raw_token.strip()
            if not token:
                continue

            token_skill = token
            strength_value: int | None = None
            if ":" in token:
                token_skill, raw_strength = token.rsplit(":", 1)
                token_skill = token_skill.strip()
                raw_strength = raw_strength.strip()

                if not token_skill or not raw_strength:
                    invalid_entries.append(token)
                    continue

                try:
                    parsed_strength = int(float(raw_strength))
                except (TypeError, ValueError):
                    invalid_entries.append(token)
                    continue

                if not 1 <= parsed_strength <= 5:
                    invalid_entries.append(token)
                    continue

                strength_value = parsed_strength

            normalized_skill = self._normalize_skill(token_skill)
            if not normalized_skill:
                invalid_entries.append(token)
                continue

            key = normalized_skill.casefold()
            if key in seen:
                if strength_value is not None:
                    requested_strengths[key] = strength_value
                continue

            seen.add(key)
            parsed_skills.append(normalized_skill)
            if strength_value is not None:
                requested_strengths[key] = strength_value

        return parsed_skills, requested_strengths, invalid_entries

    def _serialize_skill_attrs(self, attrs: dict[str, int]) -> str:
        """Serialize normalized skill strengths in the CRM-compatible format."""
        payload = {
            skill.casefold(): {"strength": max(1, min(5, int(strength)))}
            for skill, strength in attrs.items()
            if skill
        }
        return json.dumps(payload, separators=(",", ":"), sort_keys=True)

    def _merge_skill_update_payload(
        self,
        contact: dict[str, Any],
        requested_skills: list[str],
        requested_strengths: dict[str, int],
    ) -> tuple[str, str]:
        """Merge requested skills with existing contact skills and attributes."""
        raw_skills = contact.get("skills", "")
        if isinstance(raw_skills, list):
            raw_skill_values = [str(item) for item in raw_skills if str(item).strip()]
        else:
            raw_skill_values = [
                item.strip() for item in str(raw_skills).split(",") if item.strip()
            ]

        existing_skills = normalize_skill_list(raw_skill_values)
        existing_skill_keys = {skill.casefold() for skill in existing_skills}
        merged_skills = list(existing_skills)
        merged_attrs = self._parse_contact_skill_attrs(contact.get("cSkillAttrs"))

        for requested_skill in requested_skills:
            key = requested_skill.casefold()
            if key not in existing_skill_keys:
                merged_skills.append(requested_skill)
                existing_skill_keys.add(key)

            requested_strength = requested_strengths.get(key)
            if requested_strength is None:
                requested_strength = merged_attrs.get(key, 3)

            merged_attrs[key] = requested_strength

        for existing_skill in merged_skills:
            key = existing_skill.casefold()
            merged_attrs.setdefault(key, 3)

        return ", ".join(merged_skills), self._serialize_skill_attrs(merged_attrs)

    def _format_requested_skills(
        self, requested_skills: list[str], contact: dict[str, Any]
    ) -> str:
        """Format requested skills with strength values from contact attributes."""
        if not requested_skills:
            return ""

        skill_attrs = self._parse_contact_skill_attrs(contact.get("cSkillAttrs"))
        if not skill_attrs:
            return ", ".join(requested_skills)

        rendered: list[str] = []
        for skill in requested_skills:
            normalized_skill = self._normalize_skill(skill)
            if not normalized_skill:
                continue

            strength = skill_attrs.get(normalized_skill.casefold())
            if strength is None:
                rendered.append(skill)
            else:
                rendered.append(f"{skill} ({strength})")

        return ", ".join(rendered)

    def _parse_search_members_inputs(self, query: str | None) -> tuple[str, list[str]]:
        """Normalize `/search-members` query text and skill filters."""
        query_value = (query or "").strip()
        raw_skills: list[str] = []

        skills_match = re.search(r"(?i)(?:^|\s)skills?\s*:\s*(.*)$", query_value)
        if skills_match:
            query_value = query_value[: skills_match.start()].strip()
            raw_skills.extend(
                item.strip()
                for item in skills_match.group(1).split(",")
                if item.strip()
            )

        return query_value, normalize_skill_list(raw_skills)

    def _contact_matches_requested_skills(
        self,
        contact: dict[str, Any],
        requested_skills: list[str],
    ) -> bool:
        """Return whether a contact satisfies all requested skills."""
        if not requested_skills:
            return True

        available_skills = {
            skill.casefold()
            for skill, _ in self._extract_contact_skills_for_view(contact)[0]
        }
        raw_skills = contact.get("skills")
        if isinstance(raw_skills, list):
            normalized_skills = normalize_skill_list(
                [str(item) for item in raw_skills if str(item).strip()]
            )
        else:
            normalized_skills = normalize_skill_list(
                [
                    item.strip()
                    for item in str(raw_skills or "").split(",")
                    if item.strip()
                ]
            )
        available_skills.update(skill.casefold() for skill in normalized_skills)
        return all(skill.casefold() in available_skills for skill in requested_skills)

    @app_commands.command(
        name="search-members", description="Search for candidates / members in the CRM"
    )
    @app_commands.describe(
        query=(
            "Name/email/Discord/ID, `me`/`self`/`myself`, or append `skills:python,sql`"
        ),
        show_skills="Show skills for matches; replaces `/view-skills`",
    )
    @require_role("Member")
    async def search_members(
        self,
        interaction: discord.Interaction,
        query: str,
        show_skills: bool = False,
    ) -> None:
        """Search for contacts in the CRM."""
        try:
            await interaction.response.defer(ephemeral=True)

            query_value, skills_list = self._parse_search_members_inputs(query)
            show_member_skills = show_skills or bool(skills_list)

            if not query_value and not skills_list:
                self._audit_command(
                    interaction=interaction,
                    action="crm.search_members",
                    result="denied",
                    metadata={"reason": "missing_query_and_skills"},
                )
                await interaction.followup.send(
                    "❌ Please provide a search term or `skills:...` to search by.",
                    ephemeral=True,
                )
                return

            search_parts = []
            if query_value:
                search_parts.append(f"`{query_value}`")
            if skills_list:
                search_parts.append(f"skills: `{', '.join(skills_list)}`")
            search_summary = ", ".join(search_parts)

            select_fields = (
                "id,name,emailAddress,c508Email,cDiscordUsername,cDiscordUserID,"
                "phoneNumber,type,resumeIds,resumeNames,resumeTypes,skills,cSkillAttrs"
            )
            where_filters: list[dict[str, Any]] = []
            search_params: dict[str, Any] = {
                "where": where_filters,
                "maxSize": 10,
                "select": select_fields,
            }
            contacts: list[dict[str, Any]]
            direct_contact: dict[str, Any] | None = None

            if query_value and self._is_hex_string(query_value):
                try:
                    candidate = self.espo_api.request("GET", f"Contact/{query_value}")
                except EspoAPIError:
                    candidate = None
                if isinstance(candidate, dict) and candidate.get("id"):
                    direct_contact = candidate

            if direct_contact is not None:
                contacts = (
                    [direct_contact]
                    if self._contact_matches_requested_skills(
                        direct_contact, skills_list
                    )
                    else []
                )
            elif query_value.casefold() in {"me", "self", "myself"}:
                target_contact = await self._find_contact_by_discord_user(
                    interaction.user,
                    select=select_fields,
                )
                if not target_contact:
                    self._audit_command(
                        interaction=interaction,
                        action="crm.search_members",
                        result="denied",
                        metadata={
                            "query": query_value,
                            "skills": skills_list,
                            "show_skills": show_skills,
                            "reason": "discord_not_linked",
                        },
                    )
                    await interaction.followup.send(
                        "❌ Your Discord account is not linked to a CRM contact. "
                        "Please ask a Steering Committee member to link your account first.",
                        ephemeral=True,
                    )
                    return

                contacts = (
                    [target_contact]
                    if self._contact_matches_requested_skills(
                        target_contact, skills_list
                    )
                    else []
                )
            else:
                if query_value:
                    discord_user_id = self._extract_discord_id_from_mention(
                        query_value
                    ) or (
                        query_value
                        if self._looks_like_discord_user_id(query_value)
                        else None
                    )
                    query_filters = [
                        {
                            "type": "contains",
                            "attribute": "name",
                            "value": query_value,
                        },
                        {
                            "type": "contains",
                            "attribute": "emailAddress",
                            "value": query_value,
                        },
                        {
                            "type": "contains",
                            "attribute": "c508Email",
                            "value": query_value,
                        },
                    ]
                    if discord_user_id:
                        query_filters.append(
                            {
                                "type": "equals",
                                "attribute": "cDiscordUserID",
                                "value": discord_user_id,
                            }
                        )
                    else:
                        query_filters.append(
                            {
                                "type": "contains",
                                "attribute": "cDiscordUsername",
                                "value": query_value,
                            }
                        )
                    search_params["where"].append(
                        {
                            "type": "or",
                            "value": query_filters,
                        }
                    )

                if skills_list:
                    search_params["where"].append(
                        {
                            "type": "arrayAllOf",
                            "attribute": "skills",
                            "value": skills_list,
                        }
                    )

                response = self.espo_api.request("GET", "Contact", search_params)
                contacts = response.get("list", [])

            if not contacts:
                self._audit_command(
                    interaction=interaction,
                    action="crm.search_members",
                    result="success",
                    metadata={
                        "query": query_value or None,
                        "skills": skills_list,
                        "contacts_found": 0,
                    },
                )
                await interaction.followup.send(
                    f"🔍 No contacts found for: {search_summary}",
                    ephemeral=True,
                )
                return

            if show_skills and len(contacts) == 1:
                target_contact = contacts[0]
                contact_id = str(target_contact.get("id") or "").strip()
                if not contact_id:
                    self._audit_command_safe(
                        interaction=interaction,
                        action="crm.search_members",
                        result="error",
                        metadata={
                            "query": query_value or None,
                            "skills": skills_list,
                            "show_skills": True,
                            "error": "missing_contact_id",
                        },
                    )
                    await interaction.followup.send(
                        "❌ Contact ID not found.", ephemeral=True
                    )
                    return

                full_contact = self.espo_api.request("GET", f"Contact/{contact_id}")
                skill_embed, skills_count, source, contact_name = (
                    self._build_contact_skills_embed(
                        full_contact,
                        target_contact=target_contact,
                        interaction=interaction,
                    )
                )

                if skills_count == 0:
                    await interaction.followup.send(
                        f"ℹ️ No skills found for **{contact_name}**.",
                        ephemeral=True,
                    )
                else:
                    await interaction.followup.send(embed=skill_embed, ephemeral=True)

                self._audit_command_safe(
                    interaction=interaction,
                    action="crm.search_members",
                    result="success",
                    metadata={
                        "query": query_value or None,
                        "skills": skills_list,
                        "show_skills": True,
                        "contacts_found": 1,
                        "skills_count": skills_count,
                        "source": source,
                    },
                    resource_type="crm_contact",
                    resource_id=contact_id,
                )
                return

            logger.info(f"Found {len(contacts)} contacts for: {search_summary}")

            # Create embed with results
            embed = discord.Embed(
                title="🔍 CRM Contact Search Results",
                description=f"Found {len(contacts)} contact(s) for: {search_summary}",
                color=0x0099FF,
            )

            # Create view with resume download buttons
            view = ResumeButtonView()

            for contact in contacts:
                name = contact.get("name", "Unknown")
                additional_fields: list[tuple[str, str]] = []

                if show_member_skills:
                    contact_skills = self._format_contact_skill_preview(contact)
                    if contact_skills:
                        additional_fields.append(("🧠 Skills", contact_skills))
                    elif skills_list:
                        requested_skills = self._format_requested_skills(
                            skills_list, contact
                        )
                        if requested_skills:
                            additional_fields.append(("🧠 Skills", requested_skills))

                contact_info = self._format_contact_card(
                    contact,
                    interaction=interaction,
                    additional_fields=additional_fields,
                )

                embed.add_field(name=f"👤 {name}", value=contact_info, inline=True)

                # Check for resume data directly from search results
                resume_ids = contact.get("resumeIds", [])
                resume_names = contact.get("resumeNames", {})

                if resume_ids and len(resume_ids) > 0:
                    # Use the last resume ID (newest uploaded)
                    last_resume_id = resume_ids[-1]
                    resume_name = resume_names.get(last_resume_id, f"{name}_resume")
                    logger.info(
                        f"Found resume for {name}: {resume_name} (ID: {last_resume_id})"
                    )
                    view.add_resume_button(name, last_resume_id)
                else:
                    logger.info(f"No resumes found for {name}")

            # Send embed with view only if there are buttons
            if view.children:
                await interaction.followup.send(embed=embed, view=view, ephemeral=True)
            else:
                await interaction.followup.send(embed=embed, ephemeral=True)

            self._audit_command(
                interaction=interaction,
                action="crm.search_members",
                result="success",
                metadata={
                    "query": query_value or None,
                    "skills": skills_list,
                    "show_skills": show_skills,
                    "skills_shown": show_member_skills,
                    "contacts_found": len(contacts),
                    "resume_button_count": len(view.children),
                },
            )

        except EspoAPIError as e:
            logger.error(f"EspoCRM API error: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.search_members",
                result="error",
                metadata={"error": str(e)},
            )
            await interaction.followup.send(
                f"❌ CRM API error: {str(e)}", ephemeral=True
            )
        except Exception as e:
            logger.error(f"Unexpected error in CRM search: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.search_members",
                result="error",
                metadata={"error": str(e)},
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while searching the CRM.",
                ephemeral=True,
            )

    @app_commands.command(
        name="assign-onboarder",
        description="Assign an onboarder to a CRM contact (Steering Committee+ only)",
    )
    @app_commands.describe(
        contact="Contact ID, 508 email, or name",
        onboarder="Onboarder 508 username or a Discord mention (mapped automatically)",
    )
    @require_role("Steering Committee")
    async def assign_onboarder(
        self, interaction: discord.Interaction, contact: str, onboarder: str
    ) -> None:
        """Assign an available onboarder and move a selected candidate to that stage."""
        try:
            await interaction.response.defer(ephemeral=True)

            onboarder_username = await self._resolve_onboarder_username(
                interaction, onboarder
            )
            if not onboarder_username:
                self._audit_command(
                    interaction=interaction,
                    action="crm.assign_onboarder",
                    result="error",
                    metadata={"contact": contact, "onboarder": onboarder},
                )
                await interaction.followup.send(
                    "❌ Could not resolve a valid 508 onboarder username. "
                    "Use a 508 username directly or a linked Discord mention.",
                    ephemeral=True,
                )
                return

            contacts = await self._search_contacts_for_lookup(contact)
            if not contacts:
                self._audit_command(
                    interaction=interaction,
                    action="crm.assign_onboarder",
                    result="error",
                    metadata={"contact": contact, "onboarder": onboarder_username},
                )
                await interaction.followup.send(
                    f"❌ No contact found for: `{contact}`", ephemeral=True
                )
                return

            if len(contacts) > 1:
                embed = discord.Embed(
                    title="⚠️ Multiple Contacts Found",
                    description=(
                        f"Found {len(contacts)} contacts for `{contact}`. "
                        "Please rerun with a more specific search term or an exact contact ID."
                    ),
                    color=0xFFA500,
                )
                for i, contact_record in enumerate(contacts[:5], 1):
                    contact_name = contact_record.get("name", "Unknown")
                    contact_info = self._format_contact_card(
                        contact_record,
                        interaction=interaction,
                        additional_fields=[
                            ("🆔 ID", str(contact_record.get("id", ""))),
                        ],
                    )
                    embed.add_field(
                        name=f"{i}. {contact_name}",
                        value=contact_info,
                        inline=False,
                    )
                await interaction.followup.send(embed=embed, ephemeral=True)
                self._audit_command(
                    interaction=interaction,
                    action="crm.assign_onboarder",
                    result="error",
                    metadata={
                        "contact": contact,
                        "onboarder": onboarder_username,
                        "contacts_found": len(contacts),
                    },
                )
                return

            target_contact = contacts[0]
            contact_id = target_contact.get("id")
            if not contact_id:
                self._audit_command(
                    interaction=interaction,
                    action="crm.assign_onboarder",
                    result="error",
                    metadata={"contact": contact, "onboarder": onboarder_username},
                )
                await interaction.followup.send(
                    "❌ Selected contact is missing an ID.", ephemeral=True
                )
                return

            full_contact = self.espo_api.request("GET", f"Contact/{contact_id}")
            if ONBOARDER_FIELD not in full_contact:
                self._audit_command(
                    interaction=interaction,
                    action="crm.assign_onboarder",
                    result="error",
                    metadata={
                        "contact_id": str(contact_id),
                        "onboarder": onboarder_username,
                        "reason": "missing_onboarder_field",
                    },
                    resource_type="crm_contact",
                    resource_id=str(contact_id),
                )
                await interaction.followup.send(
                    "❌ Could not locate the `cOnboarder` field for this CRM contact.",
                    ephemeral=True,
                )
                return

            current_state = self._normalize_onboarding_state(
                full_contact.get(ONBOARDING_STATUS_FIELD)
            )

            self.espo_api.request(
                "PUT", f"Contact/{contact_id}", {ONBOARDER_FIELD: onboarder_username}
            )

            contact_name = full_contact.get("name", "Unknown")
            try:
                await asyncio.to_thread(
                    mark_onboarder_assigned, settings, onboarder_username
                )
            except Exception:
                logger.warning(
                    "Failed recording onboarding assignment recency", exc_info=True
                )
            await interaction.followup.send(
                f"✅ Assigned **{onboarder_username}** as onboarder for "
                f"**{contact_name}** (`{contact_id}`); onboarding state remains "
                f"`{current_state or 'unset'}`.",
                ephemeral=True,
            )
            self._audit_command(
                interaction=interaction,
                action="crm.assign_onboarder",
                result="success",
                metadata={
                    "contact_id": str(contact_id),
                    "contact_name": contact_name,
                    "onboarder": onboarder_username,
                    "previous_state": current_state or None,
                },
                resource_type="crm_contact",
                resource_id=str(contact_id),
            )

        except EspoAPIError as e:
            logger.error(f"EspoCRM API error in assign_onboarder: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.assign_onboarder",
                result="error",
                metadata={"contact": contact, "onboarder": onboarder, "error": str(e)},
            )
            await interaction.followup.send(
                f"❌ CRM API error: {str(e)}", ephemeral=True
            )
        except Exception as e:
            logger.error(f"Unexpected error in assign_onboarder: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.assign_onboarder",
                result="error",
                metadata={"contact": contact, "onboarder": onboarder, "error": str(e)},
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while assigning the onboarder.",
                ephemeral=True,
            )

    @app_commands.command(
        name="view-onboarding-queue",
        description="View contacts in onboarding queue (Steering Committee+ only)",
    )
    @require_role("Steering Committee")
    async def view_onboarding_queue(self, interaction: discord.Interaction) -> None:
        """Show contacts in onboarding queue (excluding onboarded, waitlist, rejected)."""
        try:
            await interaction.response.defer(ephemeral=True)

            response = self.espo_api.request(
                "GET",
                "Contact",
                {
                    "maxSize": ONBOARDING_QUEUE_MAX_SIZE,
                    "select": (
                        "id,name,emailAddress,cDiscordUsername,cDiscordUserID,"
                        "cOnboardingState,cOnboarder,cOnboardingUpdatedAt"
                    ),
                },
            )
            contacts = response.get("list", [])

            queue_entries: list[tuple[dict[str, Any], str]] = []
            for contact_record in contacts:
                status = self._normalize_onboarding_state(
                    contact_record.get(ONBOARDING_STATUS_FIELD)
                )
                if status in EXCLUDED_ONBOARDING_STATES:
                    continue
                queue_entries.append((contact_record, status))

            if not queue_entries:
                self._audit_command(
                    interaction=interaction,
                    action="crm.view_onboarding_queue",
                    result="success",
                    metadata={"count": 0},
                )
                await interaction.followup.send(
                    "✅ No contacts found in onboarding queue.",
                    ephemeral=True,
                )
                return

            queue_entries.sort(
                key=lambda item: (item[1] or "unknown", str(item[0].get("name", "")))
            )

            queue_rows = self._build_onboarding_queue_rows(interaction, queue_entries)
            view = OnboardingQueuePagerView(
                crm_cog=self,
                interaction=interaction,
                queue_rows=queue_rows,
                page_size=ONBOARDING_QUEUE_PAGE_SIZE,
            )
            embed = view._build_embed()

            self._audit_command(
                interaction=interaction,
                action="crm.view_onboarding_queue",
                result="success",
                metadata={
                    "count": len(queue_entries),
                    "output_format": "embed_paged",
                },
            )
            if view.total_pages > 1:
                message = await interaction.followup.send(
                    embed=embed,
                    view=view,
                    wait=True,
                    ephemeral=True,
                )
                view._set_message(message)
            else:
                await interaction.followup.send(embed=embed, ephemeral=True)

        except EspoAPIError as e:
            logger.error(f"EspoCRM API error in view_onboarding_queue: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.view_onboarding_queue",
                result="error",
                metadata={"error": str(e)},
            )
            await interaction.followup.send(
                f"❌ CRM API error: {str(e)}", ephemeral=True
            )
        except Exception as e:
            logger.error(f"Unexpected error in view_onboarding_queue: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.view_onboarding_queue",
                result="error",
                metadata={"error": str(e)},
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while loading onboarding queue.",
                ephemeral=True,
            )

    @app_commands.command(
        name="crm-status", description="Check CRM API connection status"
    )
    async def crm_status(self, interaction: discord.Interaction) -> None:
        """Check if the CRM API is accessible."""
        try:
            await interaction.response.defer(ephemeral=True)

            # Try a simple API call to check connectivity
            response = self.espo_api.request("GET", "App/user")
            user_name = response.get("user", {}).get("name", "Unknown")

            embed = discord.Embed(
                title="✅ CRM Status",
                description="Connection to EspoCRM is working!",
                color=0x00FF00,
            )
            embed.add_field(name="Connected as", value=user_name, inline=True)
            embed.add_field(name="Base URL", value=settings.espo_base_url, inline=True)

            await interaction.followup.send(embed=embed, ephemeral=True)
            self._audit_command(
                interaction=interaction,
                action="crm.status",
                result="success",
                metadata={"connected_as": user_name},
            )

        except EspoAPIError as e:
            logger.error(f"EspoCRM API error: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.status",
                result="error",
                metadata={"error": str(e)},
            )
            embed = discord.Embed(
                title="❌ CRM Status",
                description=f"Failed to connect to EspoCRM: {str(e)}",
                color=0xFF0000,
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as e:
            logger.error(f"Unexpected error in CRM status: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.status",
                result="error",
                metadata={"error": str(e)},
            )
            embed = discord.Embed(
                title="❌ CRM Status",
                description="An unexpected error occurred while checking CRM status.",
                color=0xFF0000,
            )
            await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(
        name="get-resume", description="Download and send a contact's resume"
    )
    @app_commands.describe(
        query="Email address, 508 email (username, username@, or username@508.dev), or Discord username"
    )
    @require_role("Member")
    async def get_resume(self, interaction: discord.Interaction, query: str) -> None:
        """Download and send a contact's resume as a file attachment."""
        try:
            await interaction.response.defer(ephemeral=True)
            contacts = await self._search_contacts_for_lookup(
                query,
                max_size=1,
                select="id,name,emailAddress,c508Email,cDiscordUsername,resumeIds,resumeNames,resumeTypes",
                include_discord_user_search=True,
            )

            if not contacts:
                self._audit_command(
                    interaction=interaction,
                    action="crm.get_resume",
                    result="success",
                    metadata={"query": query, "contact_found": False},
                )
                await interaction.followup.send(
                    f"❌ No contact found for: `{query}`", ephemeral=True
                )
                return

            contact = contacts[0]
            contact_name = contact.get("name", "Unknown")

            # Get resume data directly from search results
            resume_ids = contact.get("resumeIds", [])
            resume_names = contact.get("resumeNames", {})

            if not resume_ids or len(resume_ids) == 0:
                self._audit_command(
                    interaction=interaction,
                    action="crm.get_resume",
                    result="success",
                    metadata={
                        "query": query,
                        "contact_found": True,
                        "has_resume": False,
                    },
                )
                await interaction.followup.send(
                    f"❌ No resume found for {contact_name}",
                    ephemeral=True,
                )
                return

            # Use the last resume (newest uploaded)
            resume_id = resume_ids[-1]
            resume_name = resume_names.get(resume_id, f"{contact_name}_resume")

            logger.info(
                f"Downloading resume for {contact_name}: {resume_name} (ID: {resume_id})"
            )

            # Use shared download method
            download_ok = await self._download_and_send_resume(
                interaction, contact_name, resume_id
            )
            self._audit_command(
                interaction=interaction,
                action="crm.get_resume",
                result="success" if download_ok else "error",
                metadata={
                    "query": query,
                    "contact_found": True,
                    "has_resume": True,
                    "download_ok": download_ok,
                },
                resource_type="crm_contact",
                resource_id=str(contact.get("id", "")),
            )

        except EspoAPIError as e:
            logger.error(f"EspoCRM API error in get_resume: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.get_resume",
                result="error",
                metadata={"query": query, "error": str(e)},
            )
            await interaction.followup.send(
                f"❌ CRM API error: {str(e)}", ephemeral=True
            )
        except Exception as e:
            logger.error(f"Unexpected error in get_resume: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.get_resume",
                result="error",
                metadata={"query": query, "error": str(e)},
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while fetching the resume.",
                ephemeral=True,
            )

    def _is_hex_string(self, s: str) -> bool:
        """Check if string looks like a hex contact ID."""
        return len(s) >= 15 and all(c in "0123456789abcdefABCDEF" for c in s)

    @staticmethod
    def _linkedin_profile_search_variants(value: str) -> list[str]:
        """Return exact-match LinkedIn profile URL variants for CRM lookup."""
        candidate = value.strip()
        if not candidate or "linkedin.com" not in candidate.casefold():
            return []
        if not candidate.casefold().startswith(("http://", "https://")):
            candidate = f"https://{candidate}"

        try:
            parsed = urlsplit(candidate)
        except ValueError:
            return []

        host = (parsed.hostname or "").casefold()
        if host.startswith("www."):
            host = host[4:]
        if host != "linkedin.com" and not host.endswith(".linkedin.com"):
            return []

        path = re.sub(r"/+", "/", parsed.path or "").rstrip("/")
        if not path:
            return []

        profile_path = path.casefold()
        if not (profile_path.startswith("/in/") or profile_path.startswith("/pub/")):
            return []

        variants: list[str] = []
        for variant in (
            value.strip(),
            f"linkedin.com{path}",
            f"linkedin.com{path}/",
            f"www.linkedin.com{path}",
            f"www.linkedin.com{path}/",
            f"http://linkedin.com{path}",
            f"http://linkedin.com{path}/",
            f"http://www.linkedin.com{path}",
            f"http://www.linkedin.com{path}/",
            f"https://linkedin.com{path}",
            f"https://linkedin.com{path}/",
            f"https://www.linkedin.com{path}",
            f"https://www.linkedin.com{path}/",
        ):
            if variant and variant not in variants:
                variants.append(variant)
        return variants

    def _build_contact_search_filters(self, search_term: str) -> list[dict[str, Any]]:
        """Build a shared list of CRM search filters for contact lookup."""
        normalized = search_term.strip()
        if not normalized:
            return []

        mention_user_id = self._extract_discord_id_from_mention(normalized)
        if mention_user_id:
            return [
                {
                    "type": "equals",
                    "attribute": "cDiscordUserID",
                    "value": mention_user_id,
                }
            ]

        if self._looks_like_discord_user_id(normalized):
            return [
                {
                    "type": "equals",
                    "attribute": "cDiscordUserID",
                    "value": normalized,
                }
            ]

        linkedin_variants = self._linkedin_profile_search_variants(normalized)
        if linkedin_variants:
            return [
                {
                    "type": "equals",
                    "attribute": LINKEDIN_FIELD,
                    "value": variant,
                }
                for variant in linkedin_variants
            ]

        search_filters: list[dict[str, Any]] = []
        has_space = " " in normalized
        has_at = "@" in normalized

        if has_at:
            local_part, _, domain = normalized.partition("@")
            configured_domain = self._migadu_mailbox_domain()
            domain_aliases = {"", configured_domain}
            if "." in configured_domain:
                domain_aliases.add(configured_domain.split(".", 1)[0])
            if local_part and domain.lower() in domain_aliases:
                normalized = f"{local_part}@{configured_domain}"

            search_filters.extend(
                [
                    {
                        "type": "equals",
                        "attribute": "emailAddress",
                        "value": normalized,
                    },
                    {"type": "equals", "attribute": "c508Email", "value": normalized},
                ]
            )
            return search_filters

        search_filters.append(
            {"type": "contains", "attribute": "name", "value": normalized}
        )
        search_filters.extend(self._build_structured_name_search_filters(normalized))
        if not has_space:
            search_filters.append(
                {
                    "type": "equals",
                    "attribute": "c508Email",
                    "value": f"{normalized}@{self._migadu_mailbox_domain()}",
                }
            )
        return search_filters

    def _looks_like_discord_user_id(self, value: str) -> bool:
        """Return whether the provided value looks like a Discord snowflake."""
        normalized = value.strip()
        return normalized.isdigit() and len(normalized) >= 15

    @staticmethod
    def _split_contact_lookup_name_tokens(value: str) -> list[str]:
        """Split a free-form lookup string into non-empty name tokens."""
        return [token.strip() for token in re.split(r"\s+", value) if token.strip()]

    def _build_structured_name_search_filters(
        self, normalized_search_term: str
    ) -> list[dict[str, Any]]:
        """Build field-aware name filters for lookups that may omit middle names."""
        tokens = self._split_contact_lookup_name_tokens(normalized_search_term)
        if len(tokens) < 2:
            return []

        first_name = tokens[0]
        last_name = tokens[-1]
        filters: list[dict[str, Any]] = [
            {
                "type": "and",
                "value": [
                    {
                        "type": "contains",
                        "attribute": "firstName",
                        "value": first_name,
                    },
                    {
                        "type": "contains",
                        "attribute": "lastName",
                        "value": last_name,
                    },
                ],
            }
        ]

        if len(tokens) == 2:
            filters.append(
                {
                    "type": "and",
                    "value": [
                        {
                            "type": "contains",
                            "attribute": "middleName",
                            "value": first_name,
                        },
                        {
                            "type": "contains",
                            "attribute": "lastName",
                            "value": last_name,
                        },
                    ],
                }
            )
            return filters

        middle_name = " ".join(tokens[1:-1]).strip()
        if middle_name:
            filters.append(
                {
                    "type": "and",
                    "value": [
                        {
                            "type": "contains",
                            "attribute": "firstName",
                            "value": first_name,
                        },
                        {
                            "type": "contains",
                            "attribute": "middleName",
                            "value": middle_name,
                        },
                        {
                            "type": "contains",
                            "attribute": "lastName",
                            "value": last_name,
                        },
                    ],
                }
            )
        return filters

    async def _search_contacts_for_lookup(
        self,
        search_term: str,
        *,
        max_size: int | None = None,
        select: str = "id,name,emailAddress,c508Email,cDiscordUsername",
        include_discord_user_search: bool = False,
    ) -> list[dict[str, Any]]:
        """Search for contacts using multiple shared criteria."""
        # Check if it looks like a hex contact ID
        if self._is_hex_string(search_term):
            try:
                response = self.espo_api.request("GET", f"Contact/{search_term}")
                if response and response.get("id"):
                    return [response]
            except EspoAPIError:
                pass  # If direct ID lookup fails, fall through to regular search

        search_filters = self._build_contact_search_filters(search_term)
        if not search_filters:
            return []

        normalized_search_term = search_term.strip()
        if (
            include_discord_user_search
            and "@" not in normalized_search_term
            and not self._looks_like_discord_user_id(normalized_search_term)
        ):
            search_filters.append(
                {
                    "type": "contains",
                    "attribute": "cDiscordUsername",
                    "value": normalized_search_term,
                }
            )

        if max_size is None:
            max_size = 10
            if self._extract_discord_id_from_mention(
                normalized_search_term
            ) or self._looks_like_discord_user_id(normalized_search_term):
                max_size = 1

        search_params = {
            "where": [{"type": "or", "value": search_filters}],
            "maxSize": max_size,
            "select": select,
        }

        response = self.espo_api.request("GET", "Contact", search_params)
        contacts: list[dict[str, Any]] = response.get("list", [])

        # Deduplicate contacts by ID to avoid showing duplicates
        seen_ids = set()
        deduplicated_contacts = []
        for contact in contacts:
            contact_id = contact.get("id")
            if contact_id and contact_id not in seen_ids:
                seen_ids.add(contact_id)
                deduplicated_contacts.append(contact)

        return deduplicated_contacts

    @staticmethod
    def _resume_file_extension(filename: str | None) -> str:
        return document_file_extension(filename)

    async def _validate_resume_attachment(
        self,
        *,
        interaction: discord.Interaction,
        action: str,
        attachment: discord.Attachment,
        failure_result: Literal["denied", "error"],
    ) -> bool:
        resume_config = self._resume_processor_config()
        file_extension = self._resume_file_extension(attachment.filename)
        if file_extension not in resume_config.allowed_attachment_suffixes:
            self._audit_command_safe(
                interaction=interaction,
                action=action,
                result=failure_result,
                metadata={
                    "filename": attachment.filename,
                    "reason": "invalid_file_type",
                },
            )
            await interaction.followup.send(
                "❌ Invalid file type. "
                f"Upload a {resume_config.allowed_file_extensions_label} file.\n"
                f"You uploaded: `{attachment.filename}`",
                ephemeral=True,
            )
            return False

        if attachment.size > resume_config.max_file_size_bytes:
            self._audit_command_safe(
                interaction=interaction,
                action=action,
                result=failure_result,
                metadata={
                    "filename": attachment.filename,
                    "size_bytes": attachment.size,
                    "reason": "file_too_large",
                },
            )
            await interaction.followup.send(
                f"❌ File too large. Maximum size is {resume_config.max_file_size_mb}MB.\n"
                f"Your file: {attachment.size / (1024 * 1024):.1f}MB",
                ephemeral=True,
            )
            return False

        return True

    @staticmethod
    def _is_valid_resume_name_candidate(value: str) -> bool:
        normalized = value.strip()
        if len(normalized) < 2:
            return False
        if not any(char.isalpha() for char in normalized):
            return False
        normalized_token = normalize_resume_name_token(normalized)
        if is_reserved_resume_name_token(normalized):
            return False
        if normalized.endswith(":") and len(normalized_token.split()) <= 3:
            return False
        return True

    def _extract_resume_text(
        self,
        file_content: bytes,
        *,
        filename: str | None,
    ) -> str:
        extension = self._resume_file_extension(filename)
        extracted_text = ""

        try:
            extracted_text = extract_document_text(file_content, filename=filename)
        except Exception as exc:
            logger.warning(
                "Failed to extract resume text filename=%s extension=%s error=%s",
                filename,
                extension,
                exc,
            )

        if extracted_text:
            return extracted_text
        return file_content.decode("utf-8", errors="ignore")

    def _extract_resume_contact_hints(
        self,
        file_content: bytes,
        *,
        filename: str | None = None,
    ) -> dict[str, Any]:
        """Extract contact-identifying signals and shared resume fields from bytes."""
        profile = self._extract_resume_profile(file_content, filename=filename)
        emails: list[str] = []
        if profile.email:
            emails.append(profile.email)
        for raw_email in getattr(profile, "additional_emails", []) or []:
            if raw_email and raw_email not in emails:
                emails.append(raw_email)
        return {
            "emails": emails,
            "github_usernames": [profile.github_username]
            if profile.github_username
            else [],
            "linkedin_urls": [profile.linkedin_url] if profile.linkedin_url else [],
            "phone": profile.phone,
            "name": profile.name,
            "address_country": profile.address_country,
            "address_state": profile.address_state,
            "timezone": profile.timezone,
            "address_city": profile.address_city,
            "description": profile.description,
            "primary_roles": profile.primary_roles,
            "seniority_level": profile.seniority_level,
            "skills": profile.skills,
            "availability": profile.availability,
            "rate_range": profile.rate_range,
            "referred_by": profile.referred_by,
        }

    async def _extract_resume_contact_hints_async(
        self,
        file_content: bytes,
        *,
        filename: str | None = None,
    ) -> dict[str, Any]:
        """Extract contact hints without blocking the event loop."""
        return await asyncio.to_thread(
            self._extract_resume_contact_hints,
            file_content,
            filename=filename,
        )

    def _extract_resume_profile(
        self,
        file_content: bytes,
        *,
        filename: str | None = None,
    ) -> Any:
        """Extract resume profile fields and cache per-file-content results."""
        cache = self._resume_profile_cache
        cache_key = (hash(file_content), self._resume_file_extension(filename))
        if cache and cache[0] == cache_key:
            return cache[1]

        text = self._extract_resume_text(file_content, filename=filename)
        profile = self.resume_extractor.extract(text)
        self._resume_profile_cache = (cache_key, profile)
        return profile

    def _extract_resume_name_fallback(
        self,
        file_content: bytes,
        *,
        filename: str | None = None,
    ) -> str:
        """Simple name heuristic fallback when extraction did not return a name."""
        text = self._extract_resume_text(file_content, filename=filename)
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        for line in lines[:40]:
            candidate = line.strip()
            if not candidate:
                continue
            if len(candidate) < 2:
                continue
            if "@" in candidate or "http" in candidate.lower():
                continue
            if not self._is_valid_resume_name_candidate(candidate):
                continue
            if len(candidate) <= 70:
                return candidate
        return "Unknown Contact"

    def _format_inferred_attempts(self, attempts: list[dict[str, Any]] | None) -> str:
        if not attempts:
            return ""

        formatted: list[str] = []
        for attempt in attempts:
            if not isinstance(attempt, dict):
                continue
            method = str(attempt.get("method", "")).strip()
            value = str(attempt.get("value", "")).strip()
            if not method or not value:
                continue
            formatted.append(f"{method}: `{value}`")

        return ", ".join(formatted)

    @staticmethod
    def _normalize_timezone(value: Any) -> str | None:
        if not isinstance(value, str):
            return None

        raw = value.strip().replace(" ", "")
        if not raw:
            return None

        utc_pattern = re.search(
            r"(?i)\b(?:utc|gmt)\s*([+-]\d{1,2}(?:[:.]?[0-5]?\d)?)\b", raw
        )
        if utc_pattern:
            raw = utc_pattern.group(1)
        if raw.lower() in {"utc", "gmt"}:
            return "UTC+00:00"

        if raw[0] not in {"+", "-"}:
            return None
        match = re.match(r"([+-])(\d{1,2})(?::?([0-5]?\d))?$", raw)
        if not match:
            return None

        sign = match.group(1)
        try:
            hours = int(match.group(2))
        except Exception:
            return None
        if not 0 <= hours <= 14:
            return None

        minutes = match.group(3)
        if minutes is None:
            minutes_value = 0
        else:
            try:
                minutes_value = int(minutes)
            except Exception:
                return None
            if minutes_value > 59:
                return None

        return f"UTC{sign}{hours:02d}:{minutes_value:02d}"

    def _build_inference_lookup_summary(
        self,
        *,
        file_content: bytes,
        attempts: list[dict[str, Any]] | None,
        hints: dict[str, Any] | None = None,
        filename: str | None = None,
    ) -> str:
        """Build a user-facing description of resume-derived lookup values."""
        attempts_text = self._format_inferred_attempts(attempts)
        if attempts_text:
            return f"\nTried contact lookups: {attempts_text}"

        if hints is None:
            hints = self._extract_resume_contact_hints(file_content, filename=filename)

        def _to_values(raw_values: Any) -> list[str]:
            values: list[str] = []
            if not isinstance(raw_values, list):
                return values
            for item in raw_values:
                if not isinstance(item, str):
                    continue
                normalized = item.strip()
                if normalized and normalized not in values:
                    values.append(normalized)
            return values

        email_values = _to_values(hints.get("emails"))
        github_usernames = _to_values(hints.get("github_usernames"))
        linkedin_urls = _to_values(hints.get("linkedin_urls"))

        summary_parts: list[str] = []
        if email_values:
            summary_parts.append(
                "emails: " + ", ".join(f"`{value}`" for value in email_values)
            )
        if github_usernames:
            summary_parts.append(
                "github usernames: "
                + ", ".join(f"`{value}`" for value in github_usernames)
            )
        if linkedin_urls:
            summary_parts.append(
                "linkedin URLs: " + ", ".join(f"`{value}`" for value in linkedin_urls)
            )

        if not summary_parts:
            return ""

        return "\nParsed resume identifiers: " + "; ".join(summary_parts)

    async def _build_inference_lookup_summary_async(
        self,
        *,
        file_content: bytes,
        attempts: list[dict[str, Any]] | None,
        hints: dict[str, Any] | None = None,
        filename: str | None = None,
    ) -> str:
        """Build lookup summary without blocking the event loop."""
        return await asyncio.to_thread(
            self._build_inference_lookup_summary,
            file_content=file_content,
            attempts=attempts,
            hints=hints,
            filename=filename,
        )

    def _build_resume_parsed_identity_summary(
        self,
        file_content: bytes,
        *,
        hints: dict[str, Any] | None = None,
        filename: str | None = None,
    ) -> str:
        """Build a short display summary of parsed contact identity fields."""
        if hints is None:
            hints = self._extract_resume_contact_hints(file_content, filename=filename)
        parsed_name = str(hints.get("name") or "").strip()
        if not self._is_valid_resume_name_candidate(parsed_name):
            parsed_name = self._extract_resume_name_fallback(
                file_content, filename=filename
            )

        emails = hints.get("emails", [])
        if not isinstance(emails, list):
            emails = []
        primary_email = "No email parsed"
        if emails:
            raw_email = str(emails[0]).strip()
            if raw_email:
                primary_email = raw_email

        return (
            f"\nParsed contact details: name=`{parsed_name}`, email=`{primary_email}`"
        )

    async def _build_resume_parsed_identity_summary_async(
        self,
        file_content: bytes,
        *,
        hints: dict[str, Any] | None = None,
        filename: str | None = None,
    ) -> str:
        """Build parsed identity summary without blocking the event loop."""
        return await asyncio.to_thread(
            self._build_resume_parsed_identity_summary,
            file_content,
            hints=hints,
            filename=filename,
        )

    def _extract_resume_name_hint(
        self, file_content: bytes, *, filename: str | None = None
    ) -> str:
        """Best-effort contact name extraction from resume text."""
        hints = self._extract_resume_contact_hints(file_content, filename=filename)
        extracted_name = str(hints.get("name") or "").strip()
        if self._is_valid_resume_name_candidate(extracted_name):
            return extracted_name
        return self._extract_resume_name_fallback(file_content, filename=filename)

    def _populate_name_fields(
        self, payload: dict[str, Any], *, source_name: str
    ) -> None:
        """Populate firstName and lastName fields for CRM contact creation payloads."""
        first_name, last_name = self.resume_extractor.split_name(
            full_name=source_name,
            first_name_hint=str(payload.get("firstName", "")).strip() or None,
            last_name_hint=str(payload.get("lastName", "")).strip() or None,
        )
        payload["firstName"] = first_name
        payload["lastName"] = last_name

    def _build_resume_create_contact_payload(
        self,
        file_content: bytes,
        *,
        filename: str | None = None,
    ) -> dict[str, Any]:
        """Build a minimal contact create payload from resume hints."""
        hints = self._extract_resume_contact_hints(file_content, filename=filename)
        name = self._extract_resume_name_hint(file_content, filename=filename)
        contact_name = name if name != "Unknown Contact" else "Resume Candidate"
        emails = hints.get("emails", [])
        github_usernames = hints.get("github_usernames", [])
        linkedin_urls = hints.get("linkedin_urls", [])
        if not isinstance(emails, list):
            emails = []
        if not isinstance(github_usernames, list):
            github_usernames = []
        if not isinstance(linkedin_urls, list):
            linkedin_urls = []

        payload: dict[str, Any] = {
            "type": "Prospect",
            "name": contact_name,
        }
        self._populate_name_fields(payload, source_name=contact_name)

        normalized_emails = [
            str(email).strip()
            for email in emails
            if isinstance(email, str) and str(email).strip()
        ]
        preferred_email = next(
            (
                email
                for email in normalized_emails
                if not email.casefold().endswith("@508.dev")
            ),
            None,
        )
        fallback_508_email = next(
            (
                email
                for email in normalized_emails
                if email.casefold().endswith("@508.dev")
            ),
            None,
        )
        selected_email = preferred_email or fallback_508_email
        if selected_email:
            if selected_email.casefold().endswith("@508.dev"):
                payload["c508Email"] = selected_email
            else:
                payload["emailAddress"] = selected_email
            return payload

        for github_username in github_usernames:
            normalized = (
                str(github_username).strip() if isinstance(github_username, str) else ""
            )
            if normalized:
                payload["cGitHubUsername"] = normalized
                return payload

        for linkedin_url in linkedin_urls:
            normalized = (
                str(linkedin_url).strip() if isinstance(linkedin_url, str) else ""
            )
            if normalized:
                payload[LINKEDIN_FIELD] = normalized
                return payload

        phone = hints.get("phone")
        if isinstance(phone, str) and phone.strip():
            payload["phoneNumber"] = phone.strip()

        return payload

    async def _build_resume_create_contact_payload_async(
        self,
        file_content: bytes,
        *,
        filename: str | None = None,
    ) -> dict[str, Any]:
        """Build contact payload without blocking the event loop."""
        return await asyncio.to_thread(
            self._build_resume_create_contact_payload,
            file_content,
            filename=filename,
        )

    def _discord_display_name(self, user: discord.User | discord.Member) -> str:
        """Format Discord username for CRM fields."""
        raw_username = getattr(user, "name", "")
        username = raw_username.strip() if isinstance(raw_username, str) else ""
        discriminator = getattr(user, "discriminator", "0")
        if (
            isinstance(discriminator, str)
            and discriminator.strip()
            and discriminator.strip() != "0"
            and discriminator.strip().isdigit()
        ):
            return f"{username}#{discriminator.strip()}"
        return username

    def _discord_link_fields(self, user: discord.Member) -> dict[str, str]:
        """Build CRM fields used to persist Discord linkage."""
        return {
            "cDiscordUsername": self._discord_display_name(user),
            "cDiscordUserID": str(user.id),
        }

    def _sync_local_people_discord_link(
        self,
        *,
        contact: dict[str, Any],
        user: discord.Member,
        discord_display: str,
    ) -> bool:
        """Best-effort local people-cache update after a CRM Discord link."""
        contact_id = str(contact.get("id") or "").strip()
        if not contact_id:
            return False
        try:
            return (
                upsert_person_discord_link(
                    settings,
                    crm_contact_id=contact_id,
                    discord_user_id=str(user.id),
                    discord_username=discord_display,
                    name=str(contact.get("name") or "").strip() or None,
                    email=str(contact.get("emailAddress") or "").strip() or None,
                    email_508=str(contact.get("c508Email") or "").strip() or None,
                )
                is not None
            )
        except Exception as exc:
            logger.warning(
                "Failed updating local people Discord link cache contact_id=%s user_id=%s: %s",
                contact_id,
                user.id,
                exc,
            )
            return False

    def _contact_discord_user_id(self, contact: dict[str, Any]) -> str | None:
        """Return the stored Discord user ID when present.

        Fall back to legacy usernames that embed the Discord ID as
        ``... (ID: 123456789)`` when ``cDiscordUserID`` is missing.
        """
        raw_value = contact.get("cDiscordUserID")
        if raw_value is not None:
            normalized = str(raw_value).strip()
            if normalized and normalized != "No Discord":
                return normalized

        legacy_username = str(contact.get("cDiscordUsername") or "").strip()
        if not legacy_username or legacy_username == "No Discord":
            return None

        legacy_match = re.search(r"\(ID:\s*(\d+)\)\s*$", legacy_username)
        if legacy_match is None:
            return None

        legacy_id = legacy_match.group(1).strip()
        return legacy_id or None

    def _contact_discord_username(self, contact: dict[str, Any]) -> str | None:
        """Return the stored Discord username without legacy embedded IDs."""
        raw_value = contact.get("cDiscordUsername")
        if raw_value is None:
            return None
        normalized = str(raw_value).strip()
        if not normalized or normalized == "No Discord":
            return None
        if " (ID: " in normalized:
            normalized = normalized.split(" (ID: ", 1)[0].strip()
        return normalized or None

    def _fallback_contact_name_for_discord_user(self, user: discord.Member) -> str:
        display_name = str(getattr(user, "display_name", "")).strip()
        if display_name:
            return display_name
        username = str(getattr(user, "name", "")).strip()
        if username:
            return username
        return f"Discord User {user.id}"

    def _build_contact_payload_for_link_user(
        self,
        *,
        user: discord.Member,
        file_content: bytes,
        filename: str | None = None,
    ) -> dict[str, Any]:
        """Build contact payload from resume hints plus explicit Discord linkage."""
        payload = self._build_resume_create_contact_payload(
            file_content=file_content,
            filename=filename,
        )
        parsed_name = str(payload.get("name", "")).strip()
        if not parsed_name or parsed_name == "Resume Candidate":
            payload["name"] = self._fallback_contact_name_for_discord_user(user)
            payload.pop("firstName", None)
            payload.pop("lastName", None)
        self._populate_name_fields(
            payload, source_name=str(payload.get("name", "")).strip()
        )
        payload.update(self._discord_link_fields(user))
        return payload

    async def _build_contact_payload_for_link_user_async(
        self,
        *,
        user: discord.Member,
        file_content: bytes,
        filename: str | None = None,
    ) -> dict[str, Any]:
        """Build link-user payload without blocking the event loop."""
        return await asyncio.to_thread(
            self._build_contact_payload_for_link_user,
            user=user,
            file_content=file_content,
            filename=filename,
        )

    async def _search_contacts_by_field(
        self, *, field: str, value: str, max_size: int = 10
    ) -> list[dict[str, Any]]:
        """Search contacts using an exact field equals match."""
        select_fields = [
            "id",
            "name",
            "emailAddress",
            "c508Email",
            "cDiscordUsername",
            "cGitHubUsername",
        ]
        if field not in select_fields:
            select_fields.append(field)
        search_params = {
            "where": [{"type": "equals", "attribute": field, "value": value}],
            "maxSize": max_size,
            "select": ",".join(select_fields),
        }

        response = self.espo_api.request("GET", "Contact", search_params)
        contacts: list[dict[str, Any]] = response.get("list", [])

        deduplicated_contacts: list[dict[str, Any]] = []
        seen_ids = set()
        for contact in contacts:
            contact_id = contact.get("id")
            if contact_id and contact_id not in seen_ids:
                seen_ids.add(contact_id)
                deduplicated_contacts.append(contact)

        return deduplicated_contacts

    async def _infer_contact_from_resume(
        self, file_content: bytes, *, filename: str | None = None
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Infer target contact from resume identifiers."""
        hints = await self._extract_resume_contact_hints_async(
            file_content,
            filename=filename,
        )
        attempts: list[dict[str, Any]] = []
        emails = hints.get("emails", [])
        if not isinstance(emails, list):
            emails = []
        for email in emails:
            attempts.append({"method": "email", "value": email})
            contacts = await self._search_contacts_for_lookup(email)
            if len(contacts) == 1:
                return contacts[0], {
                    "method": "email",
                    "value": email,
                    "attempts": attempts,
                    "hints": hints,
                }
            if len(contacts) > 1:
                return None, {
                    "method": "email",
                    "value": email,
                    "reason": "multiple_matches",
                    "attempts": attempts,
                    "hints": hints,
                }

        github_usernames = hints.get("github_usernames", [])
        if not isinstance(github_usernames, list):
            github_usernames = []
        for github_username in github_usernames:
            attempts.append({"method": "github", "value": github_username})
            contacts = await self._search_contacts_by_field(
                field="cGitHubUsername", value=github_username
            )
            if len(contacts) == 1:
                return contacts[0], {
                    "method": "github",
                    "value": github_username,
                    "attempts": attempts,
                    "hints": hints,
                }
            if len(contacts) > 1:
                return None, {
                    "method": "github",
                    "value": github_username,
                    "reason": "multiple_matches",
                    "attempts": attempts,
                    "hints": hints,
                }

        linkedin_urls = hints.get("linkedin_urls", [])
        if not isinstance(linkedin_urls, list):
            linkedin_urls = []
        for linkedin_url in linkedin_urls:
            attempts.append({"method": "linkedin", "value": linkedin_url})
            contacts = await self._search_contacts_by_field(
                field=LINKEDIN_FIELD, value=linkedin_url
            )
            if len(contacts) == 1:
                return contacts[0], {
                    "method": "linkedin",
                    "value": linkedin_url,
                    "attempts": attempts,
                    "hints": hints,
                }
            if len(contacts) > 1:
                return None, {
                    "method": "linkedin",
                    "value": linkedin_url,
                    "reason": "multiple_matches",
                    "attempts": attempts,
                    "hints": hints,
                }

        return None, {
            "reason": "no_matching_contact",
            "attempts": attempts,
            "hints": hints,
        }

    async def _perform_discord_linking(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        contact: dict[str, Any],
        allow_overwrite: bool = False,
    ) -> bool:
        """Shared method to perform Discord user linking to a contact."""
        try:
            contact_id = contact.get("id")
            contact_name = contact.get("name", "Unknown")

            # Prepare the Discord username for storage (without ID) and display
            discord_display = self._discord_display_name(user)
            discord_user_id = str(user.id)
            existing_discord_user_id = self._contact_discord_user_id(contact)
            existing_discord_username = self._contact_discord_username(contact)

            if (
                existing_discord_user_id == discord_user_id
                and existing_discord_username == discord_display
            ):
                self._sync_local_people_discord_link(
                    contact=contact,
                    user=user,
                    discord_display=discord_display,
                )
                self._audit_command_safe(
                    interaction=interaction,
                    action="crm.link_discord_user.execute",
                    result="success",
                    metadata={
                        "linked_user_id": discord_user_id,
                        "linked_username": user.name,
                        "contact_name": contact_name,
                        "no_op": True,
                    },
                    resource_type="crm_contact",
                    resource_id=str(contact_id),
                )
                await interaction.followup.send(
                    f"ℹ️ Nothing changed. **{contact_name}** is already linked to "
                    f"{user.mention} ({discord_display}).",
                    ephemeral=True,
                )
                return True

            if (
                existing_discord_user_id is not None
                and existing_discord_user_id != discord_user_id
                and not allow_overwrite
            ):
                self._audit_command_safe(
                    interaction=interaction,
                    action="crm.link_discord_user.execute",
                    result="success",
                    metadata={
                        "linked_user_id": discord_user_id,
                        "linked_username": user.name,
                        "contact_name": contact_name,
                        "overwrite_confirmation_required": True,
                        "existing_linked_user_id": existing_discord_user_id,
                    },
                    resource_type="crm_contact",
                    resource_id=str(contact_id),
                )
                await interaction.followup.send(
                    "⚠️ This contact is already linked to a different Discord user: "
                    f"`{existing_discord_username or 'Unknown user'}` "
                    f"(ID: `{existing_discord_user_id}`). Click **Overwrite** only if "
                    f"you want to replace it with {user.mention} ({discord_display}, "
                    f"ID: `{discord_user_id}`).",
                    view=DiscordLinkOverwriteConfirmationView(
                        crm_cog=self,
                        contact=contact,
                        user=user,
                        requester_id=interaction.user.id,
                    ),
                    ephemeral=True,
                )
                return False

            # Update the contact's Discord username and user ID
            update_data = self._discord_link_fields(user)

            update_response = self.espo_api.request(
                "PUT", f"Contact/{contact_id}", update_data
            )

            if update_response:
                self._sync_local_people_discord_link(
                    contact=contact,
                    user=user,
                    discord_display=discord_display,
                )

                # Create success embed
                embed = discord.Embed(
                    title="✅ Discord User Linked",
                    description="Successfully linked Discord user to CRM contact (updated username and user ID)",
                    color=0x00FF00,
                )
                embed.add_field(
                    name="👤 Contact", value=f"{contact_name}", inline=False
                )
                embed.add_field(
                    name="📧 Email",
                    value=f"{contact.get('c508Email') or contact.get('emailAddress', 'N/A')}",
                    inline=True,
                )
                embed.add_field(
                    name="💬 Discord User",
                    value=f"{user.mention} ({discord_display})",
                    inline=True,
                )
                # Add CRM link
                if contact_id:
                    profile_url = f"{self.base_url}/#Contact/view/{contact_id}"
                    embed.add_field(
                        name="🔗 CRM Profile",
                        value=f"[View in CRM]({profile_url})",
                        inline=True,
                    )

                await interaction.followup.send(embed=embed, ephemeral=True)

                logger.info(
                    f"Discord user {user.name} (ID: {user.id}) linked to CRM contact "
                    f"{contact_name} (ID: {contact_id}) by {interaction.user.name}"
                )
                self._audit_command(
                    interaction=interaction,
                    action="crm.link_discord_user.execute",
                    result="success",
                    metadata={
                        "linked_user_id": str(user.id),
                        "linked_username": user.name,
                        "contact_name": contact_name,
                    },
                    resource_type="crm_contact",
                    resource_id=str(contact_id),
                )
                return True
            else:
                self._audit_command(
                    interaction=interaction,
                    action="crm.link_discord_user.execute",
                    result="error",
                    metadata={
                        "linked_user_id": str(user.id),
                        "contact_name": contact_name,
                        "error": "crm_update_failed",
                    },
                    resource_type="crm_contact",
                    resource_id=str(contact_id),
                )
                await interaction.followup.send(
                    "❌ Failed to update contact in CRM. Please try again.",
                    ephemeral=True,
                )
                return False

        except EspoAPIError as e:
            logger.error(f"EspoCRM API error in _perform_discord_linking: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.link_discord_user.execute",
                result="error",
                metadata={"linked_user_id": str(user.id), "error": str(e)},
            )
            await interaction.followup.send(
                f"❌ CRM API error: {str(e)}", ephemeral=True
            )
            return False
        except Exception as e:
            logger.error(f"Unexpected error in _perform_discord_linking: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.link_discord_user.execute",
                result="error",
                metadata={"linked_user_id": str(user.id), "error": str(e)},
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while linking the user.",
                ephemeral=True,
            )
            return False

    async def _show_contact_choices(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        search_term: str,
        contacts: list[dict[str, Any]],
    ) -> None:
        """Show contact choices when multiple results found."""
        embed = discord.Embed(
            title="🔍 Multiple Contacts Found",
            description=f"Found {len(contacts)} contacts for `{search_term}`. Click a button below to link the Discord user.",
            color=0xFFA500,
        )

        # Create view with contact selection buttons
        view = ContactSelectionView(user, search_term)

        for i, contact in enumerate(contacts[:5], 1):  # Show max 5
            name = contact.get("name", "Unknown")
            email = contact.get("emailAddress", "No email")
            email_508 = contact.get("c508Email", "No 508 email")
            contact_id = contact.get("id", "")

            contact_info = (
                f"📧 {email}\n🏢 508 Email: {email_508}\n🆔 ID: `{contact_id}`"
            )
            embed.add_field(name=f"{i}. {name}", value=contact_info, inline=True)

            # Add button for this contact
            view.add_contact_button(contact)

        embed.add_field(
            name="💡 Tip",
            value="Click the button for the contact you want to link, or use the contact ID for exact matching.",
            inline=False,
        )

        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    def _normalize_508_username(self, value: str | None) -> str | None:
        """Normalize a 508 username candidate."""
        if not value:
            return None

        normalized = value.strip()
        if not normalized:
            return None

        normalized = normalized.lstrip("@").strip()
        normalized = " ".join(normalized.split())
        if not normalized:
            return None

        if "@" in normalized:
            username, _, domain = normalized.partition("@")
            if not username:
                return None
            if domain.lower() in {"", "508", "508.dev"}:
                return username.lower()
            return username.lower()

        return normalized.lower()

    async def _resolve_verified_by(
        self, interaction: discord.Interaction, verified_by: str
    ) -> str | None:
        """Resolve verifier.

        If a value is provided:
            - If it looks like a Discord mention, try to resolve from CRM using the
              linked Discord user ID.
            - Otherwise normalize directly as a 508 username.

        If no value is provided, resolve the invoker from CRM first by Discord ID, then by
        Discord username.
        """
        if verified_by.strip():
            match = re.match(r"^<@!?(\d+)>$", verified_by.strip())
            if match and interaction.guild:
                member = interaction.guild.get_member(int(match.group(1)))
                if member:
                    contact = await self._find_contact_by_discord_user(member)
                    if contact:
                        candidate = self._normalize_508_username(
                            contact.get("c508Email") or ""
                        )
                        if candidate:
                            return candidate
                    member_name = member.name if isinstance(member.name, str) else ""
                    return self._normalize_508_username(member_name)

            return self._normalize_508_username(verified_by)

        return await self._resolve_verified_by_from_interaction_user(interaction)

    async def _resolve_verified_by_from_interaction_user(
        self, interaction: discord.Interaction
    ) -> str | None:
        """Resolve verifier using the invoking Discord user."""
        user = interaction.user
        if not user:
            return None

        contact = await self._find_contact_by_discord_user(user)
        if contact:
            candidate = self._normalize_508_username(contact.get("c508Email") or "")
            if candidate:
                return candidate

        raw_username = getattr(user, "name", "")
        discord_username = self._normalize_508_username(
            raw_username if isinstance(raw_username, str) else ""
        )
        if discord_username:
            return discord_username

        return None

    def _discord_username_search_candidates(
        self, user: discord.User | discord.Member
    ) -> list[str]:
        """Build candidate usernames for Discord-backed CRM lookup."""
        raw_username = getattr(user, "name", "")
        username = raw_username.strip() if isinstance(raw_username, str) else ""
        candidates: list[str] = []
        for candidate in (
            self._discord_display_name(user),
            username,
            self._normalize_508_username(username),
        ):
            normalized_candidate = str(candidate or "").strip()
            if normalized_candidate and normalized_candidate not in candidates:
                candidates.append(normalized_candidate)
        return candidates

    async def _find_contact_by_discord_user(
        self,
        user: discord.User | discord.Member,
        *,
        select: str = (
            "id,name,emailAddress,c508Email,cDiscordUsername,cDiscordUserID"
        ),
    ) -> dict[str, Any] | None:
        """Find a contact by Discord ID first, then by Discord username."""
        if getattr(user, "id", None):
            contact = await self._find_contact_by_discord_id(
                str(user.id),
                select=select,
            )
            if contact:
                return contact

        for discord_username in self._discord_username_search_candidates(user):
            contact = await self._find_contact_by_discord_username(
                discord_username,
                select=select,
            )
            if contact:
                return contact

        return None

    async def _find_contact_by_discord_username(
        self,
        discord_username: str,
        *,
        select: str = (
            "id,name,emailAddress,c508Email,cDiscordUsername,cDiscordUserID"
        ),
    ) -> dict[str, Any] | None:
        """Find a contact by Discord username."""
        search_params = {
            "where": [
                {
                    "type": "equals",
                    "attribute": "cDiscordUsername",
                    "value": discord_username,
                }
            ],
            "maxSize": 1,
            "select": select,
        }

        response = self.espo_api.request("GET", "Contact", search_params)
        contacts = response.get("list", [])
        return contacts[0] if contacts else None

    async def _parse_verified_at(self, raw_verified_at: str | None) -> str:
        """Parse an ID verification date or default to today."""
        if not raw_verified_at or not raw_verified_at.strip():
            return date.today().isoformat()

        value = raw_verified_at.strip()
        normalized = " ".join(value.replace(",", " ").split())

        for fmt in (
            "%B %d %Y",
            "%b %d %Y",
            "%d %B %Y",
            "%d %b %Y",
        ):
            try:
                return datetime.strptime(normalized, fmt).date().isoformat()
            except ValueError:
                continue

        normalized_numeric = re.sub(r"[./\s]+", "-", value)
        for fmt in (
            "%Y-%m-%d",
            "%d-%m-%Y",
            "%d-%m-%y",
            "%m-%d-%Y",
            "%m-%d-%y",
        ):
            try:
                return datetime.strptime(normalized_numeric, fmt).date().isoformat()
            except ValueError:
                continue

        raise ValueError(f"Invalid verified_at format: '{raw_verified_at}'.")

    async def _search_contacts_for_mark_id_verification(
        self, search_term: str
    ) -> list[dict[str, Any]]:
        """Search for contacts for ID verification."""
        contacts = await self._search_contacts_for_lookup(search_term)
        return contacts

    async def _mark_id_verified_for_contact(
        self,
        interaction: discord.Interaction,
        contact: dict[str, Any],
        verified_by: str,
        verified_at: str,
        id_type: str | None,
        allow_overwrite: bool = False,
    ) -> bool:
        """Persist ID verification metadata to CRM."""
        contact_id = contact.get("id")
        contact_name = contact.get("name", "Unknown")

        if not contact_id:
            self._audit_command(
                interaction=interaction,
                action="crm.mark_id_verified",
                result="error",
                metadata={
                    "verified_by": verified_by,
                    "verified_at": verified_at,
                    "error": "contact_id_missing",
                },
            )
            await interaction.followup.send("❌ Contact ID not found.", ephemeral=True)
            return False

        try:
            current_contact = self.espo_api.request("GET", f"Contact/{contact_id}")
        except EspoAPIError as exc:
            logger.error(
                f"Failed to fetch contact before marking ID verification: {exc}"
            )
            self._audit_command(
                interaction=interaction,
                action="crm.mark_id_verified",
                result="error",
                metadata={
                    "contact_id": str(contact_id),
                    "verified_by": verified_by,
                    "verified_at": verified_at,
                    "error": "contact_lookup_failed",
                },
                resource_type="crm_contact",
                resource_id=str(contact_id),
            )
            await interaction.followup.send(
                "❌ Failed to load current verification data from CRM.",
                ephemeral=True,
            )
            return False

        existing_verified_by = str(
            current_contact.get(ID_VERIFIED_BY_FIELD, "") or ""
        ).strip()
        existing_verified_at = str(
            current_contact.get(ID_VERIFIED_AT_FIELD, "") or ""
        ).strip()
        normalized_verified_by = verified_by.strip()
        normalized_verified_at = verified_at.strip()

        verified_by_conflict = (
            bool(existing_verified_by)
            and existing_verified_by != normalized_verified_by
        )
        verified_at_conflict = (
            bool(existing_verified_at)
            and existing_verified_at != normalized_verified_at
        )
        needs_confirmation = verified_by_conflict or verified_at_conflict

        if needs_confirmation and not allow_overwrite:
            self._audit_command(
                interaction=interaction,
                action="crm.mark_id_verified",
                result="denied",
                metadata={
                    "contact_id": str(contact_id),
                    "contact_name": contact_name,
                    "verified_by": verified_by,
                    "verified_at": verified_at,
                    "existing_verified_by": existing_verified_by,
                    "existing_verified_at": existing_verified_at,
                    "reason": "overwrite_confirmation_needed",
                },
                resource_type="crm_contact",
                resource_id=str(contact_id),
            )
            confirm_view = MarkIdVerifiedOverwriteConfirmationView(
                crm_cog=self,
                interaction=interaction,
                contact=current_contact,
                verified_by=normalized_verified_by,
                verified_at=normalized_verified_at,
                id_type=id_type,
            )
            await interaction.followup.send(
                (
                    "⚠️ This contact is already ID verified.\n"
                    f"- Current verifier: {existing_verified_by}\n"
                    f"- Current date: {existing_verified_at}\n"
                    f"- New verifier: {normalized_verified_by}\n"
                    f"- New date: {normalized_verified_at}\n\n"
                    "Select **Overwrite** only if you want to replace existing values."
                ),
                view=confirm_view,
                ephemeral=True,
            )
            return False

        payload = {
            ID_VERIFIED_AT_FIELD: verified_at,
            ID_VERIFIED_BY_FIELD: verified_by,
        }
        if id_type:
            payload[ID_VERIFIED_TYPE_FIELD] = id_type

        try:
            update_response = self.espo_api.request(
                "PUT", f"Contact/{contact_id}", payload
            )
            if update_response:
                embed = discord.Embed(
                    title="✅ ID Verified",
                    description=f"Marked **{contact_name}** as ID verified.",
                    color=0x00FF00,
                )
                embed.add_field(name="📅 Verified at", value=verified_at, inline=True)
                embed.add_field(name="✅ Verified by", value=verified_by, inline=True)
                if id_type:
                    embed.add_field(name="🆔 ID type", value=id_type, inline=True)
                profile_url = f"{self.base_url}/#Contact/view/{contact_id}"
                embed.add_field(
                    name="🔗 CRM Profile",
                    value=f"[View in CRM]({profile_url})",
                    inline=True,
                )
                await interaction.followup.send(embed=embed, ephemeral=True)

                self._audit_command(
                    interaction=interaction,
                    action="crm.mark_id_verified",
                    result="success",
                    metadata={
                        "contact_id": str(contact_id),
                        "verified_by": verified_by,
                        "verified_at": verified_at,
                    },
                    resource_type="crm_contact",
                    resource_id=str(contact_id),
                )
                return True

            self._audit_command(
                interaction=interaction,
                action="crm.mark_id_verified",
                result="error",
                metadata={
                    "contact_id": str(contact_id),
                    "verified_by": verified_by,
                    "verified_at": verified_at,
                    "error": "crm_update_failed",
                },
                resource_type="crm_contact",
                resource_id=str(contact_id),
            )
            await interaction.followup.send(
                "❌ Failed to update contact in CRM. Please try again.",
                ephemeral=True,
            )
            return False

        except EspoAPIError as exc:
            logger.error(f"Failed to update contact ID verification: {exc}")
            self._audit_command(
                interaction=interaction,
                action="crm.mark_id_verified",
                result="error",
                metadata={
                    "contact_id": str(contact_id),
                    "verified_by": verified_by,
                    "verified_at": verified_at,
                    "error": str(exc),
                },
                resource_type="crm_contact",
                resource_id=str(contact_id),
            )
            await interaction.followup.send(
                f"❌ CRM API error: {str(exc)}", ephemeral=True
            )
            return False
        except Exception as exc:
            logger.error(f"Unexpected error marking ID verification: {exc}")
            self._audit_command(
                interaction=interaction,
                action="crm.mark_id_verified",
                result="error",
                metadata={
                    "contact_id": str(contact_id),
                    "verified_by": verified_by,
                    "verified_at": verified_at,
                    "error": str(exc),
                },
                resource_type="crm_contact",
                resource_id=str(contact_id),
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while marking ID verification.",
                ephemeral=True,
            )
            return False

    async def _show_mark_id_verified_contact_choices(
        self,
        interaction: discord.Interaction,
        search_term: str,
        contacts: list[dict[str, Any]],
        verified_by: str,
        verified_at: str,
        id_type: str | None,
    ) -> None:
        """Show contact choices when multiple candidates are found."""
        embed = discord.Embed(
            title="🔍 Multiple Contacts Found",
            description=(
                f"Found {len(contacts)} contacts for `{search_term}`. "
                "Select the correct person to mark as ID verified."
            ),
            color=0xFFA500,
        )

        view = MarkIdVerifiedSelectionView(
            crm_cog=self,
            requester_id=interaction.user.id,
            verified_by=verified_by,
            verified_at=verified_at,
            id_type=id_type,
        )

        for i, contact in enumerate(contacts[:5], 1):
            name = contact.get("name", "Unknown")
            email = contact.get("emailAddress", "No email")
            email_508 = contact.get("c508Email", "No 508 email")
            contact_id = contact.get("id", "")
            contact_info = (
                f"📧 {email}\n🏢 508 Email: {email_508}\n🆔 ID: `{contact_id}`"
            )
            embed.add_field(name=f"{i}. {name}", value=contact_info, inline=True)
            view.add_contact_button(contact)

        embed.add_field(
            name="💡 Tip",
            value="Select the contact button to continue, or rerun with a more specific term.",
            inline=False,
        )

        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    async def _show_create_sso_user_contact_choices(
        self,
        interaction: discord.Interaction,
        search_term: str,
        contacts: list[dict[str, Any]],
    ) -> None:
        """Show contact choices when multiple SSO provisioning candidates are found."""
        embed = discord.Embed(
            title="🔍 Multiple Contacts Found",
            description=(
                f"Found {len(contacts)} contacts for `{search_term}`. "
                "Select the correct person to create or link their SSO user."
            ),
            color=0xFFA500,
        )

        view = CreateSSOUserSelectionView(
            crm_cog=self,
            requester_id=interaction.user.id,
            search_term=search_term,
            original_interaction=interaction,
        )

        for i, contact in enumerate(contacts[:5], 1):
            name = contact.get("name", "Unknown")
            email = self._contact_508_email(contact) or (
                self._contact_preferred_email(contact) or "No email"
            )
            contact_id = contact.get("id", "")
            contact_info = f"📧 {email}\n🆔 ID: `{contact_id}`"
            embed.add_field(name=f"{i}. {name}", value=contact_info, inline=True)
            view.add_contact_button(contact)

        embed.add_field(
            name="💡 Tip",
            value="Select the contact button to continue, or rerun with a more specific term.",
            inline=False,
        )

        message = await interaction.followup.send(
            embed=embed,
            view=view,
            ephemeral=True,
            wait=True,
        )
        view.set_message(message)

    async def _show_reprocess_resume_contact_choices(
        self,
        interaction: discord.Interaction,
        search_term: str,
        contacts: list[dict[str, Any]],
    ) -> None:
        """Show contact choices when multiple candidates are found for reprocessing."""
        embed = discord.Embed(
            title="🔍 Multiple Contacts Found",
            description=(
                f"Found {len(contacts)} contacts for `{search_term}`. "
                "Select the correct person to reprocess their profile inputs."
            ),
            color=0xFFA500,
        )

        view = ReprocessResumeSelectionView(
            crm_cog=self,
            requester_id=interaction.user.id,
            search_term=search_term,
        )

        for i, contact in enumerate(contacts[:5], 1):
            name = contact.get("name", "Unknown")
            email = contact.get("emailAddress", "No email")
            email_508 = contact.get("c508Email", "No 508 email")
            contact_id = contact.get("id", "")
            resume_name = self._extract_latest_resume_name_from_contact(contact)
            has_resume = self._contact_has_resume(contact)
            has_profile_sources = self._contact_has_external_profile_sources(contact)
            resume_status = resume_name or ("on file" if has_resume else "missing")
            source_status = "profile sources on file" if has_profile_sources else "none"
            contact_info = (
                f"📧 {email}\n🏢 508 Email: {email_508}\n"
                f"📄 Resume: {resume_status}\n"
                f"🌐 External Sources: {source_status}\n🆔 ID: `{contact_id}`"
            )
            embed.add_field(name=f"{i}. {name}", value=contact_info, inline=True)
            view.add_contact_button(contact)

        embed.add_field(
            name="💡 Tip",
            value=(
                "Select the contact button to continue. Contacts without a resume "
                "and without CRM profile sources will hand off to `/upload-resume`."
            ),
            inline=False,
        )

        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    @staticmethod
    async def _find_matching_sso_user(
        client: AuthentikClient, *, username: str, email: str
    ) -> dict[str, Any] | None:
        matches = await asyncio.to_thread(
            client.find_users_by_username_or_email, username=username, email=email
        )
        if len(matches) > 1:
            raise ValueError(
                "Multiple Authentik users matched this CRM contact. "
                "Resolve the duplicate manually before linking."
            )
        return matches[0] if matches else None

    async def _create_sso_user_with_reconciliation(
        self, client: AuthentikClient, *, username: str, email: str, name: str
    ) -> tuple[dict[str, Any], bool]:
        try:
            user = await asyncio.to_thread(
                client.create_user, username=username, name=name, email=email
            )
        except AuthentikAPIError:
            logger.warning(
                "Authentik create_user failed username=%s status=%s; checking for a matching user",
                username,
                client.status_code,
            )
            match = await self._find_matching_sso_user(
                client, username=username, email=email
            )
            if match is None:
                raise
            return match, False
        return user, True

    async def _resolve_sso_recovery_email_stage(self, client: AuthentikClient) -> str:
        return await asyncio.to_thread(
            client.resolve_email_stage_id,
            stage_id=self._contact_text_value(
                settings.authentik_recovery_email_stage_id
            ),
            stage_name=(
                self._contact_text_value(settings.authentik_recovery_email_stage_name)
                or "default-recovery-email"
            ),
        )

    async def _write_crm_sso_id(
        self, contact: dict[str, Any], contact_id: str, user_id: int
    ) -> None:
        await asyncio.to_thread(
            self.espo_api.request,
            "PUT",
            f"Contact/{contact_id}",
            {SSO_ID_FIELD: str(user_id)},
        )
        contact[SSO_ID_FIELD] = str(user_id)

    async def _execute_sso_user_provisioning(
        self,
        *,
        contact: dict[str, Any],
    ) -> SSOProvisioningResult:
        """Create or link one Authentik SSO user for one CRM contact."""
        contact_id = str(contact.get("id") or "")
        if not contact_id:
            raise ValueError("Selected contact is missing a CRM ID.")

        contact_name = self._contact_text_value(contact.get("name")) or "Unknown"
        username, email = self._resolve_sso_identity_for_contact(contact)
        client = self._authentik_client()

        user: dict[str, Any]
        user_id: int
        crm_updated = False
        created = False
        freshly_created = False
        recovered_existing_after_create_error = False
        recovery_email_error: str | None = None

        linked_sso_id = self._crm_sso_id(contact)
        if linked_sso_id is not None:
            user = await asyncio.to_thread(client.get_user, linked_sso_id)
            user_id = self._validate_authentik_user_for_contact(
                user,
                expected_username=username,
                expected_email=email,
            )
        else:
            match = await self._find_matching_sso_user(
                client, username=username, email=email
            )
            if match is not None:
                user_id = self._validate_authentik_user_for_contact(
                    match,
                    expected_username=username,
                    expected_email=email,
                )
            else:
                recovery_email_stage_id = await self._resolve_sso_recovery_email_stage(
                    client
                )
                user, freshly_created = await self._create_sso_user_with_reconciliation(
                    client, username=username, email=email, name=contact_name
                )
                created = freshly_created
                recovered_existing_after_create_error = not freshly_created

                try:
                    user_id = self._validate_authentik_user_for_contact(
                        user,
                        expected_username=username,
                        expected_email=email,
                    )
                except ValueError as exc:
                    if freshly_created:
                        try:
                            partial_user_id = self._authentik_user_pk(user)
                        except ValueError:
                            partial_user_id = None
                        raise SSOProvisioningPartialError(
                            str(exc),
                            partial_user_id=partial_user_id,
                            partial_success="sso_created_validation_failed",
                        ) from exc
                    raise

                if freshly_created:
                    try:
                        await asyncio.to_thread(
                            client.send_recovery_email,
                            user_id=user_id,
                            email_stage=recovery_email_stage_id,
                        )
                    except AuthentikAPIError as exc:
                        logger.warning(
                            "create_sso_user recovery email failed contact_id=%s username=%s user_id=%s stage_id=%s error=%s",
                            contact_id,
                            username,
                            user_id,
                            recovery_email_stage_id,
                            exc,
                        )
                        recovery_email_error = self._sanitize_error_message_for_discord(
                            exc
                        )

            try:
                await self._write_crm_sso_id(contact, contact_id, user_id)
            except EspoAPIError as exc:
                if freshly_created or recovered_existing_after_create_error:
                    partial_success = (
                        "sso_created_crm_update_failed"
                        if freshly_created
                        else "sso_reconciled_crm_update_failed"
                    )
                    raise SSOProvisioningPartialError(
                        str(exc),
                        partial_user_id=user_id,
                        partial_success=partial_success,
                    ) from exc
                raise
            crm_updated = True

        return SSOProvisioningResult(
            contact_id=contact_id,
            contact_name=contact_name,
            username=username,
            email=email,
            user_id=user_id,
            created=created,
            freshly_created=freshly_created,
            recovered_existing_after_create_error=recovered_existing_after_create_error,
            crm_updated=crm_updated,
            recovery_email_error=recovery_email_error,
        )

    async def _create_or_link_sso_user_for_contact(
        self,
        *,
        interaction: discord.Interaction,
        contact: dict[str, Any],
        search_term: str,
    ) -> None:
        """Create or link one Authentik SSO user for one CRM contact."""
        try:
            result = await self._execute_sso_user_provisioning(contact=contact)

            message_lines = [
                (
                    "✅ Created SSO user and linked the CRM contact."
                    if result.created
                    else (
                        "✅ Linked the existing SSO user to the CRM contact."
                        if result.crm_updated
                        else "✅ CRM contact is already linked to the matching SSO user."
                    )
                ),
                f"Contact: `{result.contact_name}`",
                f"CRM ID: `{result.contact_id}`",
                f"SSO user ID: `{result.user_id}`",
                f"Username: `{result.username}`",
                f"Email: `{result.email}`",
            ]
            if result.created:
                if result.recovery_email_error is None:
                    message_lines.append("Recovery email: sent.")
                else:
                    message_lines.append(
                        f"Recovery email failed: `{result.recovery_email_error}`"
                    )
            else:
                message_lines.append(
                    "Recovery email not sent because the user already existed."
                )

            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_sso_user",
                result="success",
                metadata={
                    "search_term": search_term,
                    "contact_id": result.contact_id,
                    "username": result.username,
                    "email": result.email,
                    "sso_user_id": result.user_id,
                    "created": result.created,
                    "freshly_created": result.freshly_created,
                    "recovered_existing_after_create_error": (
                        result.recovered_existing_after_create_error
                    ),
                    "crm_updated": result.crm_updated,
                    "recovery_email_error": result.recovery_email_error,
                },
                resource_type="crm_contact",
                resource_id=result.contact_id,
            )
            await interaction.followup.send(
                "\n".join(message_lines),
                ephemeral=True,
            )
        except SSOProvisioningPartialError as exc:
            message = self._sanitize_error_message_for_discord(exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_sso_user",
                result="error",
                metadata={
                    "search_term": search_term,
                    "partial_user_id": exc.partial_user_id,
                    "error": message,
                    "partial_success": exc.partial_success,
                },
            )
            if exc.partial_success == "sso_created_crm_update_failed":
                await interaction.followup.send(
                    "⚠️ Created the SSO user, but failed to update CRM "
                    f"`{SSO_ID_FIELD}`.\nSSO user ID: `{exc.partial_user_id}`\n"
                    f"Error: `{message}`",
                    ephemeral=True,
                )
            elif exc.partial_success == "sso_reconciled_crm_update_failed":
                await interaction.followup.send(
                    "⚠️ Recovered the SSO user after the create request failed, "
                    f"but failed to update CRM `{SSO_ID_FIELD}`.\n"
                    f"SSO user ID: `{exc.partial_user_id}`\n"
                    f"Error: `{message}`",
                    ephemeral=True,
                )
            else:
                partial_id_line = (
                    f"\nSSO user ID: `{exc.partial_user_id}`"
                    if exc.partial_user_id is not None
                    else ""
                )
                await interaction.followup.send(
                    "⚠️ Created the SSO user, but failed to validate the Authentik "
                    f"response locally.{partial_id_line}\nError: `{message}`",
                    ephemeral=True,
                )
        except ValueError as exc:
            message = self._sanitize_error_message_for_discord(exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_sso_user",
                result="error",
                metadata={"search_term": search_term, "reason": message},
            )
            await interaction.followup.send(
                f"❌ {message}",
                ephemeral=True,
            )
        except EspoAPIError as exc:
            message = self._sanitize_error_message_for_discord(exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_sso_user",
                result="error",
                metadata={"search_term": search_term, "error": message},
            )
            await interaction.followup.send(
                f"❌ CRM API error: {message}",
                ephemeral=True,
            )
        except AuthentikAPIError as exc:
            message = self._sanitize_error_message_for_discord(exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_sso_user",
                result="error",
                metadata={"search_term": search_term, "error": message},
            )
            await interaction.followup.send(
                f"❌ Authentik API error: {message}",
                ephemeral=True,
            )
        except Exception as exc:
            logger.error("Unexpected error in create_sso_user: %s", exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_sso_user",
                result="error",
                metadata={"search_term": search_term, "error": str(exc)},
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while creating the SSO user.",
                ephemeral=True,
            )

    async def _create_migadu_mailbox_for_contact(
        self,
        *,
        contact: dict[str, Any],
        mailbox_username: str,
    ) -> MailboxProvisioningResult:
        """Create or reuse the contact's 508 mailbox and sync CRM."""
        contact_id = str(contact.get("id") or "")
        if not contact_id:
            raise ValueError("Selected contact is missing a CRM ID.")

        target_email, local_part = self._normalize_mailbox_request(mailbox_username)
        existing_email = self._normalize_508_email(contact.get("c508Email"))

        if existing_email is not None:
            if existing_email != target_email:
                raise ValueError(
                    "CRM contact already has a different 508 email: "
                    f"`{existing_email}`."
                )
            return MailboxProvisioningResult(
                email=existing_email,
                created=False,
                crm_updated=False,
                backup_email="",
                newsletter_error=await self._add_emails_to_newsletter(
                    [
                        existing_email,
                        self._contact_text_value(contact.get("emailAddress")) or "",
                    ]
                ),
            )

        backup_email = self._normalize_full_email(
            contact.get("emailAddress"),
            field_label="CRM primary email",
        )
        contact_name = self._contact_text_value(contact.get("name")) or local_part
        request = MigaduMailboxCreateRequest(
            local_part=local_part,
            backup_email=backup_email,
            name=contact_name,
        )
        mailbox = await asyncio.to_thread(self._migadu_client().create_mailbox, request)
        created_address = str(mailbox.get("address") or target_email).strip().lower()
        if created_address != target_email:
            raise MailboxProvisioningPartialError(
                "Migadu created a mailbox but returned a different address "
                f"`{created_address}` than requested `{target_email}`. "
                "CRM, SSO, and Outline were not updated.",
                mailbox_email=created_address,
                partial_success="mailbox_created_address_mismatch",
            )

        newsletter_error = await self._add_emails_to_newsletter(
            [target_email, backup_email]
        )

        try:
            await asyncio.to_thread(
                self.espo_api.request,
                "PUT",
                f"Contact/{contact_id}",
                {"c508Email": target_email},
            )
        except EspoAPIError as exc:
            raise MailboxProvisioningPartialError(
                str(exc),
                mailbox_email=target_email,
                partial_success="mailbox_created_crm_update_failed",
                newsletter_error=newsletter_error,
            ) from exc
        contact["c508Email"] = target_email

        return MailboxProvisioningResult(
            email=target_email,
            created=True,
            crm_updated=True,
            backup_email=backup_email,
            newsletter_error=newsletter_error,
        )

    async def _invite_outline_user_for_contact(
        self,
        *,
        interaction: discord.Interaction,
        contact: dict[str, Any],
        email: str,
    ) -> bool:
        """Invite the contact to Outline using the provided 508 email."""
        contact_name = self._contact_text_value(contact.get("name"))
        await self._invite_outline_user(
            interaction=interaction,
            email=email,
            name=contact_name,
        )
        return True

    def _outline_invite_email_for_contact(self, contact: dict[str, Any]) -> str:
        """Resolve the email address to invite to Outline for a CRM contact."""
        email = self._contact_508_email(contact) or self._contact_text_value(
            contact.get("emailAddress")
        )
        return self._normalize_full_email(email, field_label="Outline invite email")

    async def _invite_outline_user(
        self,
        *,
        interaction: discord.Interaction,
        email: str,
        name: str | None = None,
    ) -> None:
        """Invite one email address through the backend-owned Outline client."""
        invite_name = name or email.partition("@")[0]
        actor = self._outline_invitation_actor_payload(interaction)
        await asyncio.to_thread(
            self._post_outline_invitation,
            email=email,
            name=invite_name,
            actor=actor,
        )

    async def _invite_outline_user_for_contact_flow(
        self,
        *,
        interaction: discord.Interaction,
        contact: dict[str, Any],
        search_term: str,
    ) -> None:
        """Invite one CRM contact to Outline and report the result."""
        try:
            contact_id = str(contact.get("id") or "")
            if not contact_id:
                raise ValueError("Selected contact is missing a CRM ID.")

            contact_name = self._contact_text_value(contact.get("name")) or "Unknown"
            email = self._outline_invite_email_for_contact(contact)
            await self._invite_outline_user(
                interaction=interaction,
                email=email,
                name=contact_name,
            )

            self._audit_command_safe(
                interaction=interaction,
                action="crm.invite_outline_user",
                result="success",
                metadata={
                    "search_term": search_term,
                    "contact_id": contact_id,
                    "email": email,
                },
                resource_type="crm_contact",
                resource_id=contact_id,
            )
            await interaction.followup.send(
                "✅ Outline invite sent.\n"
                f"Contact: `{contact_name}`\n"
                f"CRM ID: `{contact_id}`\n"
                f"Email: `{email}`",
                ephemeral=True,
            )
        except OutlineAPIError as exc:
            logger.exception("Outline invite failed for CRM contact")
            message = self._sanitize_error_message_for_discord(exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.invite_outline_user",
                result="error",
                metadata={
                    "search_term": search_term,
                    "stage": "outline",
                    "error": message,
                },
            )
            await interaction.followup.send(
                f"❌ Outline invite failed: {message}",
                ephemeral=True,
            )
        except ValueError as exc:
            message = self._sanitize_error_message_for_discord(exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.invite_outline_user",
                result="denied",
                metadata={"search_term": search_term, "reason": message},
            )
            await interaction.followup.send(f"❌ {message}", ephemeral=True)

    async def _invite_outline_user_for_email_flow(
        self,
        *,
        interaction: discord.Interaction,
        email: str,
        search_term: str,
    ) -> None:
        """Invite one direct email address to Outline and report the result."""
        try:
            normalized_email = self._normalize_full_email(
                email,
                field_label="Outline invite email",
            )
            await self._invite_outline_user(
                interaction=interaction,
                email=normalized_email,
            )

            self._audit_command_safe(
                interaction=interaction,
                action="crm.invite_outline_user",
                result="success",
                metadata={
                    "search_term": search_term,
                    "email": normalized_email,
                    "direct_email": True,
                },
            )
            await interaction.followup.send(
                f"✅ Outline invite sent.\nEmail: `{normalized_email}`",
                ephemeral=True,
            )
        except OutlineAPIError as exc:
            logger.exception("Outline invite failed for direct email")
            message = self._sanitize_error_message_for_discord(exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.invite_outline_user",
                result="error",
                metadata={
                    "search_term": search_term,
                    "email": email,
                    "direct_email": True,
                    "stage": "outline",
                    "error": message,
                },
            )
            await interaction.followup.send(
                f"❌ Outline invite failed: {message}",
                ephemeral=True,
            )
        except ValueError as exc:
            message = self._sanitize_error_message_for_discord(exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.invite_outline_user",
                result="denied",
                metadata={
                    "search_term": search_term,
                    "email": email,
                    "direct_email": True,
                    "reason": message,
                },
            )
            await interaction.followup.send(f"❌ {message}", ephemeral=True)

    async def _execute_user_accounts_provisioning(
        self,
        *,
        interaction: discord.Interaction,
        contact: dict[str, Any],
        mailbox_username: str,
    ) -> UserAccountsProvisioningResult:
        """Create mailbox, SSO user, and Outline invite for one contact."""
        contact_id = str(contact.get("id") or "")
        if not contact_id:
            raise ValueError("Selected contact is missing a CRM ID.")

        self._validate_user_accounts_provisioning_config(
            interaction=interaction,
            contact=contact,
            mailbox_username=mailbox_username,
        )
        await self._ensure_outline_invitation_backend_ready(interaction=interaction)
        contact_name = self._contact_text_value(contact.get("name")) or "Unknown"
        mailbox = await self._create_migadu_mailbox_for_contact(
            contact=contact,
            mailbox_username=mailbox_username,
        )
        sso = await self._execute_sso_user_provisioning(contact=contact)
        outline_invited = await self._invite_outline_user_for_contact(
            interaction=interaction,
            contact=contact,
            email=mailbox.email,
        )

        return UserAccountsProvisioningResult(
            contact_id=contact_id,
            contact_name=contact_name,
            email=mailbox.email,
            mailbox=mailbox,
            sso=sso,
            outline_invited=outline_invited,
        )

    def _validate_user_accounts_provisioning_config(
        self,
        *,
        interaction: discord.Interaction,
        contact: dict[str, Any],
        mailbox_username: str,
    ) -> None:
        """Validate required account clients before creating any resources."""
        self._authentik_client()
        self._validate_outline_invitation_backend_config(interaction=interaction)

        target_email, _local_part = self._normalize_mailbox_request(mailbox_username)
        existing_email = self._normalize_508_email(contact.get("c508Email"))
        if existing_email is None:
            self._migadu_client()
        elif existing_email != target_email:
            raise ValueError(
                f"CRM contact already has a different 508 email: `{existing_email}`."
            )

    @staticmethod
    def _created_or_reused_label(created: bool) -> str:
        return "created" if created else "already existed/reused"

    async def _create_user_accounts_for_contact(
        self,
        *,
        interaction: discord.Interaction,
        contact: dict[str, Any],
        search_term: str,
        mailbox_username: str,
    ) -> None:
        """Create all user accounts for a selected CRM contact."""
        try:
            result = await self._execute_user_accounts_provisioning(
                interaction=interaction,
                contact=contact,
                mailbox_username=mailbox_username,
            )
        except OutlineInvitationPreflightError as exc:
            message = self._sanitize_error_message_for_discord(exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_user_accounts",
                result="error",
                metadata={
                    "search_term": search_term,
                    "mailbox_username": mailbox_username,
                    "stage": "outline_preflight",
                    "error": message,
                },
            )
            await interaction.followup.send(
                "❌ Outline invitation readiness failed before provisioning. "
                f"No mailbox or SSO account was created: {message}",
                ephemeral=True,
            )
        except MailboxProvisioningPartialError as exc:
            message = self._sanitize_error_message_for_discord(exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_user_accounts",
                result="error",
                metadata={
                    "search_term": search_term,
                    "mailbox_username": mailbox_username,
                    "mailbox_email": exc.mailbox_email,
                    "partial_success": exc.partial_success,
                    "newsletter_error": exc.newsletter_error,
                    "error": message,
                },
            )
            newsletter_warning = (
                self._sanitize_error_message_for_discord(
                    exc.newsletter_error,
                    max_length=500,
                )
                if exc.newsletter_error
                else None
            )
            newsletter_line = (
                f"\nNewsletter: subscription warning: `{newsletter_warning}`"
                if newsletter_warning
                else "\nNewsletter: added mailbox and backup email."
            )
            if exc.partial_success == "mailbox_created_crm_update_failed":
                await interaction.followup.send(
                    "⚠️ Created the mailbox, but failed to update CRM `c508Email`.\n"
                    f"Email: `{exc.mailbox_email}`\n"
                    f"Error: `{message}`\n"
                    "SSO provisioning and Outline invite were not started."
                    f"{newsletter_line}",
                    ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    f"⚠️ {message}\n"
                    f"Created mailbox: `{exc.mailbox_email}`\n"
                    "SSO provisioning and Outline invite were not started."
                    f"{newsletter_line}",
                    ephemeral=True,
                )
        except SSOProvisioningPartialError as exc:
            message = self._sanitize_error_message_for_discord(exc)
            partial_id_line = (
                f"\nSSO user ID: `{exc.partial_user_id}`"
                if exc.partial_user_id is not None
                else ""
            )
            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_user_accounts",
                result="error",
                metadata={
                    "search_term": search_term,
                    "mailbox_username": mailbox_username,
                    "partial_user_id": exc.partial_user_id,
                    "partial_success": exc.partial_success,
                    "error": message,
                },
            )
            await interaction.followup.send(
                "⚠️ Created the mailbox and started SSO provisioning, but the SSO "
                f"flow partially failed.{partial_id_line}\n"
                f"Error: `{message}`\nOutline invite was not sent.",
                ephemeral=True,
            )
        except MigaduAPIError as exc:
            message = self._sanitize_error_message_for_discord(exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_user_accounts",
                result="error",
                metadata={
                    "search_term": search_term,
                    "mailbox_username": mailbox_username,
                    "stage": "mailbox",
                    "error": message,
                },
            )
            await interaction.followup.send(
                f"❌ Migadu mailbox creation failed: {message}",
                ephemeral=True,
            )
        except AuthentikAPIError as exc:
            message = self._sanitize_error_message_for_discord(exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_user_accounts",
                result="error",
                metadata={
                    "search_term": search_term,
                    "mailbox_username": mailbox_username,
                    "stage": "sso",
                    "error": message,
                },
            )
            await interaction.followup.send(
                f"⚠️ Mailbox is ready, but Authentik SSO provisioning failed: {message}",
                ephemeral=True,
            )
        except OutlineAPIError as exc:
            logger.exception("Outline invite failed during user account provisioning")
            message = self._sanitize_error_message_for_discord(exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_user_accounts",
                result="error",
                metadata={
                    "search_term": search_term,
                    "mailbox_username": mailbox_username,
                    "stage": "outline",
                    "error": message,
                },
            )
            await interaction.followup.send(
                "⚠️ Mailbox and SSO are ready, but the Outline invite failed: "
                f"{message}",
                ephemeral=True,
            )
        except (ValueError, EspoAPIError) as exc:
            message = self._sanitize_error_message_for_discord(exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_user_accounts",
                result="error",
                metadata={
                    "search_term": search_term,
                    "mailbox_username": mailbox_username,
                    "error": message,
                },
            )
            await interaction.followup.send(f"❌ {message}", ephemeral=True)
        except Exception as exc:
            logger.error("Unexpected error in create_user_accounts: %s", exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_user_accounts",
                result="error",
                metadata={
                    "search_term": search_term,
                    "mailbox_username": mailbox_username,
                    "error": str(exc),
                },
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while creating user accounts.",
                ephemeral=True,
            )
        else:
            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_user_accounts",
                result="success",
                metadata={
                    "search_term": search_term,
                    "mailbox_username": mailbox_username,
                    "contact_id": result.contact_id,
                    "email": result.email,
                    "mailbox_created": result.mailbox.created,
                    "mailbox_crm_updated": result.mailbox.crm_updated,
                    "sso_user_id": result.sso.user_id,
                    "sso_created": result.sso.created,
                    "sso_crm_updated": result.sso.crm_updated,
                    "outline_invited": result.outline_invited,
                    "newsletter_subscribed": result.mailbox.newsletter_error is None,
                    "newsletter_error": result.mailbox.newsletter_error,
                    "recovery_email_error": result.sso.recovery_email_error,
                },
                resource_type="crm_contact",
                resource_id=result.contact_id,
            )
            message_lines = [
                "✅ User accounts are ready.",
                f"Contact: `{result.contact_name}`",
                f"CRM ID: `{result.contact_id}`",
                f"Email: `{result.email}`",
                f"Mailbox: {self._created_or_reused_label(result.mailbox.created)}.",
                "SSO: "
                f"{self._created_or_reused_label(result.sso.created)} "
                f"(user ID `{result.sso.user_id}`).",
                "Outline invite: sent.",
            ]
            if result.mailbox.newsletter_error is None:
                message_lines.append("Newsletter: added mailbox and backup email.")
            else:
                newsletter_warning = self._sanitize_error_message_for_discord(
                    result.mailbox.newsletter_error,
                    max_length=500,
                )
                message_lines.append(
                    f"Newsletter: subscription warning: `{newsletter_warning}`"
                )
            if result.sso.created:
                if result.sso.recovery_email_error is None:
                    message_lines.append("SSO recovery email: sent.")
                else:
                    message_lines.append(
                        "SSO recovery email failed: "
                        f"`{result.sso.recovery_email_error}`"
                    )
            else:
                message_lines.append(
                    "SSO recovery email not sent because the user already existed."
                )
            await interaction.followup.send(
                "\n".join(message_lines),
                ephemeral=True,
            )

    async def _show_create_user_accounts_contact_choices(
        self,
        interaction: discord.Interaction,
        *,
        search_term: str,
        mailbox_username: str,
        contacts: list[dict[str, Any]],
    ) -> None:
        """Show contact choices for the combined account provisioning command."""
        embed = discord.Embed(
            title="🔍 Multiple Contacts Found",
            description=(
                f"Found {len(contacts)} contacts for `{search_term}`. "
                "Select the correct person to create their user accounts."
            ),
            color=0xFFA500,
        )
        view = CreateUserAccountsSelectionView(
            crm_cog=self,
            requester_id=interaction.user.id,
            search_term=search_term,
            mailbox_username=mailbox_username,
        )

        for i, contact in enumerate(contacts[:5], 1):
            name = contact.get("name", "Unknown")
            email = self._contact_preferred_email(contact) or "No email"
            email_508 = contact.get("c508Email", "No 508 email")
            contact_id = contact.get("id", "")
            contact_info = (
                f"📧 {email}\n🏢 508 Email: {email_508}\n🆔 ID: `{contact_id}`"
            )
            embed.add_field(name=f"{i}. {name}", value=contact_info, inline=True)
            view.add_contact_button(contact)

        message = await interaction.followup.send(
            embed=embed,
            view=view,
            ephemeral=True,
            wait=True,
        )
        view.set_message(message)

    async def _show_invite_outline_user_contact_choices(
        self,
        interaction: discord.Interaction,
        *,
        search_term: str,
        contacts: list[dict[str, Any]],
    ) -> None:
        """Show contact choices for the Outline invite command."""
        embed = discord.Embed(
            title="🔍 Multiple Contacts Found",
            description=(
                f"Found {len(contacts)} contacts for `{search_term}`. "
                "Select the correct person to invite to Outline."
            ),
            color=0xFFA500,
        )
        view = OutlineInviteSelectionView(
            crm_cog=self,
            requester_id=interaction.user.id,
            search_term=search_term,
        )

        for i, contact in enumerate(contacts[:5], 1):
            name = contact.get("name", "Unknown")
            email = self._contact_preferred_email(contact) or "No email"
            email_508 = contact.get("c508Email", "No 508 email")
            contact_id = contact.get("id", "")
            contact_info = (
                f"📧 {email}\n🏢 508 Email: {email_508}\n🆔 ID: `{contact_id}`"
            )
            embed.add_field(name=f"{i}. {name}", value=contact_info, inline=True)
            view.add_contact_button(contact)

        message = await interaction.followup.send(
            embed=embed,
            view=view,
            ephemeral=True,
            wait=True,
        )
        view.set_message(message)

    def _member_agreement_choice_contacts(
        self, contacts: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Return up to five member-agreement choices, prioritizing unsigned contacts."""
        unsigned_contacts = [
            contact
            for contact in contacts
            if not self._contact_has_signed_member_agreement(contact)
        ]
        if not unsigned_contacts:
            return contacts[:5]

        signed_contacts = [
            contact
            for contact in contacts
            if self._contact_has_signed_member_agreement(contact)
        ]
        choices = unsigned_contacts[:5]
        choices.extend(signed_contacts[: max(0, 5 - len(choices))])
        return choices

    async def _show_send_member_agreement_contact_choices(
        self,
        interaction: discord.Interaction,
        *,
        search_term: str,
        contacts: list[dict[str, Any]],
    ) -> None:
        """Show contact choices for the member agreement command."""
        embed = discord.Embed(
            title="🔍 Multiple Contacts Found",
            description=(
                f"Found {len(contacts)} contacts for `{search_term}`. "
                "Select the correct person to send the member agreement."
            ),
            color=0xFFA500,
        )
        view = MemberAgreementSelectionView(
            crm_cog=self,
            requester_id=interaction.user.id,
            search_term=search_term,
        )

        displayed_contacts = self._member_agreement_choice_contacts(contacts)
        unsigned_count = sum(
            1
            for contact in contacts
            if not self._contact_has_signed_member_agreement(contact)
        )

        for i, contact in enumerate(displayed_contacts, 1):
            name = contact.get("name", "Unknown")
            email = self._contact_preferred_email(contact) or "No email"
            contact_id = contact.get("id", "")
            signed_at = self._contact_text_value(
                contact.get(MEMBER_AGREEMENT_SIGNED_AT_FIELD)
            )
            agreement_status = (
                f"✅ Already signed: `{signed_at}`"
                if signed_at
                else "📝 Not signed; send/resend allowed"
            )
            contact_info = f"📧 {email}\n🆔 ID: `{contact_id}`\n{agreement_status}"
            embed.add_field(name=f"{i}. {name}", value=contact_info, inline=True)
            if not signed_at:
                view.add_contact_button(contact)

        tip_value = (
            "Select an unsigned contact button to continue. "
            "Prior send requests are not tracked, so unsigned contacts can be resent."
            if unsigned_count
            else "All matching contacts already signed. No send buttons are available."
        )
        if len(contacts) > len(displayed_contacts):
            tip_value += (
                "\nShowing up to 5 matches, prioritizing unsigned contacts. "
                "Refine your search for omitted matches."
            )

        embed.add_field(
            name="💡 Tip",
            value=tip_value,
            inline=False,
        )

        has_send_options = len(view.children) > 0
        if has_send_options:
            message = await interaction.followup.send(
                embed=embed,
                view=view,
                ephemeral=True,
                wait=True,
            )
            view.set_message(message)
            return

        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
        )

    @app_commands.command(
        name="mark-id-verified",
        description="Mark a contact as ID verified (Admin only).",
    )
    @app_commands.describe(
        search_term="Email, 508 username, or name.",
        verified_by="Verifier 508 username or @Discord mention.",
        id_type="Type of ID used for verification (e.g. passport, driver's license).",
        verified_at=(
            "Date verified (e.g. YYYY-MM-DD, DD/MM/YYYY, March 5, 2026). "
            "Defaults to today."
        ),
    )
    @require_role("Admin")
    async def mark_id_verified(
        self,
        interaction: discord.Interaction,
        search_term: str,
        verified_by: str,
        id_type: str | None = None,
        verified_at: str | None = None,
    ) -> None:
        """Mark a contact as ID verified and record verifier, ID type, and date."""
        try:
            await interaction.response.defer(ephemeral=True)

            resolved_verified_by = await self._resolve_verified_by(
                interaction, verified_by
            )
            if not resolved_verified_by:
                self._audit_command(
                    interaction=interaction,
                    action="crm.mark_id_verified",
                    result="denied",
                    metadata={
                        "search_term": search_term,
                        "verified_by": verified_by,
                        "verified_at": verified_at,
                        "id_type": id_type,
                        "reason": "verified_by_not_resolved",
                    },
                )
                await interaction.followup.send(
                    "❌ Unable to resolve verifier from `verified_by`.",
                    ephemeral=True,
                )
                return

            if id_type is not None and verified_at is None:
                try:
                    await self._parse_verified_at(id_type)
                except ValueError:
                    pass
                else:
                    verified_at = id_type
                    id_type = None

            resolved_verified_at = await self._parse_verified_at(verified_at)

            contacts = await self._search_contacts_for_mark_id_verification(search_term)

            if not contacts:
                self._audit_command(
                    interaction=interaction,
                    action="crm.mark_id_verified",
                    result="success",
                    metadata={
                        "search_term": search_term,
                        "verified_by": resolved_verified_by,
                        "verified_at": resolved_verified_at,
                        "id_type": id_type,
                        "contacts_found": 0,
                    },
                )
                await interaction.followup.send(
                    f"❌ No contact found for: `{search_term}`",
                    ephemeral=True,
                )
                return

            if len(contacts) > 1:
                self._audit_command(
                    interaction=interaction,
                    action="crm.mark_id_verified",
                    result="success",
                    metadata={
                        "search_term": search_term,
                        "verified_by": resolved_verified_by,
                        "verified_at": resolved_verified_at,
                        "id_type": id_type,
                        "contacts_found": len(contacts),
                        "requires_selection": True,
                    },
                )
                await self._show_mark_id_verified_contact_choices(
                    interaction=interaction,
                    search_term=search_term,
                    contacts=contacts,
                    verified_by=resolved_verified_by,
                    verified_at=resolved_verified_at,
                    id_type=id_type,
                )
                return

            target_contact = contacts[0]
            self._audit_command(
                interaction=interaction,
                action="crm.mark_id_verified",
                result="success",
                metadata={
                    "search_term": search_term,
                    "verified_by": resolved_verified_by,
                    "verified_at": resolved_verified_at,
                    "id_type": id_type,
                    "contacts_found": 1,
                },
                resource_type="crm_contact",
                resource_id=str(target_contact.get("id")),
            )
            await self._mark_id_verified_for_contact(
                interaction=interaction,
                contact=target_contact,
                verified_by=resolved_verified_by,
                verified_at=resolved_verified_at,
                id_type=id_type,
            )
        except ValueError as exc:
            logger.error(f"Invalid verified_at value: {exc}")
            self._audit_command(
                interaction=interaction,
                action="crm.mark_id_verified",
                result="denied",
                metadata={"verified_at": verified_at, "reason": str(exc)},
            )
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        except Exception as exc:
            logger.error(f"Unexpected error in mark_id_verified: {exc}")
            self._audit_command(
                interaction=interaction,
                action="crm.mark_id_verified",
                result="error",
                metadata={"search_term": search_term, "error": str(exc)},
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while marking ID verification.",
                ephemeral=True,
            )

    async def _find_sso_password_reset_contact(
        self, search_term: str
    ) -> dict[str, Any]:
        term = search_term.strip()
        if not term or any(char.isspace() for char in term):
            raise ValueError(
                "Enter a CRM contact ID, Discord mention, email, or 508 username."
            )

        if self._is_hex_string(term):
            contact = await asyncio.to_thread(self.espo_api.get_contact, term)
            if contact.get("id") == term:
                return contact
            raise ValueError("No exact CRM contact matched that ID.")

        discord_id = self._extract_discord_id_from_mention(term)
        if discord_id:
            fields = ("cDiscordUserID",)
            value = discord_id
        else:
            fields = ("emailAddress", "c508Email")
            value = term.lower()
            if "@" not in value:
                value = f"{value}@{self._migadu_mailbox_domain()}"
            elif value.count("@") != 1 or not all(value.split("@")):
                raise ValueError("Enter a full email address or 508 username.")

        response = await asyncio.to_thread(
            self.espo_api.list_contacts,
            {
                "where": [
                    {
                        "type": "or",
                        "value": [
                            {"type": "equals", "attribute": field, "value": value}
                            for field in fields
                        ],
                    }
                ],
                "maxSize": 2,
                "select": f"id,name,emailAddress,c508Email,cDiscordUserID,{SSO_ID_FIELD}",
            },
        )
        contacts = response.get("list", [])
        if len(contacts) > 1:
            raise ValueError(
                "Multiple CRM contacts matched. Run the command with the CRM contact ID."
            )
        if contacts and any(
            str(contacts[0].get(field) or "").strip().lower() == value
            for field in fields
        ):
            return contacts[0]
        raise ValueError("No exact CRM contact matched that input.")

    async def _reset_sso_password_for_contact(
        self,
        interaction: discord.Interaction,
        *,
        contact: dict[str, Any],
        contact_id: str,
        username: str,
        email: str,
    ) -> None:
        client = self._authentik_client()
        if urlsplit(client.base_url).scheme != "https":
            raise ValueError(
                "Set AUTHENTIK_API_BASE_URL to an HTTPS URL to reset passwords."
            )

        linked_id = self._crm_sso_id(contact)
        user = None
        created = False
        if linked_id is not None:
            try:
                user = await asyncio.to_thread(client.get_user, linked_id)
            except AuthentikAPIError:
                if client.status_code != 404:
                    raise
            else:
                if self._authentik_user_pk(user) != linked_id:
                    raise ValueError(
                        "Authentik returned the wrong ID for the linked account."
                    )
        if user is None:
            user = await self._find_matching_sso_user(
                client, username=username, email=email
            )
        if user is None:
            user, created = await self._create_sso_user_with_reconciliation(
                client,
                username=username,
                email=email,
                name=self._contact_text_value(contact.get("name")) or username,
            )

        try:
            user_id = self._validate_authentik_user_for_contact(
                user, expected_username=username, expected_email=email
            )
            if user_id <= 0 or user.get("is_superuser") is not False:
                raise ValueError(
                    "Could not verify the Authentik account's identity and privileges."
                )
            if user.get("is_active") is not True:
                raise ValueError(
                    "The Authentik account is inactive or its active status is unknown."
                )
            if user.get("type") not in ("internal", "external"):
                raise ValueError("Password resets require a human Authentik account.")
        except ValueError as exc:
            if created:
                raise ValueError(
                    f"Created the SSO account, but validation failed. {exc}"
                ) from exc
            raise

        display_username = self._sanitize_error_message_for_discord(
            username, max_length=150
        )
        account_outcome = "Created" if created else "Found"
        lines = [
            f"{account_outcome} SSO account `{display_username}` (ID `{user_id}`)."
        ]
        password = secrets.token_urlsafe(24)
        try:
            await asyncio.to_thread(
                client.set_user_password, user_id=user_id, password=password
            )
        except Exception:
            status = client.status_code
            password_outcome = "unconfirmed"
            if status is not None and 300 <= status < 500 and status != 408:
                password_outcome = "rejected"
                lines.append(f"Authentik rejected the password change (HTTP {status}).")
            else:
                lines.append("Could not confirm the password change in Authentik.")
        else:
            password_outcome = "set"
            lines.append(f"Temporary password: `{password}`")
            lines.append("The user should change this password after signing in.")

        recovery_outcome = "skipped"
        if created:
            try:
                stage_id = await self._resolve_sso_recovery_email_stage(client)
                await asyncio.to_thread(
                    client.send_recovery_email, user_id=user_id, email_stage=stage_id
                )
            except Exception:
                recovery_outcome = "failed"
                lines.append(
                    "Could not confirm that Authentik sent the recovery email."
                )
            else:
                recovery_outcome = "sent"
                lines.append("Authentik sent the recovery email.")

        crm_outcome = "already_linked"
        if linked_id != user_id:
            try:
                await self._write_crm_sso_id(contact, contact_id, user_id)
            except Exception:
                crm_outcome = "failed"
                lines.append("Could not confirm the Authentik ID update in CRM.")
            else:
                crm_outcome = "linked"
                lines.append("Linked the Authentik account in CRM.")

        reply_delivered = False
        try:
            await interaction.followup.send(
                "\n".join(lines),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            reply_delivered = True
        except Exception:
            logger.warning(
                "Could not deliver SSO password reset reply contact_id=%s user_id=%s",
                contact_id,
                user_id,
            )
            if password_outcome == "set":
                try:
                    await interaction.followup.send(
                        "The password was set, but Discord could not confirm delivery of the private reply. "
                        "Run the command again if you did not receive the password.",
                        ephemeral=True,
                    )
                except discord.DiscordException:
                    pass
        finally:
            self._audit_command_safe(
                interaction=interaction,
                action=SSO_PASSWORD_RESET_ACTION,
                result=(
                    "success"
                    if reply_delivered
                    and password_outcome == "set"
                    and "failed" not in (recovery_outcome, crm_outcome)
                    else "error"
                ),
                resource_type="crm_contact",
                resource_id=contact_id,
                metadata={
                    "sso_user_id": user_id,
                    "created": created,
                    "password_outcome": password_outcome,
                    "recovery_email_outcome": recovery_outcome,
                    "crm_outcome": crm_outcome,
                    "reply_delivered": reply_delivered,
                },
            )

    @app_commands.command(
        name="reset-sso-password",
        description="Reset an Authentik password or create a missing SSO account.",
    )
    @app_commands.describe(
        search_term="CRM contact ID, Discord mention, exact email, or 508 username."
    )
    @require_role("Admin")
    async def reset_sso_password(
        self, interaction: discord.Interaction, search_term: str
    ) -> None:
        guild_id = str(settings.discord_server_id or "").strip()
        if not guild_id or str(interaction.guild_id or "") != guild_id:
            await interaction.response.send_message(
                "This command is only available in the configured co-op server.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        contact_id = None
        try:
            contact = await self._find_sso_password_reset_contact(search_term)
            contact_id = self._contact_text_value(contact.get("id"))
            if not contact_id:
                raise ValueError("Selected contact is missing a CRM ID.")
            username, email = self._resolve_sso_identity_for_contact(contact)
            if username in self._sso_password_resets_in_progress:
                raise ValueError(
                    "A password reset for this account is already in progress."
                )
            self._sso_password_resets_in_progress.add(username)
            try:
                await self._reset_sso_password_for_contact(
                    interaction,
                    contact=contact,
                    contact_id=contact_id,
                    username=username,
                    email=email,
                )
            finally:
                self._sso_password_resets_in_progress.remove(username)
            return
        except ValueError as exc:
            message = self._sanitize_error_message_for_discord(exc)
            reason = "validation"
        except Exception as exc:
            logger.warning(
                "SSO password reset stopped contact_id=%s error_type=%s",
                contact_id,
                type(exc).__name__,
            )
            message = "Could not complete the SSO password reset. Check the CRM and Authentik configuration."
            reason = "request_failed"

        self._audit_command_safe(
            interaction=interaction,
            action=SSO_PASSWORD_RESET_ACTION,
            result="error",
            resource_type="crm_contact" if contact_id else "discord_command",
            resource_id=contact_id,
            metadata={"reason": reason},
        )
        await interaction.followup.send(
            message, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    @app_commands.command(
        name="onboard-create-sso-user",
        description="Create or link an Authentik SSO user for a CRM contact.",
    )
    @app_commands.describe(
        search_term="Discord mention, email, 508 username, or contact ID."
    )
    @require_role("Admin")
    async def create_sso_user(
        self,
        interaction: discord.Interaction,
        search_term: str,
    ) -> None:
        """Create or link an Authentik SSO user for a CRM contact."""
        try:
            await interaction.response.defer(ephemeral=True)

            contacts = await self._search_contacts_for_lookup(
                search_term,
                max_size=5,
                select=(
                    f"id,name,emailAddress,c508Email,cDiscordUsername,{SSO_ID_FIELD}"
                ),
            )
            if not contacts:
                await interaction.followup.send(
                    f"❌ No contact found for: `{search_term}`",
                    ephemeral=True,
                )
                return

            if len(contacts) > 1:
                await self._show_create_sso_user_contact_choices(
                    interaction=interaction,
                    search_term=search_term,
                    contacts=contacts,
                )
                return

            await self._create_or_link_sso_user_for_contact(
                interaction=interaction,
                contact=contacts[0],
                search_term=search_term,
            )
        except Exception as exc:
            logger.error("Unexpected error in create_sso_user lookup flow: %s", exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_sso_user",
                result="error",
                metadata={"search_term": search_term, "error": str(exc)},
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while preparing the SSO user flow.",
                ephemeral=True,
            )

    @app_commands.command(
        name="onboard-create-user-accounts",
        description="Create a 508 mailbox, Authentik SSO account, and Outline wiki invite.",
    )
    @app_commands.describe(
        search_term="Discord mention, email, 508 username, or contact ID.",
        mailbox_username="Mailbox username to create, like jane or jane@domain.",
    )
    @require_role("Admin")
    async def create_user_accounts(
        self,
        interaction: discord.Interaction,
        search_term: str,
        mailbox_username: str,
    ) -> None:
        """Create a mailbox, SSO user, and Outline invite for a CRM contact."""
        try:
            await interaction.response.defer(ephemeral=True)

            contacts = await self._search_contacts_for_lookup(
                search_term,
                max_size=5,
                select=(
                    f"id,name,emailAddress,c508Email,cDiscordUsername,{SSO_ID_FIELD}"
                ),
            )
            if not contacts:
                await interaction.followup.send(
                    f"❌ No contact found for: `{search_term}`",
                    ephemeral=True,
                )
                return

            if len(contacts) > 1:
                await self._show_create_user_accounts_contact_choices(
                    interaction,
                    search_term=search_term,
                    mailbox_username=mailbox_username,
                    contacts=contacts,
                )
                return

            await self._create_user_accounts_for_contact(
                interaction=interaction,
                contact=contacts[0],
                search_term=search_term,
                mailbox_username=mailbox_username,
            )
        except Exception as exc:
            logger.error(
                "Unexpected error in create_user_accounts lookup flow: %s", exc
            )
            self._audit_command_safe(
                interaction=interaction,
                action="crm.create_user_accounts",
                result="error",
                metadata={
                    "search_term": search_term,
                    "mailbox_username": mailbox_username,
                    "error": str(exc),
                },
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while preparing account creation.",
                ephemeral=True,
            )

    @app_commands.command(
        name="onboard-invite-outline-user",
        description="Invite a CRM contact or direct email address to the Outline wiki.",
    )
    @app_commands.describe(
        search_term="Discord mention, email, 508 username, contact ID, or direct email."
    )
    @require_role("Admin")
    async def invite_outline_user(
        self,
        interaction: discord.Interaction,
        search_term: str,
    ) -> None:
        """Invite a CRM contact or direct email address to Outline."""
        try:
            await interaction.response.defer(ephemeral=True)

            contacts = await self._search_contacts_for_lookup(
                search_term,
                max_size=5,
                select="id,name,emailAddress,c508Email,cDiscordUsername",
            )
            if not contacts:
                try:
                    direct_email = self._normalize_full_email(
                        search_term,
                        field_label="Outline invite email",
                    )
                except ValueError:
                    await interaction.followup.send(
                        f"❌ No contact found for: `{search_term}`",
                        ephemeral=True,
                    )
                    return

                await self._invite_outline_user_for_email_flow(
                    interaction=interaction,
                    email=direct_email,
                    search_term=search_term,
                )
                return

            if len(contacts) > 1:
                await self._show_invite_outline_user_contact_choices(
                    interaction,
                    search_term=search_term,
                    contacts=contacts,
                )
                return

            await self._invite_outline_user_for_contact_flow(
                interaction=interaction,
                contact=contacts[0],
                search_term=search_term,
            )
        except Exception as exc:
            logger.error("Unexpected error in invite_outline_user lookup flow: %s", exc)
            self._audit_command_safe(
                interaction=interaction,
                action="crm.invite_outline_user",
                result="error",
                metadata={"search_term": search_term, "error": str(exc)},
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while preparing the Outline invite.",
                ephemeral=True,
            )

    async def _send_member_agreement_for_contact_flow(
        self,
        *,
        interaction: discord.Interaction,
        contact: dict[str, Any],
        search_term: str,
    ) -> None:
        """Send the member agreement for one selected CRM contact."""
        contact_id = str(contact.get("id") or "").strip()
        contact_name = str(contact.get("name") or "Unknown").strip() or "Unknown"
        contact_email = self._contact_preferred_email(contact)
        signed_at = self._contact_text_value(
            contact.get(MEMBER_AGREEMENT_SIGNED_AT_FIELD)
        )

        try:
            if self._contact_has_signed_member_agreement(contact):
                self._audit_command(
                    interaction=interaction,
                    action="crm.send_member_agreement",
                    result="denied",
                    metadata={
                        "search_term": search_term,
                        "contact_name": contact_name,
                        "contact_email": contact_email,
                        "signed_at": signed_at,
                        "reason": "already_signed",
                    },
                    resource_type="crm_contact",
                    resource_id=contact_id,
                )
                await interaction.followup.send(
                    f"⚠️ **{contact_name}** already signed the member agreement at "
                    f"`{signed_at}`. No DocuSeal submission was sent.",
                    ephemeral=True,
                )
                return

            if not contact_email:
                self._audit_command(
                    interaction=interaction,
                    action="crm.send_member_agreement",
                    result="denied",
                    metadata={
                        "search_term": search_term,
                        "contact_name": contact_name,
                        "reason": "missing_email",
                    },
                    resource_type="crm_contact",
                    resource_id=contact_id,
                )
                await interaction.followup.send(
                    f"❌ **{contact_name}** does not have an email address in CRM.",
                    ephemeral=True,
                )
                return

            submission = await self._create_member_agreement_submission_for_contact(
                contact
            )
            submission_id = submission.get("id")
            self._audit_command(
                interaction=interaction,
                action="crm.send_member_agreement",
                result="success",
                metadata={
                    "search_term": search_term,
                    "contact_name": contact_name,
                    "contact_email": contact_email,
                    "submission_id": submission_id,
                },
                resource_type="crm_contact",
                resource_id=contact_id,
            )

            submission_label = (
                f" Submission ID: `{submission_id}`."
                if submission_id is not None
                else ""
            )
            await interaction.followup.send(
                f"✅ Sent the member agreement to **{contact_name}** at `{contact_email}`."
                f"{submission_label}",
                ephemeral=True,
            )
        except ValueError as exc:
            logger.error("Member agreement command configuration/input error: %s", exc)
            self._audit_command(
                interaction=interaction,
                action="crm.send_member_agreement",
                result="error",
                metadata={"search_term": search_term, "error": str(exc)},
            )
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        except DocusealAPIError as exc:
            logger.error("DocuSeal API error in send_member_agreement: %s", exc)
            sanitized_error = self._sanitize_error_message_for_discord(exc)
            self._audit_command(
                interaction=interaction,
                action="crm.send_member_agreement",
                result="error",
                metadata={"search_term": search_term, "error": sanitized_error},
            )
            await interaction.followup.send(
                f"❌ DocuSeal API error: {sanitized_error}", ephemeral=True
            )
        except Exception as exc:
            logger.error("Unexpected error in send_member_agreement: %s", exc)
            self._audit_command(
                interaction=interaction,
                action="crm.send_member_agreement",
                result="error",
                metadata={"search_term": search_term, "error": str(exc)},
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while sending the member agreement.",
                ephemeral=True,
            )

    @app_commands.command(
        name="send-member-agreement",
        description="Send the member agreement for signing to a CRM contact.",
    )
    @app_commands.describe(
        search_term="Email, 508 email, Discord username, name, or contact ID."
    )
    @require_role("Steering Committee")
    async def send_member_agreement(
        self,
        interaction: discord.Interaction,
        search_term: str,
    ) -> None:
        """Send the member agreement to a contact via DocuSeal."""
        try:
            await interaction.response.defer(ephemeral=True)

            contacts = await self._search_contacts_for_lookup(
                search_term,
                select=(
                    "id,name,emailAddress,c508Email,cDiscordUsername,"
                    f"{MEMBER_AGREEMENT_SIGNED_AT_FIELD}"
                ),
                include_discord_user_search=True,
            )
            if not contacts:
                self._audit_command(
                    interaction=interaction,
                    action="crm.send_member_agreement",
                    result="success",
                    metadata={"search_term": search_term, "contacts_found": 0},
                )
                await interaction.followup.send(
                    f"❌ No contact found for: `{search_term}`",
                    ephemeral=True,
                )
                return

            if len(contacts) > 1:
                self._audit_command(
                    interaction=interaction,
                    action="crm.send_member_agreement",
                    result="success",
                    metadata={
                        "search_term": search_term,
                        "contacts_found": len(contacts),
                        "requires_selection": True,
                    },
                )
                await self._show_send_member_agreement_contact_choices(
                    interaction,
                    search_term=search_term,
                    contacts=contacts,
                )
                return

            await self._send_member_agreement_for_contact_flow(
                interaction=interaction,
                contact=contacts[0],
                search_term=search_term,
            )
        except ValueError as exc:
            logger.error("Member agreement command configuration/input error: %s", exc)
            self._audit_command(
                interaction=interaction,
                action="crm.send_member_agreement",
                result="error",
                metadata={"search_term": search_term, "error": str(exc)},
            )
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        except DocusealAPIError as exc:
            logger.error("DocuSeal API error in send_member_agreement: %s", exc)
            sanitized_error = self._sanitize_error_message_for_discord(exc)
            self._audit_command(
                interaction=interaction,
                action="crm.send_member_agreement",
                result="error",
                metadata={"search_term": search_term, "error": sanitized_error},
            )
            await interaction.followup.send(
                f"❌ DocuSeal API error: {sanitized_error}", ephemeral=True
            )
        except Exception as exc:
            logger.error("Unexpected error in send_member_agreement: %s", exc)
            self._audit_command(
                interaction=interaction,
                action="crm.send_member_agreement",
                result="error",
                metadata={"search_term": search_term, "error": str(exc)},
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while sending the member agreement.",
                ephemeral=True,
            )

    @app_commands.command(
        name="link-discord-user",
        description="Link a Discord user to a CRM contact (Steering Committee+ only)",
    )
    @app_commands.describe(
        user="Discord user to link (mention them)",
        search_term="Email, 508 email, name, or contact ID to find the contact",
    )
    @require_role("Steering Committee")
    async def link_discord_user(
        self, interaction: discord.Interaction, user: discord.Member, search_term: str
    ) -> None:
        """Link a Discord user to a CRM contact by updating the contact's Discord username."""
        try:
            await interaction.response.defer(ephemeral=True)

            # Determine search strategy based on search_term format
            contacts = await self._search_contacts_for_lookup(
                search_term,
                select="id,name,emailAddress,c508Email,cDiscordUsername,cDiscordUserID",
            )

            if not contacts:
                self._audit_command(
                    interaction=interaction,
                    action="crm.link_discord_user",
                    result="success",
                    metadata={
                        "search_term": search_term,
                        "linked_user_id": str(user.id),
                        "contacts_found": 0,
                    },
                )
                await interaction.followup.send(
                    f"❌ No contact found for: `{search_term}`",
                    ephemeral=True,
                )
                return

            # Handle multiple results - show choices
            if len(contacts) > 1:
                self._audit_command(
                    interaction=interaction,
                    action="crm.link_discord_user",
                    result="success",
                    metadata={
                        "search_term": search_term,
                        "linked_user_id": str(user.id),
                        "contacts_found": len(contacts),
                        "requires_selection": True,
                    },
                )
                await self._show_contact_choices(
                    interaction, user, search_term, contacts
                )
                return

            # Single result - proceed with linking
            contact = contacts[0]
            self._audit_command(
                interaction=interaction,
                action="crm.link_discord_user",
                result="success",
                metadata={
                    "search_term": search_term,
                    "linked_user_id": str(user.id),
                    "contacts_found": 1,
                    "requires_selection": False,
                },
                resource_type="crm_contact",
                resource_id=str(contact.get("id", "")),
            )
            await self._perform_discord_linking(interaction, user, contact)

        except EspoAPIError as e:
            logger.error(f"EspoCRM API error in link_discord_user: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.link_discord_user",
                result="error",
                metadata={
                    "search_term": search_term,
                    "linked_user_id": str(user.id),
                    "error": str(e),
                },
            )
            await interaction.followup.send(
                f"❌ CRM API error: {str(e)}", ephemeral=True
            )
        except Exception as e:
            logger.error(f"Unexpected error in link_discord_user: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.link_discord_user",
                result="error",
                metadata={
                    "search_term": search_term,
                    "linked_user_id": str(user.id),
                    "error": str(e),
                },
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while linking the Discord user.",
                ephemeral=True,
            )

    @app_commands.command(
        name="unlinked-discord-users",
        description="List Discord users with Member role who aren't linked in CRM (Steering Committee+ only)",
    )
    @require_role("Steering Committee")
    async def unlinked_discord_users(self, interaction: discord.Interaction) -> None:
        """Find Discord users with Member role who don't have CRM links."""
        try:
            await interaction.response.defer(ephemeral=True)

            if not interaction.guild:
                self._audit_command(
                    interaction=interaction,
                    action="crm.unlinked_discord_users",
                    result="denied",
                    metadata={"reason": "not_in_guild"},
                )
                await interaction.followup.send(
                    "❌ This command can only be used in a server.",
                    ephemeral=True,
                )
                return

            # Get all contacts that have Discord user IDs set
            linked_user_ids = await self._get_linked_discord_user_ids()

            # Get all guild members with Member role
            member_role_users = []
            for member in interaction.guild.members:
                if not member.bot and hasattr(member, "roles"):
                    if check_user_roles_with_hierarchy(member.roles, ["Member"]):
                        member_role_users.append(member)

            # Find unlinked users
            unlinked_users = []
            for member in member_role_users:
                if str(member.id) not in linked_user_ids:
                    unlinked_users.append(member)

            if not unlinked_users:
                self._audit_command(
                    interaction=interaction,
                    action="crm.unlinked_discord_users",
                    result="success",
                    metadata={"unlinked_count": 0},
                )
                await interaction.followup.send(
                    "✅ **All Members Linked**\nAll Discord users with Member role are linked in the CRM!",
                    ephemeral=True,
                )
                return

            # Send list of unlinked users
            await self._send_unlinked_users_list(interaction, unlinked_users)
            self._audit_command(
                interaction=interaction,
                action="crm.unlinked_discord_users",
                result="success",
                metadata={"unlinked_count": len(unlinked_users)},
            )

        except EspoAPIError as e:
            logger.error(f"EspoCRM API error in unlinked_discord_users: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.unlinked_discord_users",
                result="error",
                metadata={"error": str(e)},
            )
            await interaction.followup.send(
                f"❌ CRM API error: {str(e)}", ephemeral=True
            )
        except Exception as e:
            logger.error(f"Unexpected error in unlinked_discord_users: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.unlinked_discord_users",
                result="error",
                metadata={"error": str(e)},
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while checking unlinked users.",
                ephemeral=True,
            )

    async def _get_linked_discord_user_ids(self) -> set[str]:
        """Get all Discord user IDs that are linked in the CRM."""
        search_params = {
            "where": [
                {
                    "type": "isNotNull",
                    "attribute": "cDiscordUserID",
                }
            ],
            "maxSize": 200,  # Adjust based on your needs
            "select": "cDiscordUserID",
        }

        response = self.espo_api.request("GET", "Contact", search_params)
        contacts = response.get("list", [])

        linked_ids = set()
        for contact in contacts:
            discord_id = contact.get("cDiscordUserID")
            if discord_id and discord_id != "No Discord":
                linked_ids.add(discord_id)

        return linked_ids

    async def _send_unlinked_users_list(
        self, interaction: discord.Interaction, unlinked_users: list[discord.Member]
    ) -> None:
        """Send list of unlinked users as simple text."""
        # Create simple text list with mentions and display names
        user_lines = []
        for member in unlinked_users:
            user_lines.append(f"{member.mention} ({member.display_name})")

        # Create message content
        header = f"🔗 **Unlinked Discord Users ({len(unlinked_users)})**\n"
        user_list = "\n".join(user_lines)
        footer = "\n\n💡 Use `/link-discord-user @user <email/name/id>` to link these users to CRM contacts."

        message = header + user_list + footer

        # Discord message limit is 2000 characters, split if needed
        if len(message) <= 2000:
            await interaction.followup.send(message, ephemeral=True)
        else:
            # Split into multiple messages if too long
            messages = []
            current_message = header

            for user_line in user_lines:
                test_message = current_message + user_line + "\n"
                if len(test_message + footer) <= 2000:
                    current_message = test_message
                else:
                    # Send current message and start new one
                    messages.append(current_message.rstrip())
                    current_message = user_line + "\n"

            # Add the last message with footer
            if current_message.strip():
                messages.append(current_message.rstrip() + footer)

            # Send all messages
            for message in messages:
                await interaction.followup.send(message, ephemeral=True)

    async def _find_contact_by_discord_id(
        self,
        discord_user_id: str,
        *,
        select: str = (
            "id,name,emailAddress,c508Email,cDiscordUsername,cGitHubUsername"
        ),
    ) -> dict[str, Any] | None:
        """Find a contact by Discord user ID."""
        search_params = {
            "where": [
                {
                    "type": "equals",
                    "attribute": "cDiscordUserID",
                    "value": discord_user_id,
                }
            ],
            "maxSize": 1,
            "select": select,
        }

        response = self.espo_api.request("GET", "Contact", search_params)
        contacts = response.get("list", [])
        return contacts[0] if contacts else None

    def _extract_discord_id_from_mention(self, value: str) -> str | None:
        """Extract Discord user ID from @mention syntax."""
        match = re.fullmatch(r"<@!?(\d+)>", value.strip())
        if not match:
            return None
        return match.group(1)

    def _parse_json_object_with_recovery(self, raw: str) -> dict[str, Any] | None:
        """Parse JSON object with lightweight recovery for common malformed payloads."""

        def _load_json_object(candidate: str) -> dict[str, Any] | None:
            try:
                parsed = json.loads(candidate)
            except Exception:
                return None
            if isinstance(parsed, dict):
                return parsed
            return None

        text = raw.strip()
        if not text:
            return None

        attempts: list[str] = []
        attempts.append(text)

        # Keep only the outer object if prefix/suffix noise exists.
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            attempts.append(text[start : end + 1])

        normalized_quotes = (
            text.replace("“", '"').replace("”", '"').replace("’", "'").replace("‘", "'")
        )
        attempts.append(normalized_quotes)

        attempts_with_trimmed_commas = [
            re.sub(r",\s*([}\]])", r"\1", candidate) for candidate in attempts
        ]
        attempts.extend(attempts_with_trimmed_commas)

        for candidate in attempts:
            parsed = _load_json_object(candidate)
            if parsed is not None:
                return parsed

        for candidate in attempts:
            try:
                parsed = ast.literal_eval(candidate)
            except Exception:
                continue
            if isinstance(parsed, dict):
                return parsed

        return None

    def _extract_contact_skills_for_view(
        self, contact: dict[str, Any]
    ) -> tuple[list[tuple[str, int | None]], str]:
        """Return display skills with source priority: structured attrs then multi-enum."""
        parsed_attrs = self._parse_contact_skill_attrs(contact.get("cSkillAttrs"))
        if parsed_attrs:
            ordered = sorted(
                parsed_attrs.items(),
                key=lambda item: (-item[1], item[0].casefold()),
            )
            return [(skill, strength) for skill, strength in ordered], "cSkillAttrs"

        raw_skills = contact.get("skills")
        if isinstance(raw_skills, list):
            skills = normalize_skill_list(
                [str(item) for item in raw_skills if str(item).strip()]
            )
        else:
            skills = normalize_skill_list(
                [
                    item.strip()
                    for item in str(raw_skills or "").split(",")
                    if item.strip()
                ]
            )
        return [(skill, None) for skill in skills], "skills"

    def _format_contact_skill_preview(
        self,
        contact: dict[str, Any],
        *,
        limit: int = 8,
    ) -> str:
        """Build a compact skills preview for search results."""
        skills, _ = self._extract_contact_skills_for_view(contact)
        if not skills:
            return ""

        rendered: list[str] = []
        for skill, strength in skills[:limit]:
            if strength is None:
                rendered.append(skill)
            else:
                rendered.append(f"{skill} ({strength})")
        if len(skills) > limit:
            rendered.append(f"...and {len(skills) - limit} more.")
        return ", ".join(rendered)

    def _build_contact_skills_embed(
        self,
        full_contact: dict[str, Any],
        *,
        target_contact: dict[str, Any],
        interaction: discord.Interaction,
    ) -> tuple[discord.Embed, int, str, str]:
        """Build the detailed skills embed used by `/search-members show_skills`."""
        contact_name = str(
            full_contact.get("name") or target_contact.get("name") or "Unknown"
        )
        skills, source = self._extract_contact_skills_for_view(full_contact)

        contact_card = self._format_contact_card(full_contact, interaction)
        embed = discord.Embed(
            title="🛠️ CRM Skills",
            description=f"Skills for **{contact_name}**",
            color=0x0099FF,
        )
        embed.add_field(name="👤 Profile", value=contact_card, inline=False)

        skill_lines: list[str] = []
        for skill, strength in skills[:25]:
            if strength is None:
                skill_lines.append(skill)
            else:
                skill_lines.append(f"{skill} ({strength})")
        if len(skills) > 25:
            skill_lines.append(f"...and {len(skills) - 25} more.")
        if skill_lines:
            embed.add_field(
                name="Skills",
                value=ResumeUpdateConfirmationView._truncate_embed_field(
                    ", ".join(skill_lines)
                ),
                inline=False,
            )

        return embed, len(skills), source, contact_name

    async def _search_contacts_for_reprocess_resume(
        self, search_term: str
    ) -> list[dict[str, Any]]:
        """Resolve search term for resume reprocessing lookup."""
        select_fields = (
            "id,name,emailAddress,c508Email,cDiscordUsername,resumeIds,resumeNames,"
            f"cWebsiteLink,cGitHubUsername,{LINKEDIN_FIELD}"
        )
        mention_user_id = self._extract_discord_id_from_mention(search_term)
        if mention_user_id:
            by_discord_id = await self._find_contact_by_discord_id(
                mention_user_id,
                select=select_fields,
            )
            return [by_discord_id] if by_discord_id else []

        contacts = await self._search_contacts_for_lookup(
            search_term,
            select=select_fields,
            include_discord_user_search=True,
        )
        if contacts:
            return contacts

        for discord_username in {
            search_term.strip(),
            self._normalize_508_username(search_term),
        }:
            if not discord_username:
                continue
            by_discord_username = await self._find_contact_by_discord_username(
                discord_username,
                select=select_fields,
            )
            if by_discord_username:
                return [by_discord_username]

        if (
            "@" not in search_term
            and " " not in search_term
            and not self._is_hex_string(search_term)
        ):
            contacts = await self._search_contacts_for_lookup(
                f"{search_term}@508.dev",
                select=select_fields,
            )
        return contacts

    def _is_blank_crm_field(self, value: Any) -> bool:
        if value is None:
            return True
        if isinstance(value, str):
            return not value.strip()
        if isinstance(value, list):
            return not [item for item in value if str(item).strip()]
        if isinstance(value, dict):
            return not value
        return False

    def _contact_has_resume(self, contact: dict[str, Any]) -> bool:
        resume_ids = contact.get("resumeIds")
        if not isinstance(resume_ids, list):
            return False
        return any(str(item).strip() for item in resume_ids)

    @staticmethod
    def _contact_has_external_profile_sources(contact: dict[str, Any]) -> bool:
        if (
            ResumeProfileProcessor._normalize_linkedin_profile_url(
                contact.get(LINKEDIN_FIELD)
            )
            is not None
        ):
            return True
        website_links = (
            ResumeUpdateConfirmationView._normalize_website_links_for_reparse(
                contact.get("cWebsiteLink")
            )
        )
        if website_links:
            return True
        return (
            ResumeProfileProcessor._normalize_github_username(
                contact.get("cGitHubUsername")
            )
            is not None
        )

    def _contact_external_profile_source_summary(self, contact: dict[str, Any]) -> str:
        sources: list[str] = []
        if (
            ResumeProfileProcessor._normalize_linkedin_profile_url(
                contact.get(LINKEDIN_FIELD)
            )
            is not None
        ):
            sources.append("LinkedIn")
        if (
            ResumeProfileProcessor._normalize_github_username(
                contact.get("cGitHubUsername")
            )
            is not None
        ):
            sources.append("GitHub")
        website_links = (
            ResumeUpdateConfirmationView._normalize_website_links_for_reparse(
                contact.get("cWebsiteLink")
            )
        )
        if website_links:
            sources.append("Website")
        return ", ".join(sources) if sources else "none"

    def _bulk_resume_missing_flags(self, contact: dict[str, Any]) -> dict[str, bool]:
        missing_country = self._is_blank_crm_field(contact.get("addressCountry"))
        missing_timezone = self._is_blank_crm_field(contact.get("cTimezone"))
        missing_skills = self._is_blank_crm_field(contact.get("skills"))
        missing_roles = self._is_blank_crm_field(contact.get("cRoles"))
        raw_seniority = contact.get("cSeniority")
        missing_seniority = self._is_blank_crm_field(raw_seniority) or (
            isinstance(raw_seniority, str)
            and raw_seniority.strip().lower() == "unknown"
        )
        return {
            "missing_country": missing_country,
            "missing_timezone": missing_timezone,
            "missing_skills": missing_skills,
            "missing_roles": missing_roles,
            "missing_seniority": missing_seniority,
        }

    def _matches_bulk_resume_reprocess_filters(self, contact: dict[str, Any]) -> bool:
        flags = self._bulk_resume_missing_flags(contact)
        return (
            (flags["missing_country"] and flags["missing_timezone"])
            or (flags["missing_skills"] and flags["missing_roles"])
            or flags["missing_seniority"]
        )

    def _bulk_resume_missing_summary(self, contact: dict[str, Any]) -> str:
        flags = self._bulk_resume_missing_flags(contact)

        reasons: list[str] = []
        if flags["missing_country"] and flags["missing_timezone"]:
            reasons.append("missing country/timezone")
        if flags["missing_skills"] and flags["missing_roles"]:
            reasons.append("missing skills/roles")
        if flags["missing_seniority"]:
            reasons.append("missing seniority")
        if not reasons:
            return "missing fields"
        return " and ".join(reasons)

    def _extract_latest_resume_name_from_contact(
        self, contact: dict[str, Any]
    ) -> str | None:
        resume_ids = contact.get("resumeIds")
        if not isinstance(resume_ids, list) or not resume_ids:
            return None
        attachment_id = str(resume_ids[-1])
        resume_names = contact.get("resumeNames")
        if isinstance(resume_names, dict):
            filename_value = resume_names.get(attachment_id)
            if isinstance(filename_value, str) and filename_value.strip():
                return filename_value.strip()
        return None

    async def _search_contacts_for_bulk_resume_reprocess(
        self, *, limit: int, offset: int
    ) -> tuple[list[dict[str, Any]], int | None]:
        return await self._search_contacts_for_bulk_profile_reprocess(
            limit=limit,
            offset=offset,
            include_external_profile_sources=False,
        )

    async def _search_contacts_for_bulk_profile_reprocess(
        self,
        *,
        limit: int,
        offset: int,
        include_external_profile_sources: bool,
    ) -> tuple[list[dict[str, Any]], int | None]:
        """Fetch contacts missing key profile fields and reprocessable inputs."""
        select_fields = (
            "id,name,emailAddress,addressCountry,cTimezone,skills,cRoles,cSeniority,"
            f"resumeIds,resumeNames,cWebsiteLink,cGitHubUsername,{LINKEDIN_FIELD}"
        )
        where_filters = [
            {
                "type": "or",
                "value": [
                    {
                        "type": "and",
                        "value": [
                            {"type": "isEmpty", "attribute": "addressCountry"},
                            {"type": "isEmpty", "attribute": "cTimezone"},
                        ],
                    },
                    {
                        "type": "and",
                        "value": [
                            {"type": "isEmpty", "attribute": "skills"},
                            {"type": "isEmpty", "attribute": "cRoles"},
                        ],
                    },
                    {
                        "type": "or",
                        "value": [
                            {"type": "isEmpty", "attribute": "cSeniority"},
                            {
                                "type": "equals",
                                "attribute": "cSeniority",
                                "value": "unknown",
                            },
                        ],
                    },
                ],
            }
        ]
        try:
            result = self.espo_api.request(
                "GET",
                "Contact",
                {
                    "where": where_filters,
                    "maxSize": limit,
                    "offset": offset,
                    "select": select_fields,
                    "orderBy": "modifiedAt",
                    "order": "desc",
                },
            )
        except Exception as exc:
            logger.error("Bulk resume reprocess search failed: %s", exc)
            return [], None

        contacts_raw = result.get("list", [])
        contacts = contacts_raw if isinstance(contacts_raw, list) else []
        filtered: list[dict[str, Any]] = []
        for contact in contacts:
            if not isinstance(contact, dict):
                continue
            if not self._contact_has_resume(contact) and not (
                include_external_profile_sources
                and self._contact_has_external_profile_sources(contact)
            ):
                continue
            if not self._matches_bulk_resume_reprocess_filters(contact):
                continue
            filtered.append(contact)

        total_raw = result.get("total")
        total = total_raw if isinstance(total_raw, int) else None
        return filtered, total

    async def _run_bulk_profile_reprocess_command(
        self,
        interaction: discord.Interaction,
        *,
        action_name: str,
        max_results: int,
        offset: int,
        include_external_profile_sources: bool,
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        is_steering = hasattr(
            interaction.user, "roles"
        ) and check_user_roles_with_hierarchy(
            interaction.user.roles, ["Steering Committee"]
        )
        if not is_steering:
            self._audit_command(
                interaction=interaction,
                action=action_name,
                result="denied",
                metadata={
                    "reason": "missing_required_role",
                },
            )
            await interaction.followup.send(
                "You must have Steering Committee role or higher to run this.",
                ephemeral=True,
            )
            return

        clamped_limit = max(1, min(int(max_results or 0), 25))
        clamped_offset = max(0, int(offset or 0))
        contacts, total = await self._search_contacts_for_bulk_profile_reprocess(
            limit=clamped_limit,
            offset=clamped_offset,
            include_external_profile_sources=include_external_profile_sources,
        )

        if not contacts:
            self._audit_command(
                interaction=interaction,
                action=action_name,
                result="success",
                metadata={
                    "results": 0,
                    "offset": clamped_offset,
                    "limit": clamped_limit,
                },
            )
            await interaction.followup.send(
                "No contacts found with missing country/timezone, skills/roles, "
                "or seniority and reprocessable profile inputs.",
                ephemeral=True,
            )
            return

        if len(contacts) == 1:
            await self._prompt_reprocess_resume_confirmation(
                interaction=interaction,
                contact=contacts[0],
                search_term="bulk_missing_fields",
            )
            return

        contact_lookup: dict[str, dict[str, Any]] = {}
        lines: list[str] = []
        for contact in contacts:
            contact_id = str(contact.get("id", "")).strip()
            if not contact_id:
                continue
            contact_lookup[contact_id] = contact
            name = str(contact.get("name") or "Unknown")
            reason = self._bulk_resume_missing_summary(contact)
            resume_name = self._extract_latest_resume_name_from_contact(contact)
            if resume_name or self._contact_has_resume(contact):
                input_label = resume_name or "latest resume"
            else:
                input_label = (
                    "CRM profile sources: "
                    + self._contact_external_profile_source_summary(contact)
                )
            lines.append(f"- {name} ({contact_id}) - {reason}; input: {input_label}")

        class BulkProfileReviewSelect(discord.ui.Select):
            def __init__(
                self,
                crm_cog: Any,
                options: list[dict[str, Any]],
                contact_lookup: dict[str, dict[str, Any]],
            ) -> None:
                self.crm_cog = crm_cog
                self.contact_lookup = contact_lookup
                select_options: list[discord.SelectOption] = []
                for item in options:
                    item_id = str(item.get("id", "")).strip()
                    if not item_id:
                        continue
                    label = str(item.get("name") or item_id)
                    label = _truncate_component_label(label, limit=100)
                    description = _truncate_component_label(
                        self.crm_cog._bulk_resume_missing_summary(item),
                        limit=100,
                    )
                    select_options.append(
                        discord.SelectOption(
                            label=label,
                            value=item_id,
                            description=description,
                        )
                    )
                super().__init__(
                    placeholder=_truncate_component_placeholder(
                        "Select a contact to review for enrichment"
                    ),
                    min_values=1,
                    max_values=1,
                    options=select_options,
                )

            async def callback(self, interaction: discord.Interaction) -> None:
                contact_id = self.values[0]
                contact = self.contact_lookup.get(contact_id)
                if not contact:
                    await interaction.response.send_message(
                        "Selected contact not found. Re-run the command.",
                        ephemeral=True,
                    )
                    return
                await interaction.response.defer(ephemeral=True)
                await self.crm_cog._prompt_reprocess_resume_confirmation(
                    interaction=interaction,
                    contact=contact,
                    search_term="bulk_missing_fields",
                )

        class BulkProfileReviewSelectView(discord.ui.View):
            def __init__(
                self,
                crm_cog: Any,
                options: list[dict[str, Any]],
            ) -> None:
                super().__init__(timeout=600)
                self.add_item(
                    BulkProfileReviewSelect(
                        crm_cog=crm_cog,
                        options=options,
                        contact_lookup=contact_lookup,
                    )
                )

        summary = (
            f"Found {len(contact_lookup)} contacts with missing fields. "
            "Select one to open its enrichment confirmation:"
        )
        if total is not None and total > len(contact_lookup):
            filter_label = (
                "profile-input checks"
                if include_external_profile_sources
                else "resume checks"
            )
            summary = (
                f"Found {total} contacts in CRM matching the filters; after "
                f"{filter_label}, showing {len(contact_lookup)}:"
            )

        message_parts = [summary, *lines]
        messages: list[str] = []
        current_message = ""
        for part in message_parts:
            candidate = part if not current_message else f"{current_message}\n{part}"
            if len(candidate) <= 2000:
                current_message = candidate
                continue
            if current_message:
                messages.append(current_message)
                current_message = part
                continue
            messages.append(_truncate_component_placeholder(part, limit=2000))
            current_message = ""
        if current_message:
            messages.append(current_message)

        self._audit_command(
            interaction=interaction,
            action=action_name,
            result="success",
            metadata={
                "results": len(contact_lookup),
                "offset": clamped_offset,
                "limit": clamped_limit,
                "include_external_profile_sources": include_external_profile_sources,
            },
        )
        for index, message in enumerate(messages):
            if index == 0:
                await interaction.followup.send(
                    message,
                    view=BulkProfileReviewSelectView(self, contacts),
                    ephemeral=True,
                )
                continue
            await interaction.followup.send(
                message,
                ephemeral=True,
            )

    async def _get_latest_resume_attachment_for_contact(
        self, contact_id: str
    ) -> tuple[str | None, str | None]:
        """Return the most recently attached resume ID and filename."""
        contact_data = self.espo_api.request("GET", f"Contact/{contact_id}")

        resume_ids = contact_data.get("resumeIds")
        if not isinstance(resume_ids, list) or not resume_ids:
            return None, None

        attachment_id = str(resume_ids[-1])
        filename = None
        resume_names = contact_data.get("resumeNames")
        if isinstance(resume_names, dict):
            filename_value = resume_names.get(attachment_id)
            if isinstance(filename_value, str) and filename_value.strip():
                filename = filename_value.strip()

        return attachment_id, filename

    async def _prompt_reprocess_resume_confirmation(
        self,
        interaction: discord.Interaction,
        contact: dict[str, Any],
        search_term: str,
    ) -> None:
        """Prompt for confirmation to reprocess the selected contact's profile."""
        raw_contact_id = contact.get("id")
        contact_id = str(raw_contact_id).strip() if raw_contact_id is not None else ""
        if not contact_id:
            self._audit_command(
                interaction=interaction,
                action="crm.reprocess_profile",
                result="error",
                metadata={
                    "search_term": search_term,
                    "reason": "contact_id_missing",
                },
            )
            await interaction.followup.send("❌ Contact ID not found.", ephemeral=True)
            return

        contact_name = str(contact.get("name", "Unknown"))
        (
            attachment_id,
            filename,
        ) = await self._get_latest_resume_attachment_for_contact(contact_id)
        has_profile_sources = self._contact_has_external_profile_sources(contact)
        if not attachment_id and not has_profile_sources:
            self._audit_command(
                interaction=interaction,
                action="crm.reprocess_profile",
                result="denied",
                metadata={
                    "search_term": search_term,
                    "contact_id": contact_id,
                    "contact_name": contact_name,
                    "stage": "no_resume_on_file",
                },
                resource_type="crm_contact",
                resource_id=contact_id,
            )
            await interaction.followup.send(
                f"❌ No resume found for `{contact_name}`. Upload a resume first.",
                ephemeral=True,
            )
            return

        has_resume = bool(attachment_id)
        display_filename = filename or (
            "latest resume" if has_resume else "CRM profile sources"
        )
        view = ResumeReprocessConfirmationView(
            crm_cog=self,
            interaction=interaction,
            contact_id=contact_id,
            contact_name=contact_name,
            attachment_id=attachment_id or "",
            filename=display_filename,
            has_resume=has_resume,
        )
        confirmation_message = (
            f"⚠️ Reprocess profile for `{contact_name}` from resume `{display_filename}` "
            "and include any fetchable profile sources?"
            if has_resume
            else f"⚠️ Reprocess profile for `{contact_name}` from CRM profile sources?"
        )
        await interaction.followup.send(
            confirmation_message,
            view=view,
            ephemeral=True,
        )

    async def _start_resume_reprocess_from_contact(
        self,
        interaction: discord.Interaction,
        contact: dict[str, Any],
        search_term: str,
    ) -> None:
        """Start profile reprocessing for a selected contact without extra confirmation."""
        raw_contact_id = contact.get("id")
        contact_id = str(raw_contact_id).strip() if raw_contact_id is not None else ""
        if not contact_id:
            self._audit_command(
                interaction=interaction,
                action="crm.reprocess_profile",
                result="error",
                metadata={
                    "search_term": search_term,
                    "reason": "contact_id_missing",
                },
            )
            await interaction.followup.send("❌ Contact ID not found.", ephemeral=True)
            return

        contact_name = str(contact.get("name", "Unknown"))
        (
            attachment_id,
            filename,
        ) = await self._get_latest_resume_attachment_for_contact(contact_id)
        has_profile_sources = self._contact_has_external_profile_sources(contact)
        if not attachment_id and not has_profile_sources:
            await self._prompt_upload_resume_for_contact(
                interaction=interaction,
                contact=contact,
                search_term=search_term,
            )
            return

        has_resume = bool(attachment_id)
        display_filename = filename or (
            "latest resume" if has_resume else "CRM profile sources"
        )
        await self._run_resume_extract_and_preview(
            interaction=interaction,
            contact_id=contact_id,
            contact_name=contact_name,
            attachment_id=attachment_id or "",
            filename=display_filename,
            link_member=None,
            action="crm.reprocess_profile",
            status_message=(
                "🔄 Reprocessing profile inputs and extracting profile fields now..."
            ),
        )

    async def _prompt_upload_resume_for_contact(
        self,
        interaction: discord.Interaction,
        contact: dict[str, Any],
        search_term: str,
    ) -> None:
        """Hand off a selected contact without a resume to the upload flow."""
        raw_contact_id = contact.get("id")
        contact_id = str(raw_contact_id).strip() if raw_contact_id is not None else ""
        if not contact_id:
            self._audit_command(
                interaction=interaction,
                action="crm.reprocess_profile",
                result="error",
                metadata={
                    "search_term": search_term,
                    "reason": "contact_id_missing",
                    "stage": "upload_resume_prompt",
                },
            )
            await interaction.followup.send("❌ Contact ID not found.", ephemeral=True)
            return

        contact_name = str(contact.get("name", "Unknown"))
        self._audit_command(
            interaction=interaction,
            action="crm.reprocess_profile",
            result="success",
            metadata={
                "search_term": search_term,
                "contact_id": contact_id,
                "contact_name": contact_name,
                "stage": "upload_resume_prompt_shown",
            },
            resource_type="crm_contact",
            resource_id=contact_id,
        )
        await interaction.followup.send(
            "⚠️ "
            f"`{contact_name}` does not have a resume on file yet. Continue with "
            f"`/upload-resume` and set `search_term` to `{contact_id}` to attach "
            "one for this contact.",
            ephemeral=True,
        )

    @app_commands.command(
        name="update-contact",
        description="Update CRM contact fields and resume details.",
    )
    @app_commands.describe(
        github="GitHub username to set",
        linkedin="LinkedIn profile URL to set",
        skills="Comma-separated skills; supports `skill:4` for strength",
        rate_range="Rate range text to set",
        desired_hours="Desired weekly hours (e.g. 0-60 or 40)",
        website="Comma-separated website links to set",
        location="Location to parse (city, state, country, timezone)",
        resume="Resume file to upload and analyze",
        overwrite="Replace existing resumes instead of appending",
        search_term="Email, name, or contact ID (optional). Omit to update your own contact.",
    )
    async def update_contact(
        self,
        interaction: discord.Interaction,
        github: str | None = None,
        linkedin: str | None = None,
        skills: str | None = None,
        rate_range: str | None = None,
        desired_hours: str | None = None,
        website: str | None = None,
        location: str | None = None,
        resume: discord.Attachment | None = None,
        overwrite: bool = False,
        search_term: str | None = None,
    ) -> None:
        """Update CRM contact fields for yourself or another contact."""
        try:
            await interaction.response.defer(ephemeral=True)

            has_updates = any(
                value.strip() if isinstance(value, str) else bool(value)
                for value in (
                    github,
                    linkedin,
                    skills,
                    rate_range,
                    desired_hours,
                    website,
                    location,
                )
            )
            if not has_updates and resume is None:
                self._audit_command(
                    interaction=interaction,
                    action="crm.update_contact",
                    result="denied",
                    metadata={"reason": "no_update_fields"},
                )
                await interaction.followup.send(
                    "❌ Provide at least one of `github`, `linkedin`, `skills`, `rate_range`, "
                    "`desired_hours`, `website`, `location`, or `resume`.",
                    ephemeral=True,
                )
                return

            if resume is not None:
                if not await self._validate_resume_attachment(
                    interaction=interaction,
                    action="crm.update_contact",
                    attachment=resume,
                    failure_result="denied",
                ):
                    return

            is_steering = hasattr(
                interaction.user, "roles"
            ) and check_user_roles_with_hierarchy(
                interaction.user.roles, ["Steering Committee"]
            )
            if search_term and not is_steering:
                self._audit_command(
                    interaction=interaction,
                    action="crm.update_contact",
                    result="denied",
                    metadata={
                        "search_term": search_term,
                        "reason": "missing_required_role",
                    },
                )
                await interaction.followup.send(
                    "❌ You must have Steering Committee role or higher to update another contact.",
                    ephemeral=True,
                )
                return

            target_contact = None
            target_scope = "self"

            if search_term:
                contacts = await self._search_contacts_for_lookup(search_term)
                if not contacts:
                    self._audit_command(
                        interaction=interaction,
                        action="crm.update_contact",
                        result="success",
                        metadata={
                            "search_term": search_term,
                            "contact_found": False,
                            "target_scope": "other",
                        },
                    )
                    await interaction.followup.send(
                        f"❌ No contact found for: `{search_term}`",
                        ephemeral=True,
                    )
                    return

                if len(contacts) > 1:
                    self._audit_command(
                        interaction=interaction,
                        action="crm.update_contact",
                        result="success",
                        metadata={
                            "search_term": search_term,
                            "contact_found": False,
                            "target_scope": "other",
                            "reason": "multiple_contacts",
                        },
                    )
                    await interaction.followup.send(
                        f"❌ Multiple contacts found for `{search_term}`. Please be more specific or use the contact ID.",
                        ephemeral=True,
                    )
                    return

                target_contact = contacts[0]
                target_scope = "other"
            else:
                target_contact = await self._find_contact_by_discord_user(
                    interaction.user
                )
                if not target_contact:
                    self._audit_command(
                        interaction=interaction,
                        action="crm.update_contact",
                        result="denied",
                        metadata={
                            "target_scope": "self",
                            "reason": "discord_not_linked",
                        },
                    )
                    await interaction.followup.send(
                        "❌ Your Discord account is not linked to a CRM contact. "
                        "Please ask a Steering Committee member to link your account first.",
                        ephemeral=True,
                    )
                    return

            assert target_contact is not None
            contact_id = target_contact.get("id")
            if not contact_id:
                self._audit_command(
                    interaction=interaction,
                    action="crm.update_contact",
                    result="error",
                    metadata={
                        "search_term": search_term,
                        "error": "contact_id_missing",
                    },
                )
                await interaction.followup.send(
                    "❌ Contact ID not found.", ephemeral=True
                )
                return

            contact_name = target_contact.get("name", "Unknown")
            update_data: dict[str, object] = {}
            requested_updates: list[str] = []

            if github is not None:
                clean_github_username = github.strip().lstrip("@")
                if clean_github_username:
                    update_data["cGitHubUsername"] = clean_github_username
                    requested_updates.append("github")

            if linkedin is not None:
                clean_linkedin = linkedin.strip()
                if clean_linkedin:
                    update_data[LINKEDIN_FIELD] = clean_linkedin
                    requested_updates.append("linkedin")

            if rate_range is not None:
                clean_rate_range = rate_range.strip()
                if clean_rate_range:
                    update_data["rateRange"] = clean_rate_range
                    requested_updates.append("rate_range")

            if desired_hours is not None:
                parsed_hours = self._parse_desired_hours(desired_hours)
                if parsed_hours:
                    update_data["cDesiredHours"] = parsed_hours
                    requested_updates.append("desired_hours")
                elif desired_hours.strip():
                    self._audit_command_safe(
                        interaction=interaction,
                        action="crm.update_contact",
                        result="denied",
                        metadata={
                            "search_term": search_term,
                            "reason": "invalid_desired_hours",
                            "desired_hours": desired_hours,
                        },
                    )
                    await interaction.followup.send(
                        "❌ Invalid desired_hours. Use a number between 0-60 or a range like `0-60`.",
                        ephemeral=True,
                    )
                    return

            if website is not None:
                website_links, invalid_website_tokens = self._parse_website_links(
                    website
                )
                if invalid_website_tokens:
                    invalid_message = ", ".join(
                        f"`{item}`" for item in invalid_website_tokens
                    )
                    self._audit_command_safe(
                        interaction=interaction,
                        action="crm.update_contact",
                        result="denied",
                        metadata={
                            "search_term": search_term,
                            "reason": "invalid_website_links",
                            "website": website,
                            "invalid_website_tokens": invalid_website_tokens,
                        },
                    )
                    await interaction.followup.send(
                        f"❌ Invalid website entries: {invalid_message}. "
                        "Provide comma-separated URLs (e.g. `https://example.com, github.com/name`).",
                        ephemeral=True,
                    )
                    return
                if website_links:
                    update_data["cWebsiteLink"] = website_links
                    requested_updates.append("website")
                elif website.strip():
                    self._audit_command_safe(
                        interaction=interaction,
                        action="crm.update_contact",
                        result="denied",
                        metadata={
                            "search_term": search_term,
                            "reason": "invalid_website_links",
                            "website": website,
                        },
                    )
                    await interaction.followup.send(
                        "❌ Invalid website list. Provide comma-separated URLs (e.g. `https://example.com, github.com/name`).",
                        ephemeral=True,
                    )
                    return

            if location is not None:
                location_updates = self._parse_location_input(location)
                if location_updates:
                    update_data.update(location_updates)
                    requested_updates.append("location")
                elif location.strip():
                    self._audit_command_safe(
                        interaction=interaction,
                        action="crm.update_contact",
                        result="denied",
                        metadata={
                            "search_term": search_term,
                            "reason": "invalid_location",
                            "location": location,
                        },
                    )
                    await interaction.followup.send(
                        "❌ Unable to parse location. Try `City, State, Country` and optionally include `UTC-05:00` or `PST`.",
                        ephemeral=True,
                    )
                    return

            if skills is not None:
                parsed_skills, requested_strengths, invalid_skills = (
                    self._parse_skill_updates(skills)
                )
                if invalid_skills:
                    invalid_message = ", ".join(f"`{item}`" for item in invalid_skills)
                    self._audit_command(
                        interaction=interaction,
                        action="crm.update_contact",
                        result="denied",
                        metadata={
                            "search_term": search_term,
                            "invalid_skills": invalid_skills,
                            "reason": "invalid_skill_format",
                        },
                    )
                    await interaction.followup.send(
                        f"❌ Invalid skill entries: {invalid_message}. "
                        "Use `skill` or `skill:1-5` (e.g. `go`, `python:4`).",
                        ephemeral=True,
                    )
                    return

                if parsed_skills:
                    merged_skills, merged_attrs = self._merge_skill_update_payload(
                        target_contact, parsed_skills, requested_strengths
                    )
                    update_data["skills"] = merged_skills
                    update_data["cSkillAttrs"] = merged_attrs
                    requested_updates.append("skills")

            if not update_data and resume is None:
                self._audit_command(
                    interaction=interaction,
                    action="crm.update_contact",
                    result="denied",
                    metadata={
                        "search_term": search_term,
                        "reason": "no_effective_updates",
                    },
                )
                await interaction.followup.send(
                    "❌ No valid updatable fields were provided.",
                    ephemeral=True,
                )
                return

            if update_data:
                update_response = self.espo_api.request(
                    "PUT", f"Contact/{contact_id}", update_data
                )

                if update_response:
                    embed = discord.Embed(
                        title="✅ Contact Updated",
                        description="Successfully updated CRM contact fields.",
                        color=0x00FF00,
                    )
                    embed.add_field(
                        name="👤 Contact", value=f"{contact_name}", inline=False
                    )
                    embed.add_field(
                        name="📧 Email",
                        value=f"{target_contact.get('c508Email') or target_contact.get('emailAddress', 'N/A')}",
                        inline=True,
                    )
                    if "github" in requested_updates:
                        embed.add_field(
                            name="🐙 GitHub",
                            value=f"@{update_data['cGitHubUsername']}",
                            inline=True,
                        )
                    if "linkedin" in requested_updates:
                        embed.add_field(
                            name="🔗 LinkedIn",
                            value=update_data[LINKEDIN_FIELD],
                            inline=True,
                        )
                    if "skills" in requested_updates:
                        embed.add_field(
                            name="🧠 Skills", value=update_data["skills"], inline=False
                        )
                    if "rate_range" in requested_updates:
                        embed.add_field(
                            name="💵 Rate Range",
                            value=update_data["rateRange"],
                            inline=True,
                        )
                    if "desired_hours" in requested_updates:
                        embed.add_field(
                            name="⏱️ Desired Hours",
                            value=update_data["cDesiredHours"],
                            inline=True,
                        )
                    if "website" in requested_updates:
                        website_links_value = update_data.get("cWebsiteLink")
                        if isinstance(website_links_value, list):
                            website_value = ", ".join(
                                str(link) for link in website_links_value if link
                            )
                        elif website_links_value:
                            website_value = str(website_links_value)
                        else:
                            website_value = "N/A"
                        embed.add_field(
                            name="🌐 Website",
                            value=website_value,
                            inline=False,
                        )
                    if "location" in requested_updates:
                        location_parts = [
                            str(value)
                            for value in (
                                update_data.get("addressCity"),
                                update_data.get("addressState"),
                                update_data.get("addressCountry"),
                            )
                            if value
                        ]
                        location_value = ", ".join(location_parts)
                        timezone_value = update_data.get("cTimezone")
                        if timezone_value:
                            location_value = (
                                f"{location_value} (Timezone: {timezone_value})"
                                if location_value
                                else f"Timezone: {timezone_value}"
                            )
                        embed.add_field(
                            name="📍 Location",
                            value=location_value or "N/A",
                            inline=False,
                        )
                    embed.add_field(
                        name="🔎 Updated Fields",
                        value=", ".join(requested_updates),
                        inline=False,
                    )
                    profile_url = f"{self.base_url}/#Contact/view/{contact_id}"
                    embed.add_field(
                        name="🔗 CRM Profile",
                        value=f"[View in CRM]({profile_url})",
                        inline=True,
                    )
                    await interaction.followup.send(embed=embed, ephemeral=True)

                    logger.info(
                        f"Contact updated for {contact_name} (ID: {contact_id}) fields={requested_updates} by {interaction.user.name}"
                    )
                    self._audit_command(
                        interaction=interaction,
                        action="crm.update_contact",
                        result="success",
                        metadata={
                            "search_term": search_term,
                            "target_scope": target_scope,
                            "updated_fields": requested_updates,
                            "has_resume": resume is not None,
                        },
                        resource_type="crm_contact",
                        resource_id=str(contact_id),
                    )
                else:
                    self._audit_command(
                        interaction=interaction,
                        action="crm.update_contact",
                        result="error",
                        metadata={
                            "search_term": search_term,
                            "error": "crm_update_failed",
                        },
                        resource_type="crm_contact",
                        resource_id=str(contact_id),
                    )
                    await interaction.followup.send(
                        "❌ Failed to update contact in CRM. Please try again.",
                        ephemeral=True,
                    )
                    return

            if resume is not None:
                file_content = await resume.read()
                await self._upload_resume_attachment_to_contact(
                    interaction=interaction,
                    file_content=file_content,
                    filename=resume.filename,
                    file_size=resume.size,
                    contact=target_contact,
                    target_scope=target_scope,
                    search_term=search_term,
                    overwrite=overwrite,
                    link_user=None,
                    inferred_contact_meta=None,
                )

        except EspoAPIError as e:
            logger.error(f"EspoCRM API error in update_contact: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.update_contact",
                result="error",
                metadata={"search_term": search_term, "error": str(e)},
            )
            await interaction.followup.send(
                f"❌ CRM API error: {str(e)}", ephemeral=True
            )
        except Exception as e:
            logger.error(f"Unexpected error in update_contact: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.update_contact",
                result="error",
                metadata={"search_term": search_term, "error": str(e)},
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while updating the contact.",
                ephemeral=True,
            )

    def _parse_desired_hours(self, desired_hours: str) -> str | None:
        import re

        raw = desired_hours.strip()
        if not raw:
            return None

        normalized = raw.replace(" to ", "-")
        match = re.match(r"^\s*(\d{1,2})(?:\s*-\s*(\d{1,2}))?\s*$", normalized)
        if match is None:
            return None

        low = int(match.group(1))
        high = int(match.group(2)) if match.group(2) else None
        if high is None:
            return str(low) if 0 <= low <= 60 else None
        if low > high:
            return None
        if not (0 <= low <= 60 and 0 <= high <= 60):
            return None
        return f"{low}-{high}"

    _LOCATION_COUNTRY_ALIASES = {
        "us": "United States",
        "usa": "United States",
        "united states": "United States",
        "united states of america": "United States",
        "uk": "United Kingdom",
        "united kingdom": "United Kingdom",
        "england": "United Kingdom",
        "scotland": "United Kingdom",
        "wales": "United Kingdom",
        "uae": "United Arab Emirates",
        "united arab emirates": "United Arab Emirates",
    }
    _LOCATION_US_STATES = {
        "AL": "Alabama",
        "AK": "Alaska",
        "AZ": "Arizona",
        "AR": "Arkansas",
        "CA": "California",
        "CO": "Colorado",
        "CT": "Connecticut",
        "DE": "Delaware",
        "FL": "Florida",
        "GA": "Georgia",
        "HI": "Hawaii",
        "ID": "Idaho",
        "IL": "Illinois",
        "IN": "Indiana",
        "IA": "Iowa",
        "KS": "Kansas",
        "KY": "Kentucky",
        "LA": "Louisiana",
        "ME": "Maine",
        "MD": "Maryland",
        "MA": "Massachusetts",
        "MI": "Michigan",
        "MN": "Minnesota",
        "MS": "Mississippi",
        "MO": "Missouri",
        "MT": "Montana",
        "NE": "Nebraska",
        "NV": "Nevada",
        "NH": "New Hampshire",
        "NJ": "New Jersey",
        "NM": "New Mexico",
        "NY": "New York",
        "NC": "North Carolina",
        "ND": "North Dakota",
        "OH": "Ohio",
        "OK": "Oklahoma",
        "OR": "Oregon",
        "PA": "Pennsylvania",
        "RI": "Rhode Island",
        "SC": "South Carolina",
        "SD": "South Dakota",
        "TN": "Tennessee",
        "TX": "Texas",
        "UT": "Utah",
        "VT": "Vermont",
        "VA": "Virginia",
        "WA": "Washington",
        "WV": "West Virginia",
        "WI": "Wisconsin",
        "WY": "Wyoming",
        "DC": "District Of Columbia",
    }
    _LOCATION_STATE_NAMES = set(map(str.lower, _LOCATION_US_STATES.values()))
    _LOCATION_TIMEZONE_ABBREV_MAP = {
        "UTC": "UTC+00:00",
        "GMT": "UTC+00:00",
        "PST": "UTC-08:00",
        "PDT": "UTC-07:00",
        "MST": "UTC-07:00",
        "MDT": "UTC-06:00",
        "CST": "UTC-06:00",
        "CDT": "UTC-05:00",
        "EST": "UTC-05:00",
        "EDT": "UTC-04:00",
        "CET": "UTC+01:00",
        "EET": "UTC+02:00",
        "IST": "UTC+05:30",
        "SGT": "UTC+08:00",
        "HKT": "UTC+08:00",
        "JST": "UTC+09:00",
        "KST": "UTC+09:00",
        "AEST": "UTC+10:00",
        "AEDT": "UTC+11:00",
    }
    _LOCATION_CITY_TIMEZONE_HINTS = {
        "san francisco": "UTC-08:00",
        "los angeles": "UTC-08:00",
        "seattle": "UTC-08:00",
        "denver": "UTC-07:00",
        "phoenix": "UTC-07:00",
        "chicago": "UTC-06:00",
        "dallas": "UTC-06:00",
        "houston": "UTC-06:00",
        "austin": "UTC-06:00",
        "new york": "UTC-05:00",
        "boston": "UTC-05:00",
        "atlanta": "UTC-05:00",
        "washington": "UTC-05:00",
        "london": "UTC+00:00",
        "dublin": "UTC+00:00",
        "lisbon": "UTC+00:00",
        "paris": "UTC+01:00",
        "berlin": "UTC+01:00",
        "amsterdam": "UTC+01:00",
        "rome": "UTC+01:00",
        "madrid": "UTC+01:00",
        "bucharest": "UTC+02:00",
        "athens": "UTC+02:00",
        "kyiv": "UTC+02:00",
        "nairobi": "UTC+03:00",
        "istanbul": "UTC+03:00",
        "dubai": "UTC+04:00",
        "mumbai": "UTC+05:30",
        "bangalore": "UTC+05:30",
        "bengaluru": "UTC+05:30",
        "delhi": "UTC+05:30",
        "singapore": "UTC+08:00",
        "shanghai": "UTC+08:00",
        "beijing": "UTC+08:00",
        "tokyo": "UTC+09:00",
        "seoul": "UTC+09:00",
        "sydney": "UTC+10:00",
        "melbourne": "UTC+10:00",
    }

    def _parse_website_links(self, website: str) -> tuple[list[str], list[str]]:
        from five08.crm_normalization import normalize_website_url

        links: list[str] = []
        invalid_tokens: list[str] = []
        seen: set[str] = set()
        for raw in website.split(","):
            candidate = raw.strip()
            if not candidate:
                continue
            normalized = normalize_website_url(candidate)
            if not normalized:
                invalid_tokens.append(candidate)
                continue
            if normalized in seen:
                continue
            links.append(normalized)
            seen.add(normalized)
        return links, invalid_tokens

    def _parse_location_input(self, location: str) -> dict[str, str]:
        import re

        from five08.crm_normalization import (
            normalize_city,
            normalize_country,
            normalize_state,
            normalize_timezone,
        )

        raw = location.strip()
        if not raw:
            return {}

        def normalize_country_token(token: str) -> str | None:
            key = re.sub(r"[.]", "", token.strip().lower())
            if not key:
                return None
            if key in self._LOCATION_COUNTRY_ALIASES:
                return self._LOCATION_COUNTRY_ALIASES[key]
            return normalize_country(token)

        def is_country_token(token: str) -> bool:
            key = re.sub(r"[.]", "", token.strip().lower())
            return key in self._LOCATION_COUNTRY_ALIASES

        def normalize_state_token(token: str) -> str | None:
            key = token.strip().upper()
            if key in self._LOCATION_US_STATES:
                return self._LOCATION_US_STATES[key]
            return normalize_state(token)

        def is_state_token(token: str) -> bool:
            key = token.strip().upper()
            if key in self._LOCATION_US_STATES:
                return True
            return token.strip().lower() in self._LOCATION_STATE_NAMES

        def parse_timezone_candidate(value: str) -> str | None:
            cleaned = value.strip()
            if not cleaned:
                return None
            normalized = normalize_timezone(cleaned)
            if normalized:
                return normalized
            abbrev = cleaned.upper()
            return self._LOCATION_TIMEZONE_ABBREV_MAP.get(abbrev)

        timezone: str | None = None
        remainder = raw
        paren_match = re.search(r"\(([^)]+)\)", remainder)
        if paren_match:
            tz_candidate = parse_timezone_candidate(paren_match.group(1))
            if tz_candidate:
                timezone = tz_candidate
                remainder = (
                    remainder[: paren_match.start()] + remainder[paren_match.end() :]
                ).strip()

        segments = [
            segment.strip() for segment in remainder.split(",") if segment.strip()
        ]
        if segments:
            tz_candidate = parse_timezone_candidate(segments[-1])
            if tz_candidate:
                timezone = tz_candidate
                segments = segments[:-1]

        city: str | None = None
        state: str | None = None
        country: str | None = None

        if len(segments) == 1:
            token = segments[0]
            normalized_state = normalize_state_token(token)
            if normalized_state:
                state = normalized_state
            else:
                normalized_country = normalize_country_token(token)
                if normalized_country:
                    country = normalized_country
                else:
                    city = normalize_city(token)
        elif len(segments) == 2:
            token0 = segments[0]
            token1 = segments[1]
            if is_country_token(token1):
                if is_state_token(token0):
                    state = normalize_state_token(token0)
                    country = normalize_country_token(token1)
                else:
                    city = normalize_city(token0)
                    country = normalize_country_token(token1)
            elif is_state_token(token1):
                city = normalize_city(token0)
                state = normalize_state_token(token1)
                if token1.strip().upper() in self._LOCATION_US_STATES:
                    country = "United States"
            else:
                city = normalize_city(token0)
                country = normalize_country_token(token1)
                if not country:
                    state = normalize_state_token(token1)
        elif len(segments) >= 3:
            city = normalize_city(", ".join(segments[:-2]))
            state_token = segments[-2]
            country_token = segments[-1]
            state = normalize_state_token(state_token)
            country = normalize_country_token(country_token)
            if not country and is_country_token(state_token):
                country = normalize_country_token(state_token)
                state = None

        if not timezone and city:
            timezone = self._LOCATION_CITY_TIMEZONE_HINTS.get(city.lower())

        updates: dict[str, str] = {}
        if city:
            updates["addressCity"] = city
        if state:
            updates["addressState"] = state
        if country:
            updates["addressCountry"] = country
        if timezone:
            updates["cTimezone"] = timezone

        return updates

    async def _check_existing_resume(
        self, contact_id: str, filename: str, filesize: int
    ) -> tuple[bool, str | None]:
        """Check if contact already has a resume with the same name and size."""
        try:
            # Get current contact data
            contact_data = self.espo_api.request("GET", f"Contact/{contact_id}")
            current_resume_ids = contact_data.get("resumeIds", [])

            # Check each existing resume
            for resume_id in current_resume_ids:
                try:
                    # Get attachment details
                    attachment_data = self.espo_api.request(
                        "GET", f"Attachment/{resume_id}"
                    )

                    # Compare filename and size
                    if (
                        attachment_data.get("name") == filename
                        and attachment_data.get("size") == filesize
                    ):
                        return True, resume_id

                except EspoAPIError:
                    # If we can't fetch attachment details, skip it
                    continue

            return False, None

        except EspoAPIError as e:
            logger.error(f"Failed to check existing resumes: {e}")
            return False, None

    async def _update_contact_resume(
        self, contact_id: str, attachment_id: str, overwrite: bool = False
    ) -> bool:
        """Update contact's resume field with the attachment ID."""
        try:
            # Get current contact data to preserve existing resume IDs
            contact_data = self.espo_api.request("GET", f"Contact/{contact_id}")
            current_resume_ids = contact_data.get("resumeIds", [])

            # Handle overwrite vs append
            if overwrite:
                # Replace all existing resumes with just this one
                new_resume_ids = [attachment_id]
            else:
                # Add new attachment ID to the end of resume IDs list
                if attachment_id not in current_resume_ids:
                    current_resume_ids.append(attachment_id)
                new_resume_ids = current_resume_ids

            # Update the contact with new resume IDs
            update_data = {"resumeIds": new_resume_ids}

            self.espo_api.request("PUT", f"Contact/{contact_id}", update_data)
            return True
        except EspoAPIError as e:
            logger.error(f"Failed to update contact resume: {e}")
            return False

    async def _upload_resume_attachment_to_contact(
        self,
        *,
        interaction: discord.Interaction,
        file_content: bytes,
        filename: str,
        file_size: int,
        contact: dict[str, Any],
        target_scope: str,
        search_term: str | None,
        overwrite: bool,
        link_user: discord.Member | None,
        inferred_contact_meta: dict[str, Any] | None,
    ) -> None:
        """Upload attachment and launch the worker preview for a given contact."""
        contact_id = contact.get("id")
        contact_name = contact.get("name", "Unknown")

        if not contact_id:
            self._audit_command(
                interaction=interaction,
                action="crm.upload_resume",
                result="error",
                metadata={
                    "search_term": search_term,
                    "filename": filename,
                    "error": "contact_id_missing",
                },
            )
            await interaction.followup.send("❌ Contact ID not found.", ephemeral=True)
            return

        try:
            attachment = self.espo_api.upload_file(
                file_content=file_content,
                filename=filename,
                related_type="Contact",
                related_id=contact_id,
                field="resume",
            )

            attachment_id = attachment.get("id")
            if not attachment_id:
                self._audit_command(
                    interaction=interaction,
                    action="crm.upload_resume",
                    result="error",
                    metadata={
                        "search_term": search_term,
                        "filename": filename,
                        "error": "attachment_id_missing",
                    },
                    resource_type="crm_contact",
                    resource_id=str(contact_id),
                )
                await interaction.followup.send(
                    "❌ Failed to upload file to CRM.", ephemeral=True
                )
                return

            if not await self._update_contact_resume(
                contact_id, attachment_id, overwrite
            ):
                self._audit_command(
                    interaction=interaction,
                    action="crm.upload_resume",
                    result="error",
                    metadata={
                        "search_term": search_term,
                        "filename": filename,
                        "attachment_id": attachment_id,
                        "overwrite": overwrite,
                        "target_scope": target_scope,
                        "reason": "resume_link_update_failed",
                    },
                    resource_type="crm_contact",
                    resource_id=str(contact_id),
                )
                await interaction.followup.send(
                    "⚠️ File uploaded, but failed to link in contact resume field.",
                    ephemeral=True,
                )
                return

            logger.info(
                "Resume uploaded for %s (contact_id=%s, attachment_id=%s) by %s",
                contact_name,
                contact_id,
                attachment_id,
                interaction.user.name,
            )
            success_metadata = {
                "search_term": search_term,
                "filename": filename,
                "size_bytes": file_size,
                "overwrite": overwrite,
                "target_scope": target_scope,
                "attachment_id": attachment_id,
                "stage": "uploaded_and_linked",
            }
            if inferred_contact_meta:
                for key in ("method", "value"):
                    value = inferred_contact_meta.get(key)
                    if value:
                        success_metadata[f"inferred_{key}"] = value

            self._audit_command(
                interaction=interaction,
                action="crm.upload_resume",
                result="success",
                metadata=success_metadata,
                resource_type="crm_contact",
                resource_id=str(contact_id),
            )
            await self._run_resume_extract_and_preview(
                interaction=interaction,
                contact_id=contact_id,
                contact_name=contact_name,
                attachment_id=attachment_id,
                filename=filename,
                link_member=link_user,
            )
        except EspoAPIError as e:
            logger.error(f"Failed to upload file to EspoCRM: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.upload_resume",
                result="error",
                metadata={
                    "search_term": search_term,
                    "filename": filename,
                    "error": str(e),
                },
                resource_type="crm_contact",
                resource_id=str(contact_id),
            )
            await interaction.followup.send(
                f"❌ Failed to upload file to CRM: {str(e)}",
                ephemeral=True,
            )

    @app_commands.command(
        name="upload-resume",
        description="Upload resume, extract profile fields, and preview CRM updates",
    )
    @app_commands.describe(
        file="Resume file to upload (PDF or DOCX)",
        search_term="Email, name, or contact ID (Steering Committee+ only). Omit to infer from resume.",
        overwrite="Replace existing resumes instead of appending",
        link_user="Discord user to link to this CRM contact (optional, Steering Committee+ for others)",
    )
    async def upload_resume(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment,
        search_term: str | None = None,
        overwrite: bool = False,
        link_user: discord.Member | None = None,
    ) -> None:
        """Upload resume and run backend extraction to preview CRM updates."""
        try:
            await interaction.response.defer(ephemeral=True)

            if not await self._validate_resume_attachment(
                interaction=interaction,
                action="crm.upload_resume",
                attachment=file,
                failure_result="error",
            ):
                return

            is_steering = hasattr(
                interaction.user, "roles"
            ) and check_user_roles_with_hierarchy(
                interaction.user.roles, ["Steering Committee"]
            )
            if search_term and not is_steering:
                self._audit_command(
                    interaction=interaction,
                    action="crm.upload_resume",
                    result="denied",
                    metadata={
                        "search_term": search_term,
                        "filename": file.filename,
                        "target_scope": "other",
                        "reason": "missing_required_role_search",
                    },
                )
                await interaction.followup.send(
                    "❌ You must have Steering Committee role or higher to upload a resume for another contact.",
                    ephemeral=True,
                )
                return
            if (
                link_user is not None
                and link_user.id != interaction.user.id
                and not is_steering
            ):
                self._audit_command(
                    interaction=interaction,
                    action="crm.upload_resume",
                    result="denied",
                    metadata={
                        "filename": file.filename,
                        "target_scope": "other",
                        "reason": "missing_required_role_link_user",
                    },
                )
                await interaction.followup.send(
                    "❌ You must have Steering Committee role or higher to upload a resume for another Discord user.",
                    ephemeral=True,
                )
                return
            if not is_steering:
                link_user = None

            # Read attachment once for Steering Committee resume-based inference.
            file_content = await file.read()

            # Determine target contact
            target_contact = None
            target_scope = "self"
            inferred_contact_meta: dict[str, Any] | None = None

            if search_term:
                contacts = await self._search_contacts_for_lookup(search_term)
                if not contacts:
                    self._audit_command(
                        interaction=interaction,
                        action="crm.upload_resume",
                        result="error",
                        metadata={
                            "search_term": search_term,
                            "filename": file.filename,
                            "contact_found": False,
                            "target_scope": "other",
                        },
                    )
                    await interaction.followup.send(
                        f"❌ No contact found for: `{search_term}`",
                        ephemeral=True,
                    )
                    return
                if len(contacts) > 1:
                    self._audit_command(
                        interaction=interaction,
                        action="crm.upload_resume",
                        result="error",
                        metadata={
                            "search_term": search_term,
                            "filename": file.filename,
                            "contact_found": False,
                            "target_scope": "other",
                            "reason": "multiple_contacts",
                        },
                    )
                    await interaction.followup.send(
                        f"⚠️ Multiple contacts found for `{search_term}`. "
                        "Please be more specific or use the contact ID.",
                        ephemeral=True,
                    )
                    return
                target_contact = contacts[0]
                target_scope = "other"
            elif is_steering and link_user is not None:
                # Uploading for linked user (Steering Committee+ path)
                target_scope = "other"
                target_contact = await self._find_contact_by_discord_user(link_user)
                if not target_contact:
                    create_payload = (
                        await self._build_contact_payload_for_link_user_async(
                            user=link_user,
                            file_content=file_content,
                            filename=file.filename,
                        )
                    )
                    self._audit_command(
                        interaction=interaction,
                        action="crm.upload_resume",
                        result="error",
                        metadata={
                            "filename": file.filename,
                            "target_scope": target_scope,
                            "reason": "discord_not_linked",
                            "stage": "create_contact_prompt_shown",
                            "link_user_id": str(link_user.id),
                        },
                    )
                    view = ResumeCreateContactView(
                        crm_cog=self,
                        interaction=interaction,
                        file_content=file_content,
                        filename=file.filename,
                        file_size=file.size,
                        search_term=search_term,
                        overwrite=overwrite,
                        link_user=link_user,
                        inferred_contact_meta={
                            "reason": "discord_not_linked",
                            "link_user_id": str(link_user.id),
                        },
                        target_scope=target_scope,
                        create_payload_override=create_payload,
                        created_target_scope="other_autocreated",
                    )
                    await interaction.followup.send(
                        "⚠️ The provided Discord user is not linked to a CRM contact. "
                        "Would you like to create a new contact for this Discord user "
                        "from the resume details?",
                        view=view,
                        ephemeral=True,
                    )
                    return
            elif is_steering:
                # Uploading for contact inferred from resume content
                (
                    target_contact,
                    inferred_contact_meta,
                ) = await self._infer_contact_from_resume(
                    file_content,
                    filename=file.filename,
                )
                if not target_contact:
                    inferred_method = (inferred_contact_meta or {}).get("method")
                    inferred_value = (inferred_contact_meta or {}).get("value")
                    inferred_reason = (inferred_contact_meta or {}).get(
                        "reason", "resume_contact_not_found"
                    )
                    inferred_attempts = (inferred_contact_meta or {}).get("attempts")
                    inferred_hints = (inferred_contact_meta or {}).get("hints")
                    if not isinstance(inferred_hints, dict):
                        inferred_hints = None
                    inference_metadata = {
                        "filename": file.filename,
                        "target_scope": "resume_inferred",
                        "reason": inferred_reason,
                    }
                    if inferred_method:
                        inference_metadata["inferred_method"] = inferred_method
                    if inferred_value:
                        inference_metadata["inferred_value"] = inferred_value
                    if inferred_attempts is not None:
                        inference_metadata["inferred_attempts"] = inferred_attempts

                    inferred_attempts_text = (
                        await self._build_inference_lookup_summary_async(
                            file_content=file_content,
                            attempts=inferred_attempts
                            if isinstance(inferred_attempts, list)
                            else None,
                            hints=inferred_hints,
                            filename=file.filename,
                        )
                    )

                    if inferred_reason == "multiple_matches" and inferred_value:
                        self._audit_command(
                            interaction=interaction,
                            action="crm.upload_resume",
                            result="error",
                            metadata=inference_metadata,
                        )
                        await interaction.followup.send(
                            f"⚠️ Multiple contacts match `{inferred_value}` from the resume. "
                            "Please provide `search_term` or `link_user`."
                            + inferred_attempts_text,
                            ephemeral=True,
                        )
                    elif inferred_reason == "no_matching_contact":
                        self._audit_command(
                            interaction=interaction,
                            action="crm.upload_resume",
                            result="error",
                            metadata=inference_metadata,
                        )
                        view = ResumeCreateContactView(
                            crm_cog=self,
                            interaction=interaction,
                            file_content=file_content,
                            filename=file.filename,
                            file_size=file.size,
                            search_term=search_term,
                            overwrite=overwrite,
                            link_user=link_user,
                            inferred_contact_meta=inferred_contact_meta,
                            target_scope="resume_inferred",
                        )
                        await interaction.followup.send(
                            "⚠️ Could not find a unique contact from this resume. "
                            "Would you like to create a new contact from the parsed details?"
                            + inferred_attempts_text
                            + await self._build_resume_parsed_identity_summary_async(
                                file_content,
                                hints=inferred_hints,
                                filename=file.filename,
                            ),
                            view=view,
                            ephemeral=True,
                        )
                    else:
                        self._audit_command(
                            interaction=interaction,
                            action="crm.upload_resume",
                            result="error",
                            metadata=inference_metadata,
                        )
                        await interaction.followup.send(
                            "⚠️ Resume-based contact inference failed. "
                            "Please provide `search_term` or `link_user`.",
                            ephemeral=True,
                        )
                    return
                target_scope = "resume"
            else:
                # Uploading own resume - find contact by Discord user ID
                target_contact = await self._find_contact_by_discord_user(
                    interaction.user
                )
                if not target_contact:
                    self._audit_command(
                        interaction=interaction,
                        action="crm.upload_resume",
                        result="error",
                        metadata={
                            "filename": file.filename,
                            "target_scope": "self",
                            "reason": "discord_not_linked",
                        },
                    )
                    await interaction.followup.send(
                        "❌ Your Discord account is not linked to a CRM contact. "
                        "Please ask a Steering Committee member to link your account first.",
                        ephemeral=True,
                    )
                    return

            assert target_contact is not None
            await self._upload_resume_attachment_to_contact(
                interaction=interaction,
                file_content=file_content,
                filename=file.filename,
                file_size=file.size,
                contact=target_contact,
                target_scope=target_scope,
                search_term=search_term,
                overwrite=overwrite,
                link_user=link_user,
                inferred_contact_meta=inferred_contact_meta,
            )

        except Exception as e:
            logger.error(f"Unexpected error in upload_resume: {e}")
            self._audit_command(
                interaction=interaction,
                action="crm.upload_resume",
                result="error",
                metadata={
                    "search_term": search_term,
                    "filename": file.filename,
                    "error": str(e),
                },
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while uploading the resume.",
                ephemeral=True,
            )

    @app_commands.command(
        name="reprocess-profile",
        description="Reprocess a profile from the latest resume or CRM profile sources",
    )
    @app_commands.describe(search_term="Email, 508 username, 508 email, or contact ID.")
    async def reprocess_profile(
        self, interaction: discord.Interaction, search_term: str
    ) -> None:
        """Re-run profile extraction for a contact's latest inputs."""
        try:
            await interaction.response.defer(ephemeral=True)

            is_steering = hasattr(
                interaction.user, "roles"
            ) and check_user_roles_with_hierarchy(
                interaction.user.roles, ["Steering Committee"]
            )
            if not is_steering:
                self._audit_command(
                    interaction=interaction,
                    action="crm.reprocess_profile",
                    result="denied",
                    metadata={
                        "search_term": search_term,
                        "target_scope": "other",
                        "reason": "missing_required_role",
                    },
                )
                await interaction.followup.send(
                    "❌ You must have Steering Committee role or higher to reprocess another profile.",
                    ephemeral=True,
                )
                return

            contacts = await self._search_contacts_for_reprocess_resume(search_term)
            if not contacts:
                self._audit_command(
                    interaction=interaction,
                    action="crm.reprocess_profile",
                    result="denied",
                    metadata={
                        "search_term": search_term,
                        "contact_found": False,
                        "target_scope": "other",
                    },
                )
                await interaction.followup.send(
                    f"❌ No contact found for: `{search_term}`",
                    ephemeral=True,
                )
                return

            if len(contacts) > 1:
                await self._show_reprocess_resume_contact_choices(
                    interaction=interaction,
                    search_term=search_term,
                    contacts=contacts,
                )
                return

            contact = contacts[0]
            if self._contact_has_resume(
                contact
            ) or self._contact_has_external_profile_sources(contact):
                await self._prompt_reprocess_resume_confirmation(
                    interaction=interaction,
                    contact=contact,
                    search_term=search_term,
                )
            else:
                await self._prompt_upload_resume_for_contact(
                    interaction=interaction,
                    contact=contact,
                    search_term=search_term,
                )
        except Exception as e:
            logger.error("Unexpected error in reprocess_profile: %s", e)
            self._audit_command(
                interaction=interaction,
                action="crm.reprocess_profile",
                result="error",
                metadata={
                    "search_term": search_term,
                    "error": str(e),
                },
            )
            await interaction.followup.send(
                "❌ An unexpected error occurred while reprocessing the profile.",
                ephemeral=True,
            )

    @app_commands.command(
        name="bulk-reprocess-resumes",
        description=(
            "Find contacts missing country/timezone, skills/roles, or seniority and reprocess resumes"
        ),
    )
    @app_commands.describe(
        max_results="Max results to list (1-25)",
        offset="Skip this many matching contacts",
    )
    async def bulk_reprocess_resumes(
        self,
        interaction: discord.Interaction,
        max_results: int = 25,
        offset: int = 0,
    ) -> None:
        """List contacts missing key resume-derived fields for reprocessing."""
        try:
            await self._run_bulk_profile_reprocess_command(
                interaction=interaction,
                action_name="crm.bulk_reprocess_resumes",
                max_results=max_results,
                offset=offset,
                include_external_profile_sources=False,
            )
        except Exception as exc:
            logger.error("Unexpected error in bulk_reprocess_resumes: %s", exc)
            self._audit_command(
                interaction=interaction,
                action="crm.bulk_reprocess_resumes",
                result="error",
                metadata={
                    "error": str(exc),
                },
            )
            await interaction.followup.send(
                "An unexpected error occurred while loading bulk resume results.",
                ephemeral=True,
            )

    @app_commands.command(
        name="bulk-reprocess-profiles",
        description=(
            "Review contacts missing key fields for resume or profile-source reprocessing"
        ),
    )
    @app_commands.describe(
        max_results="Max results to list (1-25)",
        offset="Skip this many matching contacts",
    )
    async def bulk_reprocess_profiles(
        self,
        interaction: discord.Interaction,
        max_results: int = 25,
        offset: int = 0,
    ) -> None:
        """List contacts missing key profile fields with reprocessable inputs."""
        try:
            await self._run_bulk_profile_reprocess_command(
                interaction=interaction,
                action_name="crm.bulk_reprocess_profiles",
                max_results=max_results,
                offset=offset,
                include_external_profile_sources=True,
            )
        except Exception as exc:
            logger.error("Unexpected error in bulk_reprocess_profiles: %s", exc)
            self._audit_command(
                interaction=interaction,
                action="crm.bulk_reprocess_profiles",
                result="error",
                metadata={
                    "error": str(exc),
                },
            )
            await interaction.followup.send(
                "An unexpected error occurred while loading bulk profile results.",
                ephemeral=True,
            )


async def setup(bot: commands.Bot) -> None:
    """Add the CRM cog to the bot."""
    if (
        not (settings.espo_base_url or "").strip()
        or not (settings.espo_api_key or "").strip()
    ):
        logger.warning("CRM cog not loaded: missing ESPO_BASE_URL and/or ESPO_API_KEY")
        return
    cog = CRMCog(bot)
    await bot.add_cog(cog)
    # Slash commands will be synced automatically in bot.py
