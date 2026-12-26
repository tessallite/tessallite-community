"""Compatibility import for the shared native parser code."""
import sys

from shared.semantic import tree_sitter_artifacts

sys.modules[__name__] = tree_sitter_artifacts
