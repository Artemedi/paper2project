# Paper2Project 1.0.2

This version adds finding-scoped review, frozen reference attestation, explicit
run recovery, portable evidence indexing and exact threshold comparisons. ZIP
exports are published atomically. Review bindings now include the job and
snapshots. Existing unbound reviews and legacy runs remain available for audit
and may require renewed review or execution. See the product guide for details.

PDF extraction now runs in a separate Linux process with address-space, CPU,
wall-clock and output limits. Extraction still does not establish visual review.
Source and input snapshots are checked again before candidate execution; a change
blocks candidate while retaining the completed baseline evidence.

Default exports replace source quotations with document identifiers, line ranges
and hashes in both JSON and Markdown. Use `--include-memory` only when sharing
the underlying text is appropriate. Review free-form claims and notes separately.

Experiment plans, frozen references and measured results reject duplicate JSON
keys. The app rechecks citations against the selected snapshots and refuses empty
source trees. It also distinguishes a historical score from a current verdict
when the image or an older result cannot be verified. See the product guide for
the version 2 to version 3 evidence checks and how to repeat an experiment.

Imports retain redirect provenance without URL parameters. Standalone analysis
rejects unfinished model responses and echoed credentials. The optional
`analyze --structured-output` flag requests a strict schema on compatible endpoints.
The default JSON mode is unchanged. Source builds require setuptools 77.0.3 or later.
Scripts using shortened options on `analyze`, `review`, `export` or `serve` must now
use their full names, including `--yes-send` and `--include-memory`.
