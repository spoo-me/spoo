"""
Service dependency providers.

Each function is a thin lookup that returns the singleton service instance
built during application startup in the lifespan (app.py).  No per-request
object construction — services are stateless and shared across requests.
"""

from __future__ import annotations

from typing import Annotated

from bson import ObjectId
from fastapi import Depends, Request

from app.errors import NotConfiguredError, NotFoundError
from app.repositories.app_grant_repository import AppGrantRepository
from app.repositories.user_repository import UserRepository
from app.schemas.models.user import UserDoc
from app.services.account_deletion_service import AccountDeletionService
from app.services.api_key_service import ApiKeyService
from app.services.auth.credentials import CredentialService
from app.services.auth.device import DeviceAuthService
from app.services.auth.password import PasswordService
from app.services.auth.verification import EmailVerificationService
from app.services.billing.service import BillingService
from app.services.bulk_url_service import BulkUrlService
from app.services.click import ClickService
from app.services.click.history import ClickHistoryService
from app.services.click.live_stream import LiveClickStream
from app.services.click.sinks import ClickEventSink
from app.services.contact_service import ContactService
from app.services.custom_domain_service import CustomDomainService
from app.services.domain_intel_service import DomainIntelService
from app.services.export.service import ExportService
from app.services.feature_flag_service import FeatureFlagService
from app.services.oauth_service import OAuthService
from app.services.page_layout_service import PageLayoutService
from app.services.profile_picture_service import ProfilePictureService
from app.services.public_preview_service import PublicPreviewService
from app.services.public_stats_service import PublicStatsService
from app.services.qr_logo_service import QrLogoService
from app.services.report_intake_service import ReportIntakeService
from app.services.safety.policy import UrlPolicyService
from app.services.stats_service import StatsService
from app.services.tag_service import TagService
from app.services.url_expand_service import UrlExpandService
from app.services.url_service import UrlService
from app.services.webhooks.service import WebhookService


def get_billing_service(request: Request) -> BillingService:
    return request.app.state.billing_service


def get_url_service(request: Request) -> UrlService:
    return request.app.state.url_service


def get_url_policy(request: Request) -> UrlPolicyService:
    return request.app.state.url_policy


def get_tag_service(request: Request) -> TagService:
    return request.app.state.tag_service


def get_bulk_url_service(request: Request) -> BulkUrlService:
    return request.app.state.bulk_url_service


def get_stats_service(request: Request) -> StatsService:
    return request.app.state.stats_service


def get_public_stats_service(request: Request) -> PublicStatsService:
    return request.app.state.public_stats_service


def get_export_service(request: Request) -> ExportService:
    return request.app.state.export_service


def get_api_key_service(request: Request) -> ApiKeyService:
    return request.app.state.api_key_service


def get_page_layout_service(request: Request) -> PageLayoutService:
    return request.app.state.page_layout_service


def get_credential_service(request: Request) -> CredentialService:
    return request.app.state.credential_service


def get_verification_service(request: Request) -> EmailVerificationService:
    return request.app.state.verification_service


def get_password_service(request: Request) -> PasswordService:
    return request.app.state.password_service


def get_device_auth_service(request: Request) -> DeviceAuthService:
    return request.app.state.device_auth_service


def get_user_repo(request: Request) -> UserRepository:
    return request.app.state.user_repo


def get_account_deletion_service(request: Request) -> AccountDeletionService:
    return request.app.state.account_deletion_service


async def fetch_user_profile(user_repo: UserRepository, user_id: ObjectId) -> UserDoc:
    """Fetch a user by ID or raise NotFoundError.

    Thin helper used by route handlers that need a user profile
    without depending on a full auth service.
    """
    user = await user_repo.find_by_id(user_id)
    if not user:
        raise NotFoundError("user not found")
    return user


def get_oauth_service(request: Request) -> OAuthService:
    return request.app.state.oauth_service


def get_profile_picture_service(request: Request) -> ProfilePictureService:
    return request.app.state.profile_picture_service


def get_qr_logo_service(request: Request) -> QrLogoService:
    return request.app.state.qr_logo_service


def get_contact_service(request: Request) -> ContactService:
    return request.app.state.contact_service


def get_click_service(request: Request) -> ClickService:
    return request.app.state.click_service


