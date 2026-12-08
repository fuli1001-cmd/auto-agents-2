"""The research stage publishes a complete replacement, not file changes."""
from urllib.parse import urldefrag

from .errors import InvalidStructuredResponse, ResearchURLRejected


RESEARCH_SOURCE_URL_ERROR = "Invalid external research source URLs."
RESEARCH_SOURCE_RULE = (
    "sources[].url is reserved for external HTTP(S) documents that the controller can collect. "
    "Cite project requirements and other local inputs in the report, outside the sources list."
)

RESEARCH_PUBLICATION_RULE = (
    "Research publication is a complete replacement: only document is written to "
    "docs/aa2/provider_research.md, and the current sources set is retained for downstream stages. "
    "The document and source set must be independently consumable and cover the complete research scope, "
    "including still-valid information when correcting earlier claims. files must be empty: no companion "
    "file is applied. Previous proposals and reviews are correction references, not automatically inherited "
    "publication or approval. Do not silently retain rejected claims, merge sources by count, or approve an "
    "incremental note on the assumption that previous content or unapplied files will be published."
)

RESEARCH_WORKSPACE_RULE = (
    "Read the complete sealed report identified by document_refs at docs/aa2/provider_research.md "
    "together with the full current sources and controller-retrieved documents. This actual report is "
    "the complete replacement; still-valid claims, versions and necessary facts must remain covered. "
    "The author returns metadata only. Prior reports and rejected reviews remain correction evidence, "
    "without implicit inheritance or approval. Successful retrieval alone does not validate a claim."
)


def research_publication_rule(protocol=None):
    return RESEARCH_WORKSPACE_RULE if protocol == "workspace-files-v1" else RESEARCH_PUBLICATION_RULE


def research_output_contract(protocol=None):
    if protocol == "workspace-files-v1":
        return {"version": 2, "protocol": protocol, "publication_path": "docs/aa2/provider_research.md",
                "mode": "complete_replacement", "complete_fields": ["sources"],
                "report": "Edit the complete actual report at publication_path; return metadata only.",
                "previous": "historical_reference_only"}
    return {"version": 1, "publication_path": "docs/aa2/provider_research.md",
            "mode": "complete_replacement", "complete_fields": ["document", "sources"],
            "files": "must_be_empty", "previous": "historical_reference_only"}


def research_source_url_error(document) -> str | None:
    """Name fields without copying potentially credential-bearing URL values."""
    from .research_destinations import parse_document_url

    invalid = []
    for index, source in enumerate(document.get("sources", [])):
        try:
            parse_document_url(urldefrag(source["url"])[0])
        except (ResearchURLRejected, ValueError):
            invalid.append(f"sources[{index}].url")
    if invalid:
        return (RESEARCH_SOURCE_URL_ERROR + " " + ", ".join(invalid)
                + " must use unambiguous absolute HTTP(S) document URLs without "
                "credentials or path traversal. Cite project inputs in the report and return the complete external source set.")
    return None


def validate_research_output(document):
    if document.get("output_protocol") == "workspace-files-v1":
        if {"document", "files", "changes", "old_text", "content"} & document.keys():
            raise InvalidStructuredResponse("Direct research metadata cannot transport report or file bodies")
        refs = document.get("document_refs", [])
        if not refs and document.get("questions"):
            return  # A genuine question is not report publication or acceptance.
        if len(refs) != 1 or refs[0].get("path") != "docs/aa2/provider_research.md":
            raise InvalidStructuredResponse("Direct research requires its single complete sealed report reference")
        return
    if document.get("files"):
        raise InvalidStructuredResponse(
            "provider_research.files cannot be published by this stage. Preserve the proposal and return "
            "the complete standalone report in document with its complete sources set and files=[]. "
            "Use prior material as correction evidence, not an implicit inherited publication.")
