"""Evaluation dataset loaders and benchmark contracts for CodeSight-AI."""

from evals.loader import (
    DEFAULT_DATASET_DIR,
    GoldenDataset,
    GoldenKPICategory,
    GoldenLanguage,
    GoldenPRFixture,
    GoldenPRGroundTruth,
    GroundTruthDefect,
    GroundTruthManifest,
    LoadedGoldenPR,
    compute_baseline_tokens,
    load_golden_dataset,
    map_runtime_category,
    synthesize_unified_diff,
)

__all__ = [
    "DEFAULT_DATASET_DIR",
    "GoldenDataset",
    "GoldenKPICategory",
    "GoldenLanguage",
    "GoldenPRFixture",
    "GoldenPRGroundTruth",
    "GroundTruthDefect",
    "GroundTruthManifest",
    "LoadedGoldenPR",
    "compute_baseline_tokens",
    "load_golden_dataset",
    "map_runtime_category",
    "synthesize_unified_diff",
]
