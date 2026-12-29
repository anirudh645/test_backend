"""Safety, policy control, PII protection, tamper-evident audit, anomaly alerts, and data erasure."""

from .anomaly_monitor import AnomalyMonitor
from .audit_log import AuditLogService
from .data_export_erase import DataPrivacyManager
from .injection_guard import InjectionFinding, ScanResult, scan_untrusted_content
from .pii_vault import ReversiblePIIVault
from .policy_engine import DEFAULT_RULES, PolicyDecision, PolicyEngine

__all__ = [
    "AnomalyMonitor",
    "AuditLogService",
    "DEFAULT_RULES",
    "DataPrivacyManager",
    "InjectionFinding",
    "PolicyDecision",
    "PolicyEngine",
    "ReversiblePIIVault",
    "ScanResult",
    "SafetyError",
    "scan_untrusted_content",
]


class SafetyError(PermissionError):
    """Raised when the policy engine blocks an action."""
