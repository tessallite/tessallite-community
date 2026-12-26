"""Compatibility import for the shared native parser code."""
import sys

from shared.semantic import ts_mdx_parser

sys.modules[__name__] = ts_mdx_parser
