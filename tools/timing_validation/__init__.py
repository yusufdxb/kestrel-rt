"""External GPIO timing capture tools. Tested on synthetic captures only: no logic analyzer or
oscilloscope has been connected to the board yet (docs/EXTERNAL_TIMING_VALIDATION.md)."""

from .metrics import (
    AnomalyReport,
    DistributionStats,
    ExternalMetricsReport,
    Pulse,
    compute_external_metrics,
    extract_pulses,
)
from .parsers import (
    DigitalCapture,
    Edge,
    load_capture,
    parse_rigol_csv,
    parse_saleae_csv,
    parse_sigrok_csv,
)
from .reconcile import (
    InternalJobRecord,
    ReconciliationReport,
    ToleranceConfig,
    load_internal_jobs,
    reconcile_external_vs_internal,
)
from .synthetic_gen import SyntheticScenario, generate_synthetic_bundle

__all__ = [
    "AnomalyReport",
    "DigitalCapture",
    "DistributionStats",
    "Edge",
    "ExternalMetricsReport",
    "InternalJobRecord",
    "Pulse",
    "ReconciliationReport",
    "SyntheticScenario",
    "ToleranceConfig",
    "compute_external_metrics",
    "extract_pulses",
    "generate_synthetic_bundle",
    "load_capture",
    "load_internal_jobs",
    "parse_rigol_csv",
    "parse_saleae_csv",
    "parse_sigrok_csv",
    "reconcile_external_vs_internal",
]
