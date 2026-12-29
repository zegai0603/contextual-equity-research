from enum import StrEnum


class EvidenceTier(StrEnum):
    PRIMARY = "tier_1_primary"
    REPUTABLE_NEWS = "tier_2_reputable_news"
    EXCLUDED_SOCIAL = "tier_3_excluded_social"


class SourceType(StrEnum):
    SEC = "sec"
    ISSUER_IR = "issuer_ir"
    NEWS = "news"
    MARKET_DATA = "market_data"
    MANUAL = "manual"


class EventArchetype(StrEnum):
    EARNINGS_GUIDANCE = "earnings_guidance"
    RESTRUCTURING = "restructuring"
    CAPITAL_ALLOCATION = "capital_allocation"
    FINANCING = "financing"
    CORPORATE_ACTION = "corporate_action"


class DetectorType(StrEnum):
    REVERSE_EXPECTATIONS = "reverse_expectations"
    CONTINGENT_ASSET = "contingent_asset"
    EARNINGS_GUIDANCE = "earnings_guidance"
    RESTRUCTURING = "restructuring"
    CAPITAL_ALLOCATION = "capital_allocation"
    FINANCING = "financing"
    CORPORATE_ACTION = "corporate_action"


# The retired event detectors (removed in cleanup wave 5). Their stored candidates stay readable
# and an open position entered through one stays managed, but none is prepared for a new entry
# or approved again.
EVENT_DETECTOR_TYPES = frozenset(
    {
        DetectorType.EARNINGS_GUIDANCE,
        DetectorType.RESTRUCTURING,
        DetectorType.CAPITAL_ALLOCATION,
        DetectorType.FINANCING,
        DetectorType.CORPORATE_ACTION,
    }
)


class OpportunityOrigin(StrEnum):
    MARKET_EVENT = "market_event"
    UNIVERSE_SCAN = "universe_scan"


class EvidenceRole(StrEnum):
    CORE = "core"
    CONFIRMATORY = "confirmatory"
    OPTIONAL = "optional"


class DetectorMaturity(StrEnum):
    EXPERIMENTAL = "experimental"
    MATURE = "mature"


class ApprovalMode(StrEnum):
    NORMAL = "normal"
    OVERRIDE = "override"
    POLICY = "policy"


class CandidateStatus(StrEnum):
    EXTRACTED = "extracted"
    SCORED = "scored"
    DAILY_QUEUE = "daily_queue"
    EVIDENCE_GATHERING = "evidence_gathering"
    VALUATION_READY = "valuation_ready"
    READY_FOR_REVIEW = "ready_for_review"
    APPROVED_TRADE_INTENT = "approved_trade_intent"
    REJECTED = "rejected"
    DEFERRED = "deferred"
    EXPIRED = "expired"


class CaseStatus(StrEnum):
    UNTESTED = "untested"
    EVIDENCE_GATHERING = "evidence_gathering"
    VALUATION_REQUIRED = "valuation_required"
    READY_FOR_HUMAN_JUDGMENT = "ready_for_human_judgment"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    WATCH = "watch"


class DecisionType(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"
    DEFER = "defer"


class ClaimKind(StrEnum):
    FACT = "fact"
    MANAGEMENT_CLAIM = "management_claim"
    GUIDANCE = "guidance"
    ESTIMATE = "estimate"


class ValidationSeverity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