def get_click_sink(request: Request) -> ClickEventSink:
    return request.app.state.click_sink


def get_click_history_service(request: Request) -> ClickHistoryService:
    return request.app.state.click_history_service


def get_live_click_stream(request: Request) -> LiveClickStream:
    stream = request.app.state.live_click_stream
    if stream is None:
        raise NotConfiguredError("The live click stream needs REDIS_URI")
    return stream


def get_app_grant_repo(request: Request) -> AppGrantRepository:
    return request.app.state.app_grant_repo


def get_feature_flag_service(request: Request) -> FeatureFlagService:
    return request.app.state.feature_flag_service


def get_custom_domain_service(request: Request) -> CustomDomainService:
    return request.app.state.custom_domain_service


def get_public_preview_service(request: Request) -> PublicPreviewService:
    return request.app.state.public_preview_service


def get_url_expand_service(request: Request) -> UrlExpandService:
    return request.app.state.url_expand_service


def get_domain_intel_service(request: Request) -> DomainIntelService:
    return request.app.state.domain_intel_service


def get_report_intake_service(request: Request) -> ReportIntakeService:
    return request.app.state.report_intake_service


def get_webhook_service(request: Request) -> WebhookService:
    return request.app.state.webhook_service


# ── Annotated type aliases — Depends shortcuts for route signatures ──────────

UrlSvc = Annotated[UrlService, Depends(get_url_service)]
BillingSvc = Annotated[BillingService, Depends(get_billing_service)]
UrlPolicy = Annotated[UrlPolicyService, Depends(get_url_policy)]
BulkUrlSvc = Annotated[BulkUrlService, Depends(get_bulk_url_service)]
TagSvc = Annotated[TagService, Depends(get_tag_service)]
StatsSvc = Annotated[StatsService, Depends(get_stats_service)]
PublicStatsSvc = Annotated[PublicStatsService, Depends(get_public_stats_service)]
ExportSvc = Annotated[ExportService, Depends(get_export_service)]
ApiKeySvc = Annotated[ApiKeyService, Depends(get_api_key_service)]
PageLayoutSvc = Annotated[PageLayoutService, Depends(get_page_layout_service)]
CredentialSvc = Annotated[CredentialService, Depends(get_credential_service)]
VerificationSvc = Annotated[EmailVerificationService, Depends(get_verification_service)]
PasswordSvc = Annotated[PasswordService, Depends(get_password_service)]
DeviceAuthSvc = Annotated[DeviceAuthService, Depends(get_device_auth_service)]
UserRepo = Annotated[UserRepository, Depends(get_user_repo)]
AccountDeletionSvc = Annotated[
    AccountDeletionService, Depends(get_account_deletion_service)
]
OAuthSvc = Annotated[OAuthService, Depends(get_oauth_service)]
QrLogoSvc = Annotated[QrLogoService, Depends(get_qr_logo_service)]
ProfilePictureSvc = Annotated[
    ProfilePictureService, Depends(get_profile_picture_service)
]
ContactSvc = Annotated[ContactService, Depends(get_contact_service)]
ClickSvc = Annotated[ClickService, Depends(get_click_service)]
ClickSink = Annotated[ClickEventSink, Depends(get_click_sink)]
ClickHistorySvc = Annotated[ClickHistoryService, Depends(get_click_history_service)]
LiveClickStreamSvc = Annotated[LiveClickStream, Depends(get_live_click_stream)]
AppGrantRepo = Annotated[AppGrantRepository, Depends(get_app_grant_repo)]
FeatureFlagSvc = Annotated[FeatureFlagService, Depends(get_feature_flag_service)]
CustomDomainSvc = Annotated[CustomDomainService, Depends(get_custom_domain_service)]
PublicPreviewSvc = Annotated[PublicPreviewService, Depends(get_public_preview_service)]
UrlExpandSvc = Annotated[UrlExpandService, Depends(get_url_expand_service)]
DomainIntelSvc = Annotated[DomainIntelService, Depends(get_domain_intel_service)]
ReportIntakeSvc = Annotated[ReportIntakeService, Depends(get_report_intake_service)]
WebhookSvc = Annotated[WebhookService, Depends(get_webhook_service)]
