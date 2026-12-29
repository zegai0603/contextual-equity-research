from quant_research.domain.enums import CandidateStatus

POLICY_REVIEWER = "contextual-autonomous-policy"
PREPARATION_STATUSES = {
    CandidateStatus.DAILY_QUEUE,
    CandidateStatus.EVIDENCE_GATHERING,
    CandidateStatus.VALUATION_READY,
    CandidateStatus.READY_FOR_REVIEW,
}
PREPARATION_CATEGORY_ELIGIBILITY = "financial_eligibility"
PREPARATION_CATEGORY_TECHNICAL = "technical_failure"
