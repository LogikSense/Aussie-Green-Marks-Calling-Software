"""Model registry.

Importing this package registers every table on ``Base.metadata``, which is what
Alembic autogenerate and the test fixtures rely on. Import order follows the
dependency graph so relationship resolution never needs a forward reference.
"""
from app.db.base import Base
from app.models.auth import ApiKey, PasswordResetToken, RefreshToken
from app.models.billing import Transaction, Wallet
from app.models.calling import Call, CallProcess, Campaign, CampaignLead
from app.models.crm import Customer, CustomerNote, Suppression
from app.models.enums import (
    AutomationAction,
    AutomationRunOutcome,
    Attestation,
    CallDirection,
    CallKind,
    CallOutcome,
    CallStatus,
    CampaignStatus,
    HealthStatus,
    LeadStatus,
    NumberAssignment,
    NumberInboundPolicy,
    NumberStatus,
    WebhookDeliveryStatus,
    WebhookEvent,
    Provider,
    ReputationEventType,
    Role,
    SupervisorMode,
    SupervisorSessionStatus,
    SuppressionReason,
    TenantStatus,
    TransactionStatus,
    TransactionType,
    TransferStatus,
    TransferType,
    UserDevice,
)
from app.models.telephony import (
    CallTransferLog,
    CarrierTrunk,
    NumberReputationEvent,
    PhoneNumber,
    Queue,
    SupervisorSession,
)
from app.models.tenancy import (
    AuditLog,
    AutomationRule,
    AutomationRun,
    Tenant,
    TenantSettings,
    User,
    WebhookDelivery,
)

__all__ = [
    "CallProcess",
    "Base",
    # tenancy
    "Tenant",
    "TenantSettings",
    "AutomationRule",
    "AutomationRun",
    "AutomationAction",
    "AutomationRunOutcome",
    "WebhookDelivery",
    "User",
    "AuditLog",
    # auth
    "RefreshToken",
    "PasswordResetToken",
    "ApiKey",
    # crm
    "Customer",
    "CustomerNote",
    "Suppression",
    # calling
    "Campaign",
    "CampaignLead",
    "Call",
    # telephony
    "CarrierTrunk",
    "PhoneNumber",
    "NumberReputationEvent",
    "Queue",
    "CallTransferLog",
    "SupervisorSession",
    # billing
    "Wallet",
    "Transaction",
    # enums
    "Attestation",
    "CallDirection",
    "CallKind",
    "CallOutcome",
    "CallStatus",
    "CampaignStatus",
    "HealthStatus",
    "LeadStatus",
    "NumberAssignment",
    "NumberInboundPolicy",
    "NumberStatus",
    "WebhookDeliveryStatus",
    "WebhookEvent",
    "Provider",
    "ReputationEventType",
    "Role",
    "SupervisorMode",
    "SupervisorSessionStatus",
    "SuppressionReason",
    "TenantStatus",
    "TransactionStatus",
    "TransactionType",
    "TransferStatus",
    "TransferType",
    "UserDevice",
]
