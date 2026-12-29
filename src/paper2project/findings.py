"""Optional, scoped hypotheses for analyses with several distinct application targets."""
from .store import digest, dumps, identifier

PROPOSALS = ("candidate", "not_applicable", "already_implemented", "needs_evidence")


def test_binding(experiment):
    return {"experiment_id": experiment["id"], "plan_hash": experiment["plan"],
            "source_tree": experiment["source_tree"], "input_tree": experiment["input_tree"]}


def evidence_key(job_id, project, analysis, finding_id, bindings, author):
    tests = sorted(bindings, key=lambda binding: binding["experiment_id"])
    return digest(dumps([job_id, project["id"], project["snapshot"], analysis, finding_id, tests, author]).encode())


def quote_matches(lines, start, end, quote):
    return (type(start) is int and type(end) is int and 1 <= start <= end <= len(lines)
            and isinstance(quote, str) and len(quote) <= 2000 and 8 <= len(quote.strip()) <= 2000
            and not quote.startswith("\n") and not quote.endswith("\n")
            and end - start < 12
            and quote.count("\n") == end - start and quote in "\n".join(lines[start - 1:end]))


def _artifact_ref(ref, assets):
    if not isinstance(ref, dict) or not isinstance(ref.get("name"), str):
        raise ValueError("An artifact reference needs a name and SHA-256")
    asset = assets.get(ref["name"])
    if asset is None or ref.get("sha256") != asset["sha256"]:
        raise ValueError("Finding artifact must match an attachment in this project's frozen snapshot")
    return {k: ref.get(k) for k in ("name", "sha256", "start", "end", "quote")}


def _check_artifacts(refs, blob):
    grouped = {}
    for ref in refs:
        grouped.setdefault(ref["sha256"], []).append(ref)
    for key, anchors in grouped.items():
        try:
            lines = blob(key).decode("utf-8-sig").splitlines()
        except UnicodeDecodeError as exc:
            raise ValueError("Finding artifact must be UTF-8 text") from exc
        for ref in anchors:
            if not quote_matches(lines, ref["start"], ref["end"], ref["quote"]):
                raise ValueError("Finding artifact needs an exact quote and its precise line range")


def artifact_anchor(ref, assets, blob):
    anchor = _artifact_ref(ref, assets)
    _check_artifacts([anchor], blob)
    return anchor


def normalize_findings(rows, assets, blob, research_citation):
    """Validate source and project anchors. All findings still await semantic judgment."""
    if not isinstance(rows, list) or not 1 <= len(rows) <= 25:
        raise ValueError("findings must contain 1..25 scoped hypotheses")
    seen, normalized = set(), []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("A finding must be an object")
        fid = identifier(row.get("id"))
        if fid in seen:
            raise ValueError("Finding ids must be unique within a project")
        seen.add(fid)
        body = {}
        for field in ("target", "claim", "premise", "falsifier"):
            value = row.get(field)
            if not isinstance(value, str) or not 1 <= len(value.strip()) <= 2000:
                raise ValueError(f"Finding {fid} needs non-empty {field}")
            body[field] = value.strip()
        proposed = row.get("proposed")
        if proposed not in PROPOSALS:
            raise ValueError("Finding proposed must be candidate, not_applicable, already_implemented or needs_evidence")
        citations = row.get("research_citations")
        if not isinstance(citations, list) or not 1 <= len(citations) <= 5:
            raise ValueError("A finding needs 1..5 research citations")
        for citation in citations:
            if research_citation(citation)["owner_kind"] != "research":
                raise ValueError("Finding research_citations must cite the research snapshot")
        citations = [{k: c[k] for k in ("document_id", "start", "end", "quote")} for c in citations]
        refs = row.get("project_artifacts", [])
        if not isinstance(refs, list) or len(refs) > 5:
            raise ValueError("Finding project_artifacts must contain at most five references")
        bound = [_artifact_ref(ref, assets) for ref in refs]
        missing = row.get("missing_evidence", [])
        if not isinstance(missing, list) or len(missing) > 10 or not all(
                isinstance(x, str) and 1 <= len(x.strip()) <= 2000 for x in missing):
            raise ValueError("Finding missing_evidence must contain up to ten non-empty strings")
        if (not bound or proposed == "needs_evidence") and not missing:
            raise ValueError("Describe the missing evidence for a deferred or description-only finding")
        normalized.append({"id": fid, **body, "proposed": proposed, "research_citations": citations,
                           "project_artifacts": bound, "missing_evidence": missing})
    _check_artifacts((ref for row in normalized for ref in row["project_artifacts"]), blob)
    return normalized


def contradicted(review):
    def observed(item):
        return (bool(item.get("unresolved_contradiction"))
                or (item.get("premise") == "contradicted" and bool(item.get("second_observation"))))

    return observed(review) or any(observed(item) for item in review.get("test_reviews", {}).values())


def supported_tests(row, review):
    if not (review and row["project_artifacts"]) or contradicted(review):
        return set()
    return {
        eid for eid, item in review.get("test_reviews", {}).items()
        if item.get("test_link") == "relevant"
        and item.get("second_observation")
        and item.get("premise") == "supported"
    }


def finding_status(row, review=None, expected_experiments=None):
    if review and row["project_artifacts"]:
        if contradicted(review):
            return "REVIEWED_PREMISE_CONTRADICTED"
        if supported_tests(row, review):
            return "REVIEWED_APPLICABILITY_SUPPORTED"
        test_reviews = review.get("test_reviews", {})
        expected_ids = set(expected_experiments) if expected_experiments is not None else set(test_reviews)
        if (expected_ids and expected_ids.issubset(test_reviews)
                and all(test_reviews[eid].get("test_link") == "irrelevant"
                        and test_reviews[eid].get("second_observation")
                        for eid in expected_ids)):
            return "REVIEWED_TEST_LINK_REJECTED"
        if review.get("second_observation") and review.get("premise") == "supported":
            return "REVIEWED_PREMISE_SUPPORTED"
    if row["proposed"] == "needs_evidence" or not row["project_artifacts"]:
        return "NEEDS_EVIDENCE"
    return "PENDING_SEMANTIC_REVIEW"
