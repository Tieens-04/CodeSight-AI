# ADR-004: Zero-`422` Diff Coordinate Guard & RAM `tree-sitter` Suggestion Validator

## Status

Accepted — 2026-12-04

## Context

GitHub's Pull Request Review API rejects the entire review batch with **`HTTP 422 Unprocessable Entity`** if even a single inline comment references a line outside a diff hunk, uses `start_line` on a single-line comment, or spans across two separate hunks. Additionally, LLM-generated ```` ```suggestion ```` blocks frequently contain syntax errors, broken indentation, or truncated scopes that break the developer's build when one-click applied.

## Considered Alternatives

1. **Trust LLM-emitted line numbers and publish directly to GitHub:**
   - *Rejected*: Causes frequent `HTTP 422` failures on large or multi-hunk diffs, silently dropping all review feedback.
2. **Skip inline suggestions and post prose-only comments:**
   - *Rejected*: Eliminates one-click actionable fixes that accelerate PR remediation.
3. **Deterministic `RIGHT`-side hunk coordinate mapper + full-buffer RAM `tree-sitter` splice validator:**
   - *Chosen*: Guarantees zero `HTTP 422` payloads and 100% syntactically valid inline suggestions.

## Decision & Implementation Pointers

Every candidate finding passes through two deterministic gates before touching the GitHub API (`src/codesight/diff/hunk_mapper.py`, `src/codesight/vcs/github_publisher.py`, `src/codesight/ast_engine/suggestion_validator.py`):

```mermaid
flowchart LR
    Draft["LLM Finding + Optional Suggestion"] --> Coords{"Line(s) in same RIGHT hunk? (hunk_mapper.py)"}
    Coords -->|"No / Deleted file"| Summary["Downgrade to PR Summary (github_publisher.py)"]
    Coords -->|"Yes"| Splice["Splice into Full RAM Buffer (suggestion_validator.py)"]
    Splice --> Parse{"tree-sitter has_error == False & py ast.parse ok?"}
    Parse -->|"No"| Strip["Strip Fence, Preserve Prose Explanation"]
    Parse -->|"Yes"| Inline["Publish Safe Inline Review Comment"]
```

- **Hunk Coordinate Guard (`src/codesight/diff/hunk_mapper.py`, `src/codesight/vcs/github_publisher.py`)**:
  - `DiffHunkMapper.map_hunks` formats unified diffs with explicit `L<num> |` prefixes, handles `\ No newline at end of file` without advancing line counters, and tracks `valid_commentable_lines` + `right_line_to_hunk`.
  - `partition_review_comments` omits `start_line`/`start_side` when `start_line == line`, and downgrades `file_not_in_diff`, `deleted_file`, `line_outside_hunk`, or `cross_hunk_range` findings into the PR Summary (`OUT_OF_HUNK_HEADING`) instead of emitting an invalid payload.
- **Full-Buffer RAM Splice & AST Validation (`src/codesight/ast_engine/suggestion_validator.py`)**:
  - `splice_source_lines` injects `replacement_code` over `[start_line, end_line]` in the full `after_source` buffer while preserving original EOLs.
  - `TreeSitterSuggestionValidator.validate_suggestion` parses the spliced buffer with `tree-sitter` (`not tree.root_node.has_error`) plus `_has_python_syntax_or_indent_error` (`ast.parse`) for Python, stripping unsafe suggestion fences in `sanitize_markdown_comment` while preserving explanatory prose.

## Consequences & Quantitative Evidence

- **Measured KPI (`evals/results/latest_benchmark.json`)**: **`100.00%` (`17/17`)** suggestion syntax pass rate (`== 100.00%` release gate PASS). In CI, `validate_diff_and_payload.py --self-test` verifies the reference validator script, while runtime `DiffHunkMapper`, `partition_review_comments`, and `TreeSitterSuggestionValidator` in `src/codesight/` are verified by unit and integration tests in `pytest-and-coverage`.
- **Trade-off**: Suggestions targeting files where `after_source` is unavailable in RAM are conservatively stripped (`missing_after_source`), prioritizing build safety over unverified autofixes.
