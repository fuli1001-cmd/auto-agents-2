"""Production-route integration with inert offline native-shaped streams only."""
import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from test_ordinary_managed_launch import writer  # noqa: F401
from test_ordinary_provider_ticket import make_spec, product, source  # noqa: F401

from auto_agents_2 import ordinary_dispatch as dispatch, ordinary_managed_launch as launch, ordinary_native_runtime as native
from auto_agents_2.authoring import author_context
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import IntakeMetadata
from auto_agents_2.provider_admission import SharedProviderUnqualified
from auto_agents_2.provider_failure import NativeProtocolIncompatible
from auto_agents_2.util import digest, write_json


_FIXTURE_SESSION = "1e04a987-9d56-4e40-abc0-0a529ef8913e"
_RESEARCH_RESPONSE = (b'<meta charset="iso-8859-1">\r\n<!-- raw-only \xff marker -->\r\n'
                      b"<p>Verified fixture reference for the retained README</p>\r\n")
_INERT_PROCESS = r"""
import json, pathlib, sys
kind, response, output, case, session = sys.argv[1:]
result = json.loads(response)
payload = sys.stdin.buffer.read().decode()
if "context" not in globals() and "<context>\n" in payload:
    context = json.loads(payload.split("<context>\n", 1)[1].split("\n</context>", 1)[0])
if "context" not in globals() and kind != "codex" and payload:
    prompt = json.loads(payload)["message"]["content"]
    if "<context>\n" in prompt:
        context = json.loads(prompt.split("<context>\n", 1)[1].split("\n</context>", 1)[0])
if "controller_answer_positions" in globals().get("context", {}):
    from response_fields_fixtures import native_answers
    schema = json.loads(pathlib.Path(provider[provider.index(schema_arg)+1]).read_text())
    basis = context.get("controller_review_basis", {})
    sources = basis.get("sources", {})
    if numbered := basis.get("intake_contract", {}).get("resolution_sources"):
        sources = {k: {"text": "\n".join(line.split("\t", 1)[1] for line in
                   pathlib.Path(ref["artifact"]["location"]).read_text().split("\n"))} for k, ref in numbered.items()}
    result = native_answers(result, context["controller_answer_positions"], schema,
        criteria=basis.get("criteria", []), sources=sources)
    if case == "authority-completion-slots-negative" and context.get("authority_completion"):
        refs = schema["$defs"]["Answer_prior_findings"]["properties"]["evidence_refs"]
        if "enum" not in refs["items"]:
            result["dispositions"]["f1"]["evidence_refs"] = ["e1", "e2"]
        else:
            task = context["authority_completion"]
            assert task["pending_criterion_ids"] == []
            assert list(task["disposition_feedback"].values()) == ["invalid_disposition_evidence"]
    if case in {"authority-completion-lines-negative", "authority-completion-legacy-negative",
                "authority-completion-slots-negative"} and not context.get("authority_completion"):
        findings = [f for row in result["authority"]["coverage"].values() if row for f in row["findings"]]
        findings[0]["proof"]["source_lines"] = {"first": 999999, "last": 999999}
    response = json.dumps(result)
if kind == "codex":
    pathlib.Path(output).write_text(response if case != "bad-native" else '{"summary":"different response"}')
    if case == "fixture-reconnect":
        print(json.dumps({"type":"error","message":"Retrying model service after reconnect"}))
    elif case == "fixture-refusal":
        print(json.dumps({"type":"error","error":{"code":"PERMISSION_DENIED","message":"fixture permission denial"}}))
    for frame in ({"type":"thread.started","thread_id":session}, {"type":"turn.started"},
                  {"type":"item.completed","item":{"type":"agent_message","text":response}},
                  {"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}):
        print(json.dumps(frame))
else:
    # A valid Codex-style file must never rescue a non-native AGY result.
    if case == "bad-native":
        pathlib.Path(output).write_text(response)
    payload={"conversation_id":session,"status":"SUCCESS","usage":{"input_tokens":1,"output_tokens":1}}
    payload.update({"response":response} if case == "bad-native" else {"structured_output":result})
    for frame in ({"event":"init","conversation_id":session},{"event":"result","result":payload}):
        print(json.dumps(frame))
"""


_WORKFLOW_RESPONSE = r"""
import hashlib, json, pathlib, sys
from authority_review_fixtures import authority_review
from auto_agents_2.decisions import DecisionResult
from auto_agents_2.models import DocumentMetadata, IntakeMetadata, SourceEvidence
from auto_agents_2.research_acquisition import ResearchRecoveryMetadata
from auto_agents_2.review_authority import TechnicalChoice
workspace = pathlib.Path(argv[argv.index("--chdir") + 1])
case = sys.argv[4]
design_format = case.startswith("design-format")
design = case == "design-replan" or design_format
prompt = sys.stdin.read()
if "-C" not in provider:
    prompt = json.loads(prompt)["message"]["content"]
context = json.loads(prompt.split("<context>\n", 1)[1].split("\n</context>", 1)[0])
first_review = pathlib.Path(__file__).with_name("inert-first-coverage-review")
bad_method = "Research requires an invented implementation method."
research_lineage = case.startswith("research-lineage")
mixed_history = case == "research-lineage-mixed"
html_recheck = case == "research-lineage-html"
acquisition_format = case == "research-lineage-format-acquisition" or html_recheck
revised_method = ("Research now requires a different invented implementation method." if mixed_history
                  else "Any suitable implementation method can satisfy the requirement.")
if case == "allocation-completion" and context.get("scope_allocation"):
    supplement = context.get("allocation_completion")
    pending = supplement["pending_requirement_ids"] if supplement else ["R1"]
    cid = pending[0]
    if context["scope_allocation"] == "propose":
        result = {"clauses": [dict(key="preserve", requirement_id=cid, acceptance_index=0,
            behavior="Preserve behavior", source_ref="input", quote=context["sources"]["input"],
            owner="develop", due="verify", evidence="source")]}
    else:
        result = dict(proposal_hash=context["proposal_hash"], reviewed_requirements=[cid], complete=True,
            explicit_timing_preserved=True, evidence_sufficient=True, reason="Matches the accepted source.")
elif case.startswith("authority-completion"):
    body = authority_review(context, approved=not case.endswith("-negative"))
    if context.get("review_kind") == "plan_patch":
        from evidence_test_fixtures import evidence_review
        full_plan = context["plan"]["full_plan"]["artifact"]
        body = evidence_review({**context, "plan": json.loads(pathlib.Path(full_plan["location"]).read_text())}, body)
    body = body.model_dump(mode="json")
    preview = context.get("review_kind") == "preview_contract"
    if supplement := context.get("authority_completion"):
        pending = supplement["pending_criterion_ids"]
        if case in {"authority-completion-lines-negative", "authority-completion-legacy-negative"}:
            assert len(pending) == 1 and supplement["corrections"][pending[0]]["invalid_selections"]
        if case == "authority-completion-revision":
            assert pending == [] and supplement["revision_feedback"]["missing_field"] == "authority.revision_dispositions"
        assert not set(pending).intersection(supplement["retained_items"])
        body["authority"]["coverage"] = [r for r in body["authority"]["coverage"] if r["criterion_id"] in pending][:1]
        if case == "authority-completion-empty":
            body["authority"]["coverage"] = []
        if preview:
            source_hash, index = supplement["pending_actions"][0]
            result = {"response": {"review": body, "mappings": [dict(source_preview_hash=source_hash,
                previous_index=index, current_indexes=[index], reason="Original action and assertion are preserved")]}}
        else:
            result = {"response": body}
            if case == "authority-completion-source-retry":
                if supplement["section"]["scope"] == "source":
                    if "submitted_source_order" not in context["controller_answer_positions"]:
                        # Version 5 let a background-only answer name an acceptance row.
                        body["authority"]["coverage"][0]["checks"][0]["kind"] = "context"
                        body["authority"]["requirements_preserved"] = False
                    else:
                        assert list(supplement["corrections"]) == pending
                        assert supplement["corrections"][pending[0]]["code"] == "unbound_behavior_classification"
                if prior := supplement.get("prior_findings"):
                    result["dispositions"] = [dict(finding_hash=k, criterion_id="", evidence_refs=["candidate"],
                        reason="The fixture candidate explicitly retains the previously disputed behavior.") for k in prior]
            if case.endswith("-negative"):
                blocker = body["authority"]["findings"][0]["criterion_id"]
                if not any(r["criterion_id"] == blocker for r in body["authority"]["coverage"]):
                    body["findings"], body["authority"]["findings"] = [], []
                if prior := supplement.get("prior_findings"):
                    result["dispositions"] = [dict(finding_hash=k, criterion_id=blocker, evidence_refs=["candidate"],
                        reason="The retained candidate still violates this criterion.") for k in prior]
    elif "intake_contract" in context["controller_review_basis"]:
        assert "intake_plan" not in context["controller_review_basis"]
        result = body
    elif case in {"authority-completion-lines-negative", "authority-completion-legacy-negative", "authority-completion-slots-negative",
                  "authority-completion-reuse", "authority-completion-reuse-negative"}:
        if case == "authority-completion-legacy-negative":
            print("Example diagnostic", file=sys.stderr, flush=True)
        result = body
    elif case == "authority-completion-revision":
        if "-C" in provider:
            print("Reading prompt from stdin...", file=sys.stderr)
        body["authority"].pop("revision_dispositions")
        result = body
    elif preview:
        result = {"review": body, "mappings": []}
    else:
        body["authority"]["coverage"] = []
        result = body
elif correction_fields := context.get("workspace_metadata_correction"):
    assert str(workspace) in [argv[i + 2] for i, opt in enumerate(argv[:-2]) if opt == "--ro-bind"]
    assert str(workspace) not in [argv[i + 2] for i, opt in enumerate(argv[:-2]) if opt == "--bind"]
    if case == "metadata-multifield" and "summary" in correction_fields["pending_fields"]:
        assert set(correction_fields["pending_fields"]) == {"summary", "acceptance_schedule"}
        result = {"summary": "Metadata retained across both rounds"}
    elif correction_fields["pending_fields"] == ["repair_account"]:
        result = {"repair_account": dict(basis_hash=context["workspace_authoring"]["repair_basis"],
            trigger=bad_method, cause_and_evidence="Earlier report introduced a method without a source.",
            affected_scope="Research", change=revised_method, original_case=bad_method, related_case="Other methods",
            counterexample="An unsupported mandatory method", expected_observation=revised_method)}
    else:
        assert correction_fields["pending_fields"] == ["acceptance_schedule"]
        result = {"acceptance_schedule": [dict(key="preserve-readme", requirement_id="R1", acceptance_index=0,
        behavior="The fixture README remains present", source_ref="input", quote=context["raw_requirements"],
        owner="develop", due="verify", evidence="source")]}
elif case.startswith("plan-response-"):
    from evidence_test_fixtures import evidence_review

    assert str(workspace) in [argv[i + 2] for i, arg in enumerate(argv[:-2]) if arg == "--ro-bind"]
    assert str(workspace) not in [argv[i + 2] for i, arg in enumerate(argv[:-2]) if arg == "--bind"]
    if completion := context.get("plan_review_completion"):
        basis = context["controller_review_basis"]
        assert "findings maps every top-level finding" not in prompt
        pending = completion["pending_criterion_ids"]
        retained = [row["criterion_id"] for row in completion["retained_criteria"]]
        assert set(pending).isdisjoint(retained)
        assert set(pending) | set(retained) == set(basis["response_contract"]["criterion_ids"])
        first_revision = (workspace / "docs/aa2/plan.md").read_text() == "# Fixture plan"
        reject = case.endswith("-progress") or first_revision and case.endswith("-invalid-twice")
        base = authority_review(context, approved=not reject)
        verdict = evidence_review(context, base).model_dump(mode="json")
        verdict["evidence_assessment"]["candidate_hash"] = context["evidence_candidate_hash"]
        proof = verdict.pop("authority")
        rows = {row["criterion_id"]: {**row, "findings": []} for row in proof["coverage"]}
        for entry in proof["findings"]:
            index, cid = entry["finding_index"], entry["criterion_id"]
            evidence = {k: v for k, v in entry.items() if k not in {"finding_index", "criterion_id"}}
            rows[cid]["findings"].append({**verdict["findings"][index], "proof": evidence})
        verdict.pop("findings")
        verdict.update({k: proof[k] for k in ("choices_complete", "requirements_preserved", "explanation",
                                            "obligations", "amendments")}, revision_dispositions=[])
        if case.endswith("-progress"):
            assert len(rows) >= 3
            pending = pending[:1]
            # Reassessing the overall verdict as approved cannot discard the earlier blocker.
            if len(retained) == len(rows) - 1:
                verdict["approved"] = True
        elif case.endswith("-stalled"):
            pending = pending[:1] if not retained else retained
        result = {"basis_hash": basis["hash"], "candidate_hash": basis["candidate_hash"],
                  "criteria": [rows[cid] for cid in pending], "verdict": verdict}
    elif request := context.get("decision_request"):
        contract = request["evidence"]["failure"]["evidence"]["response_contract"]
        assert contract["operation"] == "plan-review" and request["scope"]["one_action"]
        assert set(request["scope"]["candidates"]) == {"recheck"}
        result = DecisionResult(action="approve", reason="One sealed plan review correction",
            selected_action="recheck", evidence_refs=["failure"],
            expected_result="A valid independent plan review").model_dump(mode="json")
    else:
        assert context["review_kind"] == "plan"
        feedback = context.get("validation_feedback")
        if feedback:
            assert feedback["authority_validation"]["code"] == "invalid_source_dispute_owner_or_method"
        base = authority_review(context, approved=bool(feedback) and case != "plan-response-invalid-twice")
        if not base.approved:
            finding, = base.authority["findings"]
            finding.update(kind="source_dispute", owner="develop", method_source="candidate", method_quote="Fixture plan")
            for row in base.authority["coverage"]:
                if row["criterion_id"] == finding["criterion_id"]:
                    row["status"] = "unverified"
        result = evidence_review(context, base).model_dump(mode="json")
elif design and "controller_research_output" in context and "workspace_authoring" in context:
    path, = context["workspace_authoring"]["allowed_paths"]
    doc = workspace / path
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text("The fixture baseline is the research evidence.")
    result = DocumentMetadata(summary="Offline research").model_dump(mode="json")
elif design and context.get("review_kind") == "research":
    result = authority_review(context).model_dump(mode="json")
elif design and "docs/aa2/design.md" in context.get("workspace_authoring", {}).get("allowed_paths", []):
    doc = workspace / "docs/aa2/design.md"
    doc.parent.mkdir(parents=True, exist_ok=True)
    log = pathlib.Path(__file__).with_name("inert-design-reviews")
    number = len(log.read_text().splitlines()) + 1 if log.exists() else 1
    if case.startswith("design-format-reentry-"):
        with pathlib.Path(__file__).with_name("inert-design-authors").open("a") as authors:
            print(json.dumps([str(workspace), context.get("controller_feedback"), context["specification"]]), file=authors)
    doc.write_text(f"Architecture {number}\nPreserve the README.")
    result = DocumentMetadata(summary="Offline architecture").model_dump(mode="json")
elif design_format and context.get("review_kind") == "design":
    revision = (workspace / "docs/aa2/design.md").read_text()
    successor = case.startswith("design-format-reentry-") and revision == "Architecture 3\nPreserve the README."
    assert successor or revision == "Architecture 1\nPreserve the README."
    assert str(workspace) in [argv[i + 2] for i, arg in enumerate(argv[:-2]) if arg == "--ro-bind"]
    assert str(workspace) not in [argv[i + 2] for i, arg in enumerate(argv[:-2]) if arg == "--bind"]
    result = authority_review(context).model_dump(mode="json")
    feedback = context.get("validation_feedback")
    if feedback:
        expected = ("invalid_structured_review_response" if case == "design-format-structural"
                    else "invalid_technical_adoption")
        assert feedback["attempt"] == 1 and feedback["authority_validation"]["code"] == expected
        if case == "design-format-negative" or case.startswith("design-format-reentry-"):
            result = authority_review(context, approved=False).model_dump(mode="json")
        if case == "design-format-negative":
            finding, = result["authority"]["findings"]
            finding.update(kind="source_dispute", owner="design", method_source="candidate",
                           method_quote="Architecture 1")
            for row in result["authority"]["coverage"]:
                if row["criterion_id"] == finding["criterion_id"]:
                    row["status"] = "unverified"
        elif case == "design-format-twice":
            result = {}
    elif successor:
        direction = context["controller_feedback"]["operator_direction"]
        assert not direction or direction not in json.dumps(context["controller_review_basis"], ensure_ascii=False)
        if case.endswith("-malformed"):
            result = {}
        elif case.endswith("-rejected"):
            result = authority_review(context, approved=False).model_dump(mode="json")
    elif case == "design-format-structural":
        result = {}
    elif case != "design-format-valid":
        basis = context["controller_review_basis"]
        result["authority"]["technical_choices"] = [TechnicalChoice(
            id="readonly-copy", clause="Create a read-only copy of README.md.",
            goal_ids=basis["response_contract"]["goal_ids"], method_origin="derived_choice",
            feasibility="not_yet_verified", reason="Preserve the README.").model_dump(mode="json")]
    with pathlib.Path(__file__).with_name("inert-design-reviews").open("a") as log:
        print(json.dumps(["successor" if successor else "correction" if feedback else "original", str(workspace),
                          context["candidate_seal"]["hash"]]), file=log)
elif case == "design-replan" and context.get("review_kind") == "design":
    revision = (workspace / "docs/aa2/design.md").read_text().splitlines()[0]
    with pathlib.Path(__file__).with_name("inert-design-reviews").open("a") as log:
        print(revision, file=log)
    result = authority_review(context, approved=revision == "Architecture 3").model_dump(mode="json")
elif case == "design-replan" and "decision_request" in context:
    request = context["decision_request"]
    assert set(request["scope"]["candidates"]) == {"design"}
    assert request["evidence"]["failure"]["evidence"]["review"]["approved"] is False
    assert (workspace / "docs/aa2/design.md").read_text().startswith("Architecture 2\n")
    assert str(workspace) in [argv[i + 2] for i, option in enumerate(argv[:-2]) if option == "--ro-bind"]
    assert str(workspace) not in [argv[i + 2] for i, option in enumerate(argv[:-2]) if option == "--bind"]
    if pathlib.Path(__file__).with_name("inert-design-decision-error").exists():
        sys.exit(7)
    result = DecisionResult(action="approve", reason="Address the independent review finding",
        selected_action="design", evidence_refs=["failure"],
        expected_result="A new architecture for independent review").model_dump(mode="json")
elif case.startswith("research-rereview-") and "workspace_authoring" in context and "controller_research_output" in context:
    correction = context["controller_authority_scope"]["correction"]
    generation = int(correction["clauses"][0][-2]) + 1 if correction else 1
    path, = context["workspace_authoring"]["allowed_paths"]
    doc = workspace / path
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text(f"The report relies on captured identity version {generation}.")
    result = DocumentMetadata(summary="Offline research", sources=[SourceEvidence(
        url=f"https://docs.example.test/spec/{i}", claim=f"Fixture source {i} documents its own bytes",
        version="fixture-v1") for i in range(5)]).model_dump(mode="json")
elif case.startswith("research-rereview-") and context.get("review_kind") == "research":
    basis = context["controller_review_basis"]
    # The generated capture appendix follows the author's disputed sentence.
    method, = (line for line in basis["sources"]["candidate"]["text"].splitlines()
               if line.startswith("The report relies on captured identity version "))
    rows = context["retrieved_sources"]
    assert len(rows) == 5
    child = context["input_contract"]["version"] == "context-v9"
    if child:
        for i, row in enumerate(rows):
            assert row["raw_response"]["source_ref"] == f"retrieved_sources[{i}].retrieval.raw"
            raw = row["raw_response"]["artifact"]
            path = pathlib.Path(raw["location"])
            artifact_root = str(path.parent.parent)
            projected, = [pathlib.Path(argv[j + 1]) for j, arg in enumerate(argv[:-2])
                          if arg == "--ro-bind" and argv[j + 2] == artifact_root]
            supplied = (projected / path.relative_to(artifact_root)).read_bytes()
            if "-mixed-" in case and i == 0:
                assert supplied == b"Verified fixture reference for source 0.\n" * 420
            else:
                capture = 3 if "-mixed-" in case and i == 4 else i
                assert supplied == RESEARCH_RESPONSE + f"<!-- source {capture} -->".encode()
            assert len(supplied) == raw["bytes"] and hashlib.sha256(supplied).hexdigest() == raw["hash"]
        assert not any(argv[j + 2] in (artifact_root, str(workspace))
                       for j, arg in enumerate(argv[:-2]) if arg == "--bind")
    else:
        assert all("raw_response" not in row for row in rows)
    approved = child and case.endswith("-approve")
    result = authority_review(context, approved=approved).model_dump(mode="json")
    if approved:
        correction = basis["correction"]
        result["authority"]["amendments"] = [{"source": "previous_contract", "old_quote": old, "new_quote": method,
            "preserve_ids": correction["preserve_ids"], "reason": "The same captured documents support the requirement"}
            for old in correction["clauses"]]
    else:
        finding, = result["authority"]["findings"]
        finding.update(kind="source_dispute", owner="provider_research", method_source="candidate", method_quote=method,
                       observation_refs=["retrieved_sources"])
        result["findings"][0]["description"] = "Cannot verify captured response byte counts or hashes in the supplied view."
        for row in result["authority"]["coverage"]:
            if row["criterion_id"] == finding["criterion_id"]:
                row["status"] = "unverified"
    if not child and case.endswith("-extra") and method.endswith("3."):
        result["findings"].append({**result["findings"][0], "description": "The report also misses a distinct requirement."})
        result["authority"]["findings"].append({**finding, "finding_index": 1})
    if child and case.endswith("-invalid"):
        result.pop("authority")
elif research_lineage and "workspace_authoring" in context and "controller_research_output" in context:
    correction = context["controller_authority_scope"]["correction"]
    path, = context["workspace_authoring"]["allowed_paths"]
    doc = workspace / path
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text(revised_method if correction else bad_method)
    acquisition = context.get("controller_research_acquisition")
    url = "https://docs.example.test/replacement" if acquisition_format and acquisition else "https://docs.example.test/spec"
    result = DocumentMetadata(summary="Offline research", sources=[SourceEvidence(
        url=url, claim="The README is preserved", version="fixture-v1")]).model_dump(mode="json")
    if html_recheck and not acquisition:
        result["sources"].append({**result["sources"][0], "url": "https://docs.example.test/cached"})
    if html_recheck and acquisition:
        doc.write_text("Never accept this rejected writer's draft.")
        print("EXAMPLE_UNVERIFIED_STDOUT", flush=True)
    if acquisition_format and acquisition:
        result = ResearchRecoveryMetadata(**result, acquisition_resolution={
            "episode_id": acquisition["episode_id"], "status": "ready", "missing_information": [],
            "claims": [{"claim_id": row["id"], "disposition": "supported", "requirement_ids": ["R1"],
                        "source_indexes": [0], "reason": "The replacement supports the same fixture fact."}
                       for row in acquisition["claims"]],
        }).model_dump(mode="json")
elif research_lineage and context.get("review_kind") == "research":
    basis = context["controller_review_basis"]
    correction = basis["correction"]
    if html_recheck:
        source, cached = context["retrieved_sources"]
        assert cached["url"].endswith("/cached") and source["url"].endswith("/spec")
    else:
        source, = context["retrieved_sources"]
    assert source["excerpt"].strip() == "Verified fixture reference for the retained README"
    assert "raw-only" not in prompt and source["raw_response"]["required_read"] is False
    raw = source["raw_response"]["artifact"]
    assert raw["kind"] == "research_response" and "manifest" not in source["retrieval"]
    location = pathlib.Path(raw["location"])
    artifact_root = str(location.parent.parent)
    projected, = [pathlib.Path(argv[i + 1]) for i, option in enumerate(argv[:-2])
                  if option == "--ro-bind" and argv[i + 2] == artifact_root]
    assert str(workspace) in [argv[i + 2] for i, option in enumerate(argv[:-2]) if option == "--ro-bind"]
    assert all(argv[i + 2] not in {artifact_root, str(workspace)}
               for i, option in enumerate(argv[:-2]) if option == "--bind")
    supplied = projected / location.relative_to(artifact_root)
    assert supplied.read_bytes() == RESEARCH_RESPONSE
    assert supplied.stat().st_size == raw["bytes"]
    assert hashlib.sha256(supplied.read_bytes()).hexdigest() == raw["hash"] == location.name
    result = authority_review(context, approved=acquisition_format or bool(correction) and not mixed_history).model_dump(mode="json")
    if result["approved"]:
        if not acquisition_format:
            assert correction["clauses"] == [bad_method] and revised_method in basis["sources"]["candidate"]["text"]
            result["authority"]["amendments"] = [{"source": "previous_contract", "old_quote": bad_method,
                "new_quote": revised_method, "preserve_ids": correction["preserve_ids"], "reason": "Preserve the original goal"}]
        if case.startswith("research-lineage-format"):
            completion = context.get("research_review_completion")
            coverage = result["authority"]["coverage"]
            if completion:
                wanted = completion["pending_criterion_ids"]
                retained = {row["criterion_id"] for row in completion["retained_coverage"]}
                assert retained.isdisjoint(wanted) and retained | set(wanted) == {row["criterion_id"] for row in coverage}
                selected = [row for row in coverage if row["criterion_id"] in wanted]
                result["authority"]["coverage"] = [] if case.endswith("-stalled") else selected[:1]
            else:
                assert len(coverage) > 2
                current_ids = set(context.get("controller_answer_positions", {}).get("criteria", {}).values())
                unanswered = [r["criterion_id"] for r in coverage if not current_ids or r["criterion_id"] in current_ids][-2:]
                result["authority"]["coverage"] = [r for r in coverage if r["criterion_id"] not in unanswered]
    else:
        method = revised_method if correction else bad_method
        assert method in basis["sources"]["candidate"]["text"]
        finding, = result["authority"]["findings"]
        finding.update(kind="source_dispute", owner="provider_research", method_source="candidate", method_quote=method)
        for row in result["authority"]["coverage"]:
            if row["criterion_id"] == finding["criterion_id"]:
                row["status"] = "unverified"
elif "workspace_authoring" in context:
    path, = context["workspace_authoring"]["allowed_paths"]
    doc = workspace / path
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text("# Disposable local fixture requirement\n")
    summary = "Revised fixture requirements" if first_review.exists() else "Fixture requirements"
    result = IntakeMetadata(summary=summary, requirements=[{"id":"R1",
        "description":"Preserve the committed README", "acceptance":["The fixture README remains present"]}],
        coverage=[{"requirement_id":"R1", "status":"satisfied" if case.endswith("-checks") else "changed",
                   "evidence_paths":["README.md"] if case.endswith("-checks") else [],
                   "rationale":"Fixture coverage classification"}],
        verification=[{"argv":["/bin/true"], "cwd":"."}] if case.endswith("-checks") else [],
        ui_changes=False).model_dump(mode="json")
    if case in {"product-revision", "product-progress"} and first_review.exists():
        assert context["workspace_authoring"]["repair_basis"]
        result["repair_account"] = dict(trigger="Missing observable outcome",cause_and_evidence="No persistence statement",
            affected_scope="R1",change="Describe persistence",original_case="Retain README",related_case="Restart",
            counterexample="Remove README",expected_observation="README is present")
        doc.write_text("# Disposable local fixture requirement\nThe fixture README remains present after restart.\n")
        if case == "product-progress" and context["repair_assessment"]["attempt"]:
            assert context["repair_assessment"]["progress"]["mode"] == "advance"
            assert context["repair_assessment"]["progress"]["remaining"] == 1
            doc.write_text(doc.read_text() + "The original content is also preserved.\n")
    if case == "allocation-completion":
        for cid in ("R2", "R3"):
            result["requirements"].append({**result["requirements"][0], "id": cid})
            result["coverage"].append({**result["coverage"][0], "requirement_id": cid})
    if case == "metadata-multifield":
        result.pop("summary")
    if ((not research_lineage or html_recheck) and case != "metadata-multifield"
            and context["workspace_authoring"]["contracts"].get("acceptance_schedule")):
        result["acceptance_schedule"] = [dict(key="preserve-readme", requirement_id="R1", acceptance_index=0,
            behavior="The fixture README remains present", source_ref="input", quote=context["raw_requirements"],
            owner="develop", due="verify", evidence="source")]
        if case.startswith("design-format-reentry-"):
            # The deliberate architecture rejection needs a clause due at design.
            # The source check stays mandatory at final verification.
            result["acceptance_schedule"].append(dict(key="design-readme", requirement_id="R1",
                acceptance_index=0, behavior="Describe README preservation in the architecture.",
                source_ref="input", quote=context["raw_requirements"], owner="design", due="design",
                evidence="document"))
    if "intake_edits" in context["workspace_authoring"]["contracts"]:
        assert context["controller_intake_base"]["rows"]["r1"]["key"] == "preserve-readme"
        result = dict(summary=summary, repair_account=result["repair_account"], questions=[], requirements=[],
            coverage=[], verification=None, ui=None, additions=[], edits=[dict(row="r1", finding="f1",
            old_text="", text="Preserve content." if context["repair_assessment"]["attempt"] else "Check restart.",
            source=None, allocation=None)])
elif "decision_request" in context:
    request = context["decision_request"]
    assert (rereview or case.startswith("coverage-correction")) and request["kind"] == "recovery_action"
    assert request["scope"]["one_action"] and set(request["scope"]["candidates"]) == {"recheck"}
    result = DecisionResult(action="approve", reason="One same-source response correction",
        selected_action="recheck", evidence_refs=["failure"],
        expected_result="An exact independent verdict for the original sealed source").model_dump(mode="json")
else:
    basis = context["controller_review_basis"]
    assert basis["scope"] == "coverage_review"
    if rereview and "-C" in provider:
        assert provider[provider.index("-s") + 1] == "read-only"
    reject = (case in {"coverage-replan", "product-revision"} or mixed_history) and not first_review.exists()
    if case == "product-progress":
        reject = basis["intake_contract"]["attempt"] < 2
    launch_log = first_review.with_name("inert-coverage-launches")
    previous = launch_log.read_text().splitlines() if launch_log.exists() else []
    if rereview:
        with launch_log.open("a") as stream:
            print("retry" if "validation_feedback" in context else "original", file=stream)
    negative = rereview and len(previous) == 2 and case in {"coverage-rereview-negative", "coverage-rereview-dispute"}
    result = authority_review(context, approved=not (reject or negative)).model_dump(mode="json")
    if case == "product-progress":
        first_review.touch()
        attempt = basis["intake_contract"]["attempt"]
        auth = result["authority"]
        if not attempt:
            result["findings"].append({**result["findings"][0], "description":"Missing persistence"})
            target = next(c for c in basis["criteria"] if c["id"] == "product:R1")
            auth["findings"].append({**auth["findings"][0], "finding_index":1, "criterion_id":target["id"],
                                      "source_quote":target["statement"]})
            next(r for r in auth["coverage"] if r["criterion_id"] == target["id"])["status"]="violated"
        else:
            auth["resolutions"] = [dict(concerns=["h2"],action="covered",source="candidate",
                quote="The fixture README remains present after restart.",targets=[],reason="Persistence is explicit.")]
            if attempt == 2:
                auth["resolutions"].append(dict(concerns=["h1","h3"],action="covered",source="candidate",
                    quote="The original content is also preserved.",targets=[],reason="Contents are preserved."))
    elif case == "product-revision":
        assert "intake_contract" in basis and "intake_plan" not in basis
        if reject:
            first_review.touch()
        else:
            result["authority"]["resolutions"] = [dict(concerns=["h1"],action="covered",source="candidate",
                quote="The fixture README remains present after restart.",targets=[],reason="Persistence is explicit.")]
    elif rereview and (len(previous) < 2 or case.endswith("-invalid")):
        if len(previous) == 1:
            result["authority"]["coverage"].append(result["authority"]["coverage"][0])
        else:
            result["authority"]["coverage"].pop()
    if (reject and case not in {"product-revision","product-progress"}) or negative and case.endswith("-dispute"):
        # This is the native-shaped authority finding that requests the normal
        # controller replan rather than a different generic negative verdict.
        method = basis["sources"]["candidate"]
        quote = "Fixture requirements"
        assert method["owner"] == "clarify" and quote in method["text"]
        finding, = result["authority"]["findings"]
        finding.update(kind="source_dispute", owner="clarify", method_source="candidate", method_quote=quote)
        if "intake_evidence" in basis:
            finding["obligations"] = [dict(target="r1", trigger="u1", expected="u1",
                gap="Unsupported method", counterexample="Unrelated mandatory method",
                verification="Check the original request against the revised specification")]
        for row in result["authority"]["coverage"]:
            if row["criterion_id"] == finding["criterion_id"]:
                row["status"] = "unverified"
        first_review.touch()
    elif (sys.argv[4] == "coverage-correction-twice" or
          sys.argv[4] == "coverage-correction" and not first_review.exists()):
        result["authority"]["basis_hash"] = "0" * 64
        first_review.touch()
    elif correction := basis.get("correction"):
        quote = "Revised fixture requirements"
        assert quote in basis["sources"]["candidate"]["text"]
        result["authority"]["amendments"] = [{
            "source": "previous_contract", "old_quote": old, "new_quote": quote,
            "preserve_ids": correction["preserve_ids"], "reason": "Preserve the original criterion",
        } for old in correction["clauses"]]
sys.argv[2] = json.dumps(result)
"""


_PROTOTYPE_RESPONSE = r"""
import json, pathlib, sys
from auto_agents_2.decisions import DecisionResult
from auto_agents_2.models import BrowserAction, DocumentMetadata
from prototype_review_fixtures import prototype_verdict
workspace = pathlib.Path(argv[argv.index("--chdir") + 1])
prompt = sys.stdin.read()
if "-C" not in provider:
    prompt = json.loads(prompt)["message"]["content"]
context = json.loads(prompt.split("<context>\n", 1)[1].split("\n</context>", 1)[0])
case = sys.argv[4]
if "workspace_authoring" in context:
    assert context["controller_prototype_output"]["version"] == 3
    for name, text in {"design/prototypes/index.html": "<h1>Fixture</h1>",
                       "docs/aa2/prototype.md": "# Complete prototype explanation"}.items():
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    result = DocumentMetadata(summary="Fixture UI", browser_actions=[BrowserAction(
        route="/index.html", action="expect_text", selector="h1", value="Fixture")]).model_dump(mode="json")
    if basis := context["workspace_authoring"].get("repair_basis"):
        result["repair_account"] = dict(basis_hash=basis, trigger="Failed title check", cause_and_evidence="Browser observed another title",
            affected_scope="Heading", change="Keep the fixture heading", original_case="Title", related_case="Default route",
            counterexample="Wrong title", expected_observation="Exact text")
elif "decision_request" in context and case.startswith("prototype-correction"):
    request = context["decision_request"]
    assert set(request["scope"]["candidates"]) == {"recheck"}
    result = DecisionResult(action="approve", selected_action="recheck", reason="The sealed review needs a coverage correction",
        expected_result="The corrected verdict covers all required criteria", evidence_refs=["failure"]).model_dump()
else:
    assert context["review_kind"] == "prototype" and "controller_review_basis" not in context
    assert (workspace / "design/prototypes/index.html").read_text() == "<h1>Fixture</h1>"
    result = prototype_verdict(context).model_dump(mode="json")
    disposition_case = case.startswith("prototype-correction-dispositions")
    target = "specification:document"
    prior = "requirement:0:FR-02"
    if disposition_case:
        finding, = prototype_verdict(context, approved=False).findings
        retained = finding.model_copy(update={"criterion_id": target})
        result = prototype_verdict(context, approved=False, findings=[retained]).model_dump(mode="json")
    if case == "prototype-bad-basis":
        result["basis_hash"] = "0" * 64
    if case.startswith("prototype-scheduled") and not context.get("prototype_review_completion"):
        for row in result["coverage"]:
            if row["status"] == "later_stage":
                row["criterion_id"] += "-typo"
        if case.endswith("-partial"):
            result["coverage"].pop(0)
    if supplemental := context.get("prototype_review_completion"):
        if case.startswith("prototype-scheduled") and not case.endswith("-partial"):
            sys.argv[4] = "fixture-refusal" if case.endswith("-refusal") else "fixture-reconnect"
        rows = [row for row in result["coverage"] if row["criterion_id"] in supplemental["pending_criterion_ids"]]
        if case == "prototype-scheduled-partial":
            rows = [row for row in rows if row["status"] != "later_stage"]
        if case.endswith("-stalled"):
            rows = []
        if case in {"prototype-correction-reconnect", "prototype-correction-refusal"}:
            assert "candidate, browser and requirements" in prompt
            if supplemental["review_errors"].get(rows[0]["criterion_id"]) == "unknown_observation_reference":
                sys.argv[4] = "fixture-refusal" if case.endswith("refusal") else "fixture-reconnect"
            for row in rows:
                row["evidence_refs"] = ["browser_evidence", "specification"]
        visuals = [r for r in result["visual_assessment"] if r["dimension"] in supplemental["pending_dimensions"]]
        result.update(coverage=rows, dispositions=[], visual_assessment=visuals)
        if disposition_case:
            pending, = supplemental["prior_findings"]
            assert supplemental["prior_findings"][pending]["criterion_id"] == prior
            chosen = target
            if scopes := supplemental.get("disposition_targets"):
                assert scopes == {pending: [prior]}
                feedback = supplemental["disposition_feedback"]
                if feedback:
                    assert not rows and not visuals
                    assert feedback == {pending: {"code": "ineligible_disposition_target", "criterion_id": target}}
                    if not case.endswith("-refails"):
                        chosen = ""
            result.update(findings=[], dispositions=[{
                "finding_hash": pending, "criterion_id": chosen, "evidence_refs": ["candidate", "browser"],
                "reason": "Withdraw the old attribution based on both views and retain the recorded blocker.",
            }])
    elif case.startswith("prototype-correction"):
        feedback = (context.get("validation_feedback") or {}).get("prototype_coverage")
        if feedback:
            assert feedback["missing_criterion_ids"] == [result["coverage"][0]["criterion_id"]]
            assert feedback["unknown_criterion_rows"] == [1]
        if not feedback or case != "prototype-correction":
            result["coverage"][0]["criterion_id"] += "-fixture-typo"
        if disposition_case:
            result["findings"].append(retained.model_copy(update={"criterion_id": prior}).model_dump(mode="json"))
    if positions := context.get("prototype_review_slots"):
        schema = json.loads(pathlib.Path(provider[provider.index(schema_arg) + 1]).read_text())
        assert schema["properties"]["answers"]["required"] == positions["answers"]
        assert "basis_hash" not in schema["properties"] and "criterion_id" not in schema["$defs"]["PrototypeCoverage"]["properties"]
        inverse = {cid: pos for pos, cid in positions["criteria"].items()}
        rows = {row["criterion_id"]: row for row in result["coverage"]}
        answers = {}
        for position in positions["answers"]:
            cid = positions["criteria"][position]
            row = rows.get(cid)
            if row:
                answers[position] = {**{k: v for k, v in row.items() if k != "criterion_id"}, "findings": [
                    {k: v for k, v in f.items() if k != "criterion_id"}
                    for f in result["findings"] if f["criterion_id"] == cid]}
        if case == "prototype-slots-missing":
            if supplemental:
                assert len(answers) == 1 and positions["deferred"] == {}
            else:
                assert len(positions["deferred"]) == 1
                answers.pop(positions["answers"][0])
        wire = {key: result[key] for key in ("approved", "summary")}
        if "open_concern" in schema["properties"]:
            del wire["approved"]
            wire["open_concern"] = ""
        wire["answers"] = answers
        wire["visual_assessment"] = [
            {**{k: v for k, v in row.items() if k != "criterion_ids"},
             "criterion_slots": [inverse[cid] for cid in row["criterion_ids"]]}
            for row in result["visual_assessment"]
        ]
        if "dispositions" in result:
            find = {identity: pos for pos, identity in positions["prior_findings"].items()}
            wire["dispositions"] = {find[row["finding_hash"]]: {
                **{k: v for k, v in row.items() if k not in {"finding_hash", "criterion_id"}},
                "criterion_slot": inverse[row["criterion_id"]] if row["criterion_id"] else ""}
                for row in result["dispositions"]
            }
        if "open_concern" in schema["properties"]:
            wire["visual_assessment"] = {row["dimension"]: {k: v for k, v in row.items() if k != "dimension"}
                                         for row in wire["visual_assessment"]}
        result = wire
sys.argv[2] = json.dumps(result)
"""


def call(router, req):
    return router.invoke(req["stage"], req["context"], req["schema"], req["workspace"],
                         req["run"], req["operation"], req["fresh"], access=req["access"])


def fixture_runtime(engine, alias, kind, monkeypatch, *, response, case):
    """A synthetic bwrap stand-in consumes the real compiler argv; no native CLI."""
    if case.startswith(("coverage-rereview-", "coverage-correction", "design-format")):
        # These scenarios replay the one-shot protocol from before original ticket retention.
        monkeypatch.setattr("auto_agents_2.authority_completion.supports", lambda *_: False)
    if (case.startswith("prototype-correction") and case != "prototype-correction-dispositions-new"
            or case == "prototype-bad-basis"):
        # These cases reproduce legacy requests and their exact rejected receipts.
        monkeypatch.setattr("auto_agents_2.prototype_review_slots.present", lambda *_: None)
    if (case.startswith(("coverage-correction", "coverage-rereview-", "research-rereview-", "design-format"))
            or case == "legacy-stale-binding"):
        # These scenarios inject errors into the historical format, including wrong echoed hashes.
        monkeypatch.setattr("auto_agents_2.response_fields.VERSION", 0)
        from auto_agents_2.candidate_workspace import CandidateSpec

        reserve = CandidateSpec.for_run

        def legacy_spec(*args, **kwargs):
            kwargs.get("contracts", {}).pop("intake_evidence", None)
            return reserve(*args, **kwargs)

        monkeypatch.setattr(CandidateSpec, "for_run", legacy_spec)
    home = engine.project.parent / "synthetic-linux-home"
    home.mkdir()
    app = home / (".codex" if kind == "codex" else ".gemini")
    app.mkdir(mode=0o700)
    runtime = home / "bin"
    runtime.mkdir()
    selected = runtime / "synthetic-provider"
    shutil.copyfile("/usr/bin/true", selected)
    selected.chmod(0o700)
    symlink = runtime / "selected-alias"
    symlink.symlink_to(selected)
    settings = engine.config.load().model_dump(mode="json")
    settings["providers"][alias]["binary"] = str(symlink)
    if kind == "codex" and (case in {"workflow", "coverage-replan"} or case.startswith("coverage-correction")):
        # This offline workflow forbids loading profiles from the developer's native home.
        settings["providers"][alias]["profile_map"] = {
            level: {"effort": effort} for level, effort in (("balanced", "medium"), ("deep", "high"), ("max", "max"))
        }
    rereview = case.startswith("coverage-rereview-") or case == "design-format-reentry-coverage-approved"
    if rereview and kind == "codex":
        (app / "config.toml").write_text('sandbox_mode = "workspace-write"\n')
        settings["providers"][alias]["profile_map"]["balanced"] = {"model": "synthetic-selected-model",
                                                                    "effort": "medium"}
    else:
        settings["providers"][alias]["extra_args"] = ["--model", "synthetic-selected-model"]
    write_json(engine.config.path, settings)
    monkeypatch.setattr(native, "_linux_login", lambda: (os.getuid(), home))
    monkeypatch.setenv("CODEX_HOME", str(app) if kind == "codex" else str(home / ".codex"))
    substitute = engine.project.parent / "inert-bwrap"
    workflow = case in {"metadata-multifield", "allocation-completion", "workflow", "design-replan", "product-revision", "coverage-replan", "coverage-correction", "coverage-correction-twice"} or case.startswith(
        ("coverage-rereview-", "design-format", "plan-response-", "research-lineage", "research-rereview-", "authority-completion", "product-progress"))
    script = (
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        f"sys.path.insert(0, {str(Path(__file__).parent)!r})\n"
        f"RESEARCH_RESPONSE = {_RESEARCH_RESPONSE!r}\n"
        f"rereview = {rereview!r}\n"
        "argv = sys.argv[1:]\n"
        "assert '--tmpfs' in argv and '/tmp' in argv and '--remount-ro' in argv\n"
        "provider = argv[argv.index('--') + 1:]\n"
        f"assert provider[0] == {str(selected)!r}\n"
        "schema_arg = '--output-schema' if provider[1] == 'exec' else '--json-schema'\n"
        "output = pathlib.Path(provider[provider.index(schema_arg)+1]).parent / 'out/result.json'\n"
        f"sys.argv = [sys.argv[0], {kind!r}, {response!r}, str(output), {case!r}, {_FIXTURE_SESSION!r}]\n"
        + ((f"sys.path[:0] = {[str(Path(__file__).parent), str(Path(__file__).parents[1] / 'src')]!r}\n"
             "sys.excepthook = lambda t, v, tb: (pathlib.Path("
             + repr(str(engine.project.parent / "inert-driver-error")) + ").write_text(str(v)), "
             "sys.__excepthook__(t, v, tb))\n" + (_WORKFLOW_RESPONSE if workflow else _PROTOTYPE_RESPONSE))
           if workflow or case.startswith("prototype") else "")
        + _INERT_PROCESS
    )
    substitute.write_text(script)
    substitute.chmod(0o700)
    monkeypatch.setattr(engine.sandbox, "binary", str(substitute))


@pytest.mark.parametrize("scenario", ["successor", "acquisition", "native-denial", "stalled",
                                      "reselect", "legacy-reselect", "native-denial-reselect"])
async def test_research_review_completion_resumes_without_rechecking_verified_items(tmp_path, monkeypatch, scenario):
    import asyncio
    import base64

    import httpx
    from test_research_document_ledger import status_error

    from auto_agents_2.collection_worker import execute
    from auto_agents_2.config import ConfigStore
    from auto_agents_2.engine import WorkflowEngine
    from auto_agents_2.research import ResearchService
    from auto_agents_2.research_review_completion import ReviewCompletionStopped
    from auto_agents_2.workspace import WorkspaceManager, git

    project = tmp_path / "research-project"
    project.mkdir()
    (project / "README.md").write_text("Offline baseline")
    ConfigStore(project).initialize()
    WorkspaceManager(project).initialize()
    git(project, "add", "README.md")
    git(project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Fixture")
    engine = WorkflowEngine(project)
    store = engine.store
    acquisition = scenario == "acquisition"
    case = "research-lineage-format-acquisition" if acquisition else "research-lineage-format"
    if scenario == "stalled":
        case += "-stalled"
    fixture_runtime(engine, "codex", "codex", monkeypatch, response="{}", case=case)
    if scenario == "legacy-reselect":
        monkeypatch.setattr("auto_agents_2.model_selection.record_selection", lambda *_: None)
        cfg = engine.config.load()
        cfg.providers["codex"].extra_args = []
        write_json(engine.config.path, cfg.model_dump(mode="json"))
    captures = []

    async def offline_capture(service, url):
        captures.append(url)
        if acquisition and url.endswith("/spec"):
            raise status_error(url, 404)
        return execute(service.artifacts.store.root, {"action": "research", "source": url, "final_url": url,
            "mime": "text/html", "raw": base64.b64encode(_RESEARCH_RESPONSE).decode()})

    async def preflight(*args, **kwargs):
        return {"version": 1, "ok": True, "checks": {}, "fixture": True}

    async def no_storage_change(*args, **kwargs):
        pass

    async def forbid(*args, **kwargs):
        pytest.fail("Offline research correction attempted real network access")

    async def prerequisite(run, error):
        pytest.fail(f"Offline research correction hit an unexpected prerequisite: {error}")

    monkeypatch.setattr(ResearchService, "capture", offline_capture)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbid)
    monkeypatch.setattr(engine.toolchain, "check", preflight)
    monkeypatch.setattr(engine, "_storage_boundary", no_storage_change)
    monkeypatch.setattr(engine, "_wait_prerequisite", prerequisite)
    engine.question_handler = forbid
    save = store.checkpoints

    def interrupt_after_initial(run, values, **kwargs):
        result = save(run, values, **kwargs)
        if any(key.startswith("proposal-recovery/requests/") and row.get("initial_review_response")
               for key, row in values.items()):
            raise asyncio.CancelledError("initial malformed review recorded")
        return result

    monkeypatch.setattr(store, "checkpoints", interrupt_after_initial)
    started = dict(requirements_text="Preserve the committed README.", stop_after="provider_research")
    with pytest.raises(asyncio.CancelledError, match="initial malformed review recorded"):
        await engine.start(**started)
    run = store.current()["id"]
    assert store.run(run)["status"] == "PAUSED"
    pending = store.get(run, "candidate/provider_research")
    parent = "research-review" if acquisition else "research-review/candidate/" + pending["candidate"]["seal"]["hash"]
    child = parent + "/coverage-completion/1"
    second = parent + "/coverage-completion/2"
    original = store.get(run, "infra/" + parent + "/codex")
    assert original["pending"] and store.get(run, "provider-cleanup/" + original["attempt"])["outcome"] == "error"
    assert store.get(run, "infra/" + child + "/codex") is None
    captured = list(captures)
    assert len(captured) == (2 if acquisition else 1) and store.get(run, "provider_research") is None

    if scenario == "legacy-reselect":
        # Ctrl+C after the materials have been prepared but before reservation.
        async def interrupt_prepared(*args, **kwargs):
            raise asyncio.CancelledError("prepared first supplement")
        with monkeypatch.context() as interrupted:
            interrupted.setattr(dispatch, "prepare", interrupt_prepared)
            with pytest.raises(asyncio.CancelledError, match="prepared first supplement"):
                await engine.start(run_id=run, stop_after="provider_research")
        assert store.get(run, "materials/" + child)["review_inputs"]
        assert not store.get(run, "infra/" + child + "/codex")

    if scenario.endswith("reselect"):
        cfg = engine.config.load()
        cfg.providers["codex"].extra_args = ["--model", "new-review-fixture"]
        write_json(engine.config.path, cfg.model_dump(mode="json"))
        selected = engine.config.resolve_ordinary("review")["fingerprint"]

    if scenario.startswith("native-denial"):
        failure_key = "provider-failure/" + original["attempt"]
        evidence = engine.artifacts.json(store.get(run, failure_key))
        evidence["errors"].append({"code": {"value": "ACCESS_DENIED"}})
        store.checkpoint(run, failure_key, engine.artifacts.put(evidence, "provider_failure"))

        with pytest.raises(ReviewCompletionStopped, match="无法核对派发"):
            await engine.start(run_id=run, stop_after="provider_research")
        assert store.get(run, "infra/" + child + "/codex") is None
        assert store.get(run, "infra/" + parent + "/codex") == original
        assert captures == captured and store.get(run, "provider_research") is None
        return

    if scenario == "stalled":
        monkeypatch.setattr(store, "checkpoints", save)
        for _ in range(2):
            with pytest.raises(ReviewCompletionStopped, match="连续两轮没有进展"):
                await engine.start(run_id=run, stop_after="provider_research")
        assert store.get(run, "provider-result/" + second)
        assert not store.get(run, "infra/" + parent + "/coverage-completion/3/codex")
        assert store.get(run, "provider_research") is None
        return

    def interrupt_after_child(run, values, **kwargs):
        result = save(run, values, **kwargs)
        if "provider-result/" + child in values:
            raise asyncio.CancelledError("research correction committed")
        if any(key.startswith("research-review-completion/") and row.get("result")
               for key, row in values.items()):
            raise asyncio.CancelledError("research correction normalized")
        return result

    monkeypatch.setattr(store, "checkpoints", interrupt_after_child)
    with pytest.raises(asyncio.CancelledError, match="research correction committed"):
        await engine.start(run_id=run, stop_after="provider_research")
    assert store.get(run, "provider_research") is None
    child_receipt = store.get(run, "provider-result/" + child)
    if scenario.endswith("reselect"):
        assert child_receipt["ordinary_transport"]["selection"] == selected
    if scenario == "reselect":
        cfg.providers["codex"].extra_args += ["-c", "model_reasoning_effort=high"]
        cfg.efforts["review"] = "deep"
        write_json(engine.config.path, cfg.model_dump(mode="json"))
        assert engine.config.resolve_ordinary("review")["fingerprint"] != selected
    with pytest.raises(asyncio.CancelledError, match="research correction normalized"):
        await engine.start(run_id=run, stop_after="provider_research")
    assert store.get(run, "provider_research") is None
    await engine.start(run_id=run, stop_after="provider_research")
    assert store.get(run, "infra/" + parent + "/codex") == original
    assert store.get(run, "provider-result/" + parent) is None
    assert store.get(run, "provider-result/" + child) == child_receipt
    assert store.get(run, "provider-result/" + second)
    if scenario.endswith("reselect"):
        assert (store.get(run, "provider-result/" + second)["ordinary_transport"]["selection"]
                == engine.config.resolve_ordinary("review")["fingerprint"])
    assert store.get(run, "research-review-completed/" + parent)["result"]["approved"]
    assert store.get(run, "candidate/provider_research")["candidate"] == pending["candidate"]
    assert store.get(run, "candidate/provider_research")["retrieved"] == pending["retrieved"]
    assert engine.authority.accepted(run, "provider_research", store.get(run, "provider_research"))
    assert captures == captured and not store.pending(run)


@pytest.mark.parametrize("mixed_history", [False, True], ids=["original", "mixed-history"])
async def test_research_review_keeps_legacy_receipt_and_resumes_sealed_successor(tmp_path, monkeypatch, mixed_history):
    import asyncio
    import base64

    import httpx
    from test_research_document_ledger import URL

    from auto_agents_2.candidate_workspace import CandidateRef, WorkspaceAccess, source_identity_scope
    from auto_agents_2.collection_worker import execute
    from auto_agents_2.config import ConfigStore
    from auto_agents_2.engine import WorkflowEngine
    from auto_agents_2.errors import RecoveryPathExhausted
    from auto_agents_2.models import ReviewResult
    from auto_agents_2.research import ResearchService
    from auto_agents_2.workspace import WorkspaceManager, git

    project = tmp_path / "research-project"
    project.mkdir()
    (project / "README.md").write_text("Offline baseline")
    ConfigStore(project).initialize()
    WorkspaceManager(project).initialize()
    git(project, "add", "README.md")
    git(project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Fixture")
    engine = WorkflowEngine(project)
    store = engine.store
    case = "research-lineage-mixed" if mixed_history else "research-lineage"
    fixture_runtime(engine, "codex", "codex", monkeypatch, response="{}", case=case)
    captures = []

    async def offline_capture(service, url):
        captures.append(url)
        return execute(service.artifacts.store.root, {"action": "research", "source": url, "final_url": url,
            "mime": "text/html", "raw": base64.b64encode(_RESEARCH_RESPONSE).decode()})

    async def preflight(*args, **kwargs):
        return {"version": 1, "ok": True, "checks": {}, "fixture": True}

    async def no_storage_change(*args, **kwargs):
        pass

    async def forbid(*args, **kwargs):
        pytest.fail("Offline workflow reached a real network or an unexpected question")

    async def prerequisite(run, error):
        driver = tmp_path / "inert-driver-error"
        pytest.fail(f"Offline workflow hit prerequisite {error}: {driver.read_text() if driver.exists() else ''}")

    monkeypatch.setattr(ResearchService, "capture", offline_capture)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbid)
    monkeypatch.setattr(engine.toolchain, "check", preflight)
    monkeypatch.setattr(engine, "_storage_boundary", no_storage_change)
    monkeypatch.setattr(engine, "_wait_prerequisite", prerequisite)
    monkeypatch.setattr(engine, "_ask", forbid)
    pending_key, legacy = "candidate/provider_research", "research-review"
    save = store.checkpoints

    def crash_after_legacy_receipt(run, values, **options):
        result = save(run, values, **options)
        if "provider-result/" + legacy in values:
            raise asyncio.CancelledError("first raw review committed")
        return result

    monkeypatch.setattr(store, "checkpoints", crash_after_legacy_receipt)
    with pytest.raises(asyncio.CancelledError, match="first raw review committed"):
        await engine.start(requirements_text="Preserve the committed README.", stop_after="provider_research")
    run = store.current()["id"]
    first = store.get(run, pending_key)
    retrieval = first["retrieved"][0]["retrieval"]
    mounted = {row["hash"] for row in store.get(run, "materials/" + legacy)["materials"]}
    assert retrieval["raw"]["hash"] in mounted
    assert all(retrieval[key]["hash"] not in mounted for key in ("manifest", "artifact", "section_index"))
    raw = store.get(run, "invocation/" + legacy)
    assert raw["result"]["approved"] is False and raw["ordinary_transport"]
    review = engine._review_research
    first_ref = CandidateRef.model_validate(first["candidate"])
    data = engine.authoring.candidates.record(first_ref)
    with source_identity_scope(first_ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        with pytest.raises(StateConflict, match="exact request, source, or artifact"):
            await review(run, Path(first_ref.source), first["document"], [], candidate=first_ref)
    assert store.get(run, "invocation/" + legacy) == raw
    monkeypatch.setattr(store, "checkpoints", save)

    route_dispute = engine.authority.route_dispute

    def stop_before_dispute(rid, result):
        raise asyncio.CancelledError("first review normalized")

    monkeypatch.setattr(engine.authority, "route_dispute", stop_before_dispute)
    with pytest.raises(asyncio.CancelledError, match="first review normalized"):
        await engine.start(run_id=run, stop_after="provider_research")
    first_receipt = store.get(run, "invocation/" + legacy)
    assert first_receipt["provider_receipt"]["ordinary_transport"] == raw["ordinary_transport"]
    assert first_receipt["result"] == raw["result"]
    monkeypatch.setattr(engine.authority, "route_dispute", route_dispute)

    prior_replans = int(mixed_history)
    if mixed_history:
        coverage_correction = store.get(run, "authority/correction")
        assert coverage_correction["owner"] == "clarify" and coverage_correction["completed"]

    async def stop_before_successor_review(rid, work, document, retrieved, *, candidate):
        if candidate != first_ref:
            pending = store.get(run, pending_key)
            assert pending["candidate"] == candidate.model_dump() and pending["retrieved"] == retrieved
            assert store.get(run, f"recovery/gate-history/{prior_replans}")["checkpoints"][pending_key] == first
            # Neither the old key nor an arbitrary suffix owns this new source.
            access = WorkspaceAccess(mode="read_only", purpose="research_review", candidate=candidate,
                                     input_seal=candidate.seal)
            request = {"review_kind": "research", "research": document, "retrieved_sources": retrieved}
            with pytest.raises(StateConflict, match="exact request, source, or artifact"):
                await engine._invoke("review", request, ReviewResult, work, rid, legacy, fresh=True,
                                     workspace_access=access, interactive_retry=False)
            prepared, schema = engine._prepare_invocation_context("review", request, ReviewResult, work, rid, legacy, access)
            for wrong in (legacy, legacy + "/candidate/" + first_ref.seal["hash"]):
                with pytest.raises(PolicyViolation, match="current candidate and independent review inputs"):
                    engine.agent.ordinary_ticket("review", prepared, schema, work, rid, wrong, True, access)
            raise asyncio.CancelledError("revised author and retrieval committed")
        return await review(rid, work, document, retrieved, candidate=candidate)

    monkeypatch.setattr(engine, "_review_research", stop_before_successor_review)
    with pytest.raises(asyncio.CancelledError, match="revised author and retrieval committed"):
        await engine.start(run_id=run, stop_after="provider_research")
    published = store.get(run, "provider-result/" + legacy)
    claim = store.get(run, "infra/" + legacy + "/codex")
    correction = store.get(run, "authority/correction")
    assert correction["previous"] == first["document"] and not correction.get("completed")
    revised = store.get(run, pending_key)
    successor = legacy + "/candidate/" + revised["candidate"]["seal"]["hash"]
    assert revised["spec"]["generation"] == 2
    assert store.get(run, "invocation/" + successor) is None

    # Resume the saved pre-review shape through the normal entry point using a
    # new workflow instance. Interrupt once more after the revised raw commit.
    resumed = WorkflowEngine(project)
    monkeypatch.setattr(resumed.sandbox, "binary", engine.sandbox.binary)
    monkeypatch.setattr(resumed.toolchain, "check", preflight)
    monkeypatch.setattr(resumed, "_storage_boundary", no_storage_change)
    monkeypatch.setattr(resumed, "_wait_prerequisite", prerequisite)
    ask = resumed._ask
    monkeypatch.setattr(resumed, "_ask", forbid)
    save_resumed = resumed.store.checkpoints

    def crash_after_successor_receipt(rid, values, **options):
        result = save_resumed(rid, values, **options)
        if "provider-result/" + successor in values:
            raise asyncio.CancelledError("revised raw review committed")
        return result

    monkeypatch.setattr(resumed.store, "checkpoints", crash_after_successor_receipt)
    with pytest.raises(asyncio.CancelledError, match="revised raw review committed"):
        await resumed.start(run_id=run, stop_after="provider_research")
    revised_raw = store.get(run, "invocation/" + successor)
    if mixed_history:
        assert revised_raw["result"]["approved"] is False and revised_raw["ordinary_transport"]
        assert revised["document"] != first["document"]
        key = "authority/no-progress/" + correction["lineage"]
        ids = [coverage_correction["id"], correction["id"]]
        assert store.get(run, key) == ids
        assert coverage_correction["progress_facts"] == correction["progress_facts"]

        # Reproduce the old engine pause after the successor verdict is normalized.
        def old_exhaustion(rid, result):
            assert result.model_dump() == revised_raw["result"]
            assert len(store.get(rid, key)) == 2
            raise RecoveryPathExhausted({"provider_research": {"evidence": key}}, "Repeated source correction")

        with monkeypatch.context() as patch:
            patch.setattr(resumed.authority, "route_dispute", old_exhaustion)
            paused = await resumed.start(run_id=run, stop_after="provider_research")
        assert paused["status"] == "PAUSED" and paused["data"]["replans"] == 2
        exhaustion = store.get(run, "recovery/path-exhausted")
        assert exhaustion["excluded_actions"] == {"provider_research": {"evidence": key}}
        saved_review = store.get(run, "invocation/" + successor)
        revised_proof = resumed.authority.receipt(run, saved_review["result"])
        assert revised_proof["operation"] == successor and revised_proof["basis"]["correction"] == correction

        def retained():
            with store.connect() as db:
                return {key: value for prefix in ("authority/corrections/", "recovery/gate-history/", "recovery/permits/")
                        for key, value in store.checkpoint_rows_db(db, run, prefix=prefix)}

        def launches():
            with store.connect() as db:
                return db.execute("SELECT count(*) FROM events WHERE run_id=? AND kind='agent.started'", (run,)).fetchone()[0]

        original, count = retained(), launches()
        execute = resumed._execute
        approvals = []

        async def approve_exact_return(question):
            pending = store.get(run, "replanning/pending")
            assert pending["stage"] == "provider_research" and pending["generation"] == 2
            assert question["key"].startswith("recovery-cycle/") and pending["reason"] in question["prompt"]
            assert launches() == count
            approvals.append(question["id"])
            return "y"

        async def stop_after_reset(rid, *, stop_after=None):
            if store.run(rid)["data"]["replans"] == 3:
                raise asyncio.CancelledError("second research correction routed")
            return await execute(rid, stop_after=stop_after)

        monkeypatch.setattr(resumed, "_execute", stop_after_reset)
        monkeypatch.setattr(resumed, "_ask", ask)
        monkeypatch.setattr(resumed, "question_handler", approve_exact_return)
        with pytest.raises(asyncio.CancelledError, match="second research correction routed"):
            await resumed.start(run_id=run, stop_after="provider_research")
        assert store.run(run)["data"]["replans"] == 3
        assert launches() == count
        assert store.get(run, "invocation/" + successor) == saved_review
        assert store.get(run, "recovery/path-exhausted") == exhaustion
        assert {name: retained_value for name, retained_value in retained().items() if name in original} == original
        second_correction = store.get(run, "authority/correction")
        assert second_correction["owner"] == "provider_research" and second_correction["lineage"] == correction["lineage"]
        assert second_correction["previous"] == revised["document"]
        assert store.get(run, key) == [*ids, second_correction["id"]]
        reset = store.get(run, "recovery/gate-history/2")["pending"]
        assert reset["stage"] == "provider_research" and reset["granted"]
        permit = store.get(run, reset["permit"])
        assert permit["phase"] == "completed" and permit["actor"] == "human"
        question_id, = approvals
        assert store.question(question_id)["answer"] == "y"
        assert captures == [URL]
        return

    assert revised_raw["result"]["approved"] and revised_raw["ordinary_transport"]
    outcome = await resumed.start(run_id=run, stop_after="provider_research")
    assert outcome["status"] == "PAUSED" and outcome["data"]["replans"] == 1
    assert store.get(run, pending_key)["candidate"] == revised["candidate"]
    assert store.get(run, "authority/correction")["completed"]
    assert store.get(run, "invocation/" + successor)["provider_receipt"]["ordinary_transport"] == revised_raw["ordinary_transport"]
    original_proof = engine.authority.receipt(run, raw["result"])
    revised_proof = engine.authority.receipt(run, revised_raw["result"])
    assert (original_proof["operation"], revised_proof["operation"]) == (legacy, successor)
    assert revised_proof["basis"]["correction"] == correction
    issue, = store.get(run, "issues").values()
    assert issue["scope"] == legacy and issue["status"] == "closed" and issue["count"] == 1
    assert store.get(run, "invocation/" + legacy) == first_receipt
    assert store.get(run, "provider-result/" + legacy) == published
    assert store.get(run, "infra/" + legacy + "/codex") == claim
    with store.connect() as db:
        attempts = [row[0] for row in db.execute(
            "SELECT json_extract(data,'$.operation') FROM events WHERE run_id=? AND kind='agent.started' ORDER BY seq", (run,))]
    assert attempts == ["clarify/workspace/1", "coverage-review/0", "provider_research/workspace/1", legacy,
                        "provider_research/workspace/2", successor]
    assert captures == [URL]


@pytest.mark.parametrize("case", ["success", "bad-native", "cancel-at-commit"])
async def test_normal_router_uses_real_supervision_and_atomic_native_completion(writer, monkeypatch, case):
    engine, request, alias = writer
    store, run, operation = engine.store, request["run"], request["operation"]
    kind = engine.config.load().providers[alias].kind
    expected = IntakeMetadata(summary="inert fixture proposal")

    def legacy_forbidden(*args, **kw):
        pytest.fail("ordinary transport touched a legacy native input, overlay, or fallback")

    for name in ("_legacy_effective", "_session_overlay", "_ensure_material_read"):
        monkeypatch.setattr(engine.agent, name, legacy_forbidden)
    monkeypatch.setattr("auto_agents_2.transports.native_input_bytes", legacy_forbidden)
    fixture_runtime(engine, alias, kind, monkeypatch, response=expected.model_dump_json(), case=case)
    built_in = dispatch._verified_adapter

    def checked_adapter(ticket, eff, policy, argv):
        assert ticket.provider == alias and kind == eff["kind"] and policy.role == "author"
        assert eff["model"] == "synthetic-selected-model" and "--model" in argv
        assert policy.mounts[0].source == str(request["workspace"]) and policy.mounts[0].permission == "write"
        if kind == "codex":
            assert argv[1] == "exec" and "-s" not in argv and "-o" in argv
        else:
            assert "--json-schema" in argv and "--sandbox" in argv and "-o" not in argv and "--conversation" not in argv
        return built_in(ticket, eff, policy, argv)

    monkeypatch.setattr(dispatch, "_verified_adapter", checked_adapter)
    if case == "cancel-at-commit":
        save = store.checkpoints

        def cancel_before_completion(rid, values, **options):
            if "invocation/" + operation in values:
                store.checkpoint(run, "control/cancel", True)
            return save(rid, values, **options)

        monkeypatch.setattr(store, "checkpoints", cancel_before_completion)

    with launch.controller_lock(store.root):
        if case == "success":
            result = await call(engine.agent, request)
        elif case == "bad-native":
            with pytest.raises(NativeProtocolIncompatible):
                await call(engine.agent, request)
        else:
            with pytest.raises(StateConflict, match="lost its managed attempt"):
                await call(engine.agent, request)
    claim = store.get(run, "infra/" + operation + "/" + alias)
    assert claim["kind"] == "ordinary_shared_provider"
    cleanup = store.get(run, "provider-cleanup/" + claim["attempt"])
    assert cleanup and cleanup["command_pid"] > 0 and cleanup["supervisor_pid"] > 0
    assert cleanup["supervisor"] == claim["process_record"] and not Path(claim["process_record"]).exists()
    inv = store.get(run, "invocation/" + operation)
    result_record = store.get(run, "provider-result/" + operation)
    with store.connect() as db:
        assert not store.checkpoint_keys_db(db, run, prefix="session/")
    if case == "success":
        assert result == expected and claim["pending"] is False and claim["status"] == "completed"
        assert inv["ordinary_transport"] == result_record["ordinary_transport"]
        assert inv["ordinary_transport"]["kind"] == kind and inv["ordinary_transport"]["owner"] == claim["owner"]
        assert inv["ordinary_transport"]["source_seal"] == digest(request["access"].input_seal)
        assert inv["ordinary_transport"]["selection"] == cleanup["config_hash"]
        assert inv["cleanup_record"] == cleanup["supervisor"] and cleanup["outcome"] == "success"
        assert store.get(run, "candidate-cleanup/" + claim["logical_attempt"])["status"] == "cleaned"
        # Simulate a controller crash after actual managed publication but before
        # its Engine normalization. The provider was this fixture's inert child.
        monkeypatch.setattr(engine.agent, "effective", legacy_forbidden)
        monkeypatch.setattr(engine.agent, "invoke", legacy_forbidden)
        recovered = await engine._invoke_once(request["stage"], request["context"], request["schema"],
            request["workspace"], run, operation, workspace_access=request["access"], _persisted_only=True)
        assert recovered == expected
        normalized = store.get(run, "invocation/" + operation)
        assert normalized["provider_receipt"]["ordinary_transport"] == inv["ordinary_transport"]
    else:
        assert claim["pending"] is True and inv is None and result_record is None
        assert cleanup["outcome"] == "error"


@pytest.mark.parametrize("damage", ["missing", "other-ticket", "changed-command"])
async def test_router_refuses_missing_or_changed_ticket_before_material_or_legacy(writer, monkeypatch, damage):
    from dataclasses import replace
    from auto_agents_2.providers import _workspace_access

    engine, request, alias = writer
    router = engine.agent
    args = [request[key] for key in ("stage", "context", "schema", "workspace", "run", "operation", "fresh")]
    selected = router.effective(request["stage"], alias)
    ticket = router.ordinary_ticket(*args, request["access"])
    if damage == "missing":
        ticket = None
    elif damage == "other-ticket":
        ticket = replace(ticket, selection="other")
    else:
        selected = {**selected, "args": ["--dangerously-bypass-approvals-and-sandbox"]}

    def forbidden(*args, **kwargs):
        pytest.fail("invalid provider authority reached material, legacy transport or native inputs")

    monkeypatch.setattr(router, "_call_with_materials", forbidden)
    monkeypatch.setattr(router, "_ensure_material_read", forbidden)
    monkeypatch.setattr(router, "_native_inputs", forbidden)
    token = _workspace_access.set((request["operation"], request["access"]))
    try:
        with launch.controller_lock(engine.store.root), pytest.raises(SharedProviderUnqualified):
            await router._call(selected, *args, shared=ticket)
    finally:
        _workspace_access.reset(token)
    assert engine.store.get(request["run"], "infra/" + request["operation"] + "/" + alias) is None


@pytest.mark.parametrize("location", ["raw", "normalized"])
async def test_marked_retained_author_cannot_skip_engine_receipt_or_quiesce(product, monkeypatch, location):
    engine, source, _, _, _ = product
    store, run = engine.store, source.run
    candidates, spec = engine.authoring.candidates, make_spec(source)
    raw = {"raw_requirements": "Retain scoped fixture."}
    ref = candidates.create(spec, source.base)
    access = candidates.begin_write(ref, attempt="fixture-ordinary-retention")
    operation = "clarify/workspace/1"
    akey = "authoring/" + digest([spec.operation, spec.generation])
    context = author_context(spec, raw)
    recorded = {"workspace_access": digest(access.model_dump()),
                "result": IntakeMetadata(summary="unverified fixture").model_dump()}
    if location == "raw":
        recorded["ordinary_transport"] = {"version": 1}
    else:
        recorded["provider_receipt"] = {"ordinary_transport": {"version": 1}}
    store.checkpoints(run, {
        akey: {"version": 1, "request": digest([spec.model_dump(), source.base, context, None]),
               "candidate": ref.model_dump(), "access": access.model_dump(), "context": context,
               "attempt": "fixture-ordinary-retention", "status": "dispatched"},
        "invocation/" + operation: recorded,
    })

    def forbidden(*args, **kwargs):
        pytest.fail("ordinary retained result tried to dispatch or quiesce without its exact receipt")

    monkeypatch.setattr(engine.agent, "invoke", forbidden)
    monkeypatch.setattr(candidates, "quiesce", forbidden)
    with pytest.raises(StateConflict):
        await engine.authoring.generate(spec, source.base, raw)
    assert candidates.record(ref)["status"] == "WRITING"


@pytest.mark.parametrize("case", ["fresh", "legacy", "answered", "reserved"])
async def test_ordinary_task_decision_uses_the_rejected_candidate(product, monkeypatch, case):
    import asyncio

    from authority_review_fixtures import authority_review
    from evidence_test_fixtures import seed_requirements
    from test_candidate_workspace import sealed
    from test_recovery_contracts import plan

    from auto_agents_2 import task_recovery_decision
    from auto_agents_2.authoring import ProtectionRejected
    from auto_agents_2.decisions import DecisionResult
    from auto_agents_2.recovery import adjudicate

    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    contract = plan()
    task = contract.tasks[0]
    seed_requirements(engine, run, contract)
    store.checkpoint(run, "plan", contract.model_dump())
    result = DecisionResult(action="approve", selected_action="diagnose", reason="Inspect the retained task",
                            expected_result="Determine the cause of the protected test rejection", evidence_refs=["failure"])
    fixture_runtime(engine, alias, kind, monkeypatch, response=result.model_dump_json(), case="success")
    candidates = engine.authoring.candidates
    spec = make_spec(source, implementation=True).model_copy(update={"allowed_paths": task.allowed_paths})

    def edit(work):
        (work / "tests").mkdir()
        (work / "tests/test_1.py").write_text("def test_example():\n    assert True\n")

    ref = sealed(candidates, candidates.create(spec, source.base), edit)
    candidates.precheck(ref)
    request = {"task": task.model_dump()}

    async def reject(stage, context, schema, *args, **kwargs):
        assert stage == "review" and kwargs["access"].purpose == "protection_review"
        return schema.model_validate(authority_review(context, approved=False).model_dump())

    with monkeypatch.context() as review:
        review.setattr(engine.agent, "invoke", reject)
        with pytest.raises(ProtectionRejected) as rejected:
            await engine.authoring.review_protection(ref, request)
    saved = {"output_protocol": spec.protocol, "phase": "rejected", "generation": spec.generation,
             "contracts": spec.contracts, "candidate": ref.model_dump(), "workspace": ref.source,
             "request": request, "authority_sources": engine.authority.identity(run), "candidate_error": str(rejected.value)}
    store.checkpoint(run, spec.operation, saved)
    engine.recovery.submit(run, engine._task_failure(run, task, saved, kind="proposal", step="candidate"))
    active = store.get(run, "recovery/active")
    from auto_agents_2.recovery import FailureRecord
    failure = FailureRecord.model_validate(active["failure"])
    work = Path(ref.source)
    operation = "choose/1/0"
    cycle = engine.recovery_policy.cycle_id(failure, active)
    old_suffix = digest([cycle, operation])
    question_key = "recovery-cycle/" + old_suffix

    async def decide():
        return await engine.recovery_policy.authorize(run, failure, active, work, contract,
            adjudicate(failure), operation=operation, force_decision=True)

    async def preserve_question(question):
        raise asyncio.CancelledError

    async def unexpected_question(question):
        pytest.fail("A supported ordinary decision fell back to user input")

    with launch.controller_lock(store.root):
        if case != "fresh":
            engine.question_handler = preserve_question
            with monkeypatch.context() as legacy:
                legacy.setattr(task_recovery_decision, "task_source", lambda *args: None)
                with pytest.raises(asyncio.CancelledError):
                    await decide()
            question, = store.decision_questions(run, [question_key])
            snapshot = store.get(run, "recovery/request-snapshots/" + old_suffix)
            old_key = "decisions/requests/" + digest(snapshot["request"])
            old_result = store.get(run, old_key)
            assert question["answer"] is None and old_result["error"] == "PolicyViolation"
            store.update(run, status="RUNNING")
            if case == "answered":
                store.answer(question["id"], "y", question["artifact_hash"])
            elif case == "reserved":
                store.checkpoint(run, f"infra/{old_key}/1/{alias}", {"pending": True})
                assert task_recovery_decision.upgrade_unlaunched_fallback(store, run, cycle, operation, failure,
                    snapshot["binding"]["source_hash"], snapshot["binding"]["plan_hash"]) == (operation, ())
                assert not store.question(question["id"])["superseded"] and store.get(run, old_key) == old_result
                return
        engine.question_handler = unexpected_question
        choice, permit = await decide()
        assert await decide() == (choice, permit)
    actor = "human" if case == "answered" else "agent"
    assert choice.action == "diagnose" and store.get(run, permit)["actor"] == actor
    assert not store.pending(run)
    assert store.get(run, spec.operation) == saved and candidates.record(ref)["status"] == "PRECHECKED"
    decisions = [event for event in store.events(run) if event["kind"] == "agent.started"
                 and event["data"].get("stage") == "decision"]
    if case == "answered":
        assert not decisions and store.question(question["id"])["answer"] == "y"
    else:
        event, = decisions
        assert store.get(run, "invocation/" + event["data"]["operation"])["result"] == result.model_dump()
    if case == "legacy":
        assert store.get(run, old_key) == old_result
        assert store.question(question["id"])["superseded"] and store.question(question["id"])["answer"] is None
        assert store.get(run, "recovery/permits/" + old_suffix) is None


async def test_resume_frozen_task_protection_diagnosis(product, monkeypatch):
    from contextlib import nullcontext
    from authority_review_fixtures import authority_review
    from evidence_test_fixtures import seed_requirements
    from test_candidate_workspace import sealed
    from test_recovery_contracts import plan

    from auto_agents_2 import recovery_controller
    from auto_agents_2.authoring import ProtectionRejected
    from auto_agents_2.candidate_workspace import CandidateRef, WorkspaceAccess, source_identity_scope
    from auto_agents_2.errors import ControllerContractError, PostCommitError
    from auto_agents_2.models import ImplementationMetadata, ReviewResult
    from auto_agents_2.recovery import Diagnosis
    from auto_agents_2.review_evidence import consumer_key
    from auto_agents_2.workspace import tree_hash

    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    contract = plan()
    task = contract.tasks[0]
    seed_requirements(engine, run, contract)
    store.checkpoint(run, "plan", contract.model_dump())
    diagnosis = Diagnosis(action="repair", task_ids=[task.id], evidence_refs=["failure.evidence.candidate_error"],
                          reason="Correct the rejected test")
    fixture_runtime(engine, alias, kind, monkeypatch, response=diagnosis.model_dump_json(), case="success")
    spec = make_spec(source, implementation=True)
    original_round = store.get(run, "rounds/T1")["round"]
    spec = spec.model_copy(update={"allowed_paths": task.allowed_paths, "generation": original_round, "contracts": {
        **spec.contracts, "task": digest(task.model_dump()), "plan": digest(contract.model_dump()),
        "authority": digest(engine.authority.identity(run))}})
    candidates = engine.authoring.candidates

    def edit(work):
        (work / "tests").mkdir()
        (work / "tests/test_1.py").write_text("def test_example():\n    assert True\n")

    ref = sealed(candidates, candidates.create(spec, source.base), edit)
    candidates.precheck(ref)
    request = {"task": task.model_dump()}

    async def reject(stage, context, schema, *args, **kwargs):
        assert stage == "review" and kwargs["access"].purpose == "protection_review"
        return schema.model_validate(authority_review(context, approved=False).model_dump())

    with monkeypatch.context() as review:
        review.setattr(engine.agent, "invoke", reject)
        with pytest.raises(ProtectionRejected) as rejected:
            await engine.authoring.review_protection(ref, request)
    saved = {"output_protocol": spec.protocol, "phase": "rejected", "generation": spec.generation, "base": source.base,
             "contracts": spec.contracts, "candidate": ref.model_dump(), "workspace": ref.source,
             "request": request, "authority_sources": engine.authority.identity(run), "candidate_error": str(rejected.value)}
    store.checkpoint(run, spec.operation, saved)
    failure = engine._task_failure(run, task, saved, kind="proposal", step="candidate")
    engine.recovery.submit(run, failure)
    operation = f"recovery/diagnose/{failure.id}/1"
    frozen_key = "recovery/invocation-inputs/" + digest(["recovery_diagnosis", operation])
    with monkeypatch.context() as missing:
        missing.setattr(recovery_controller, "diagnosis_source", lambda *args: nullcontext())
        with pytest.raises(ControllerContractError, match="只读工作区绑定"):
            await engine.recovery.resume(run)
    frozen = store.get(run, frozen_key)
    active = store.get(run, "recovery/active")
    permit_key = active["diagnosis_permit"]
    assert frozen and active["diagnosis_round"] == 1
    infra = "infra/" + operation + "/" + alias
    assert store.get(run, infra) is None
    access = WorkspaceAccess(mode="read_only", purpose="diagnosis", candidate=ref, input_seal=ref.seal)
    with pytest.raises(ControllerContractError, match="诊断的派发入口"):
        engine.agent.ordinary_ticket("recovery_diagnosis", frozen["context"], Diagnosis, Path(ref.source), run,
                                     operation, True, access)

    with launch.controller_lock(store.root):
        permit = store.get(run, permit_key)
        store.checkpoint(run, permit_key, {**permit, "owner": "other-task"})
        with pytest.raises(StateConflict):
            await engine.recovery.resume(run)
        store.checkpoint(run, permit_key, permit)
        test_file = Path(ref.source) / "tests/test_1.py"
        original = test_file.read_bytes()
        test_file.write_text("changed after rejection")
        with pytest.raises(StateConflict):
            await engine.recovery.resume(run)
        assert store.get(run, infra) is None
        test_file.write_bytes(original)
        original_diagnose = engine.recovery._diagnose

        async def interrupt_after_completion(*args):
            assert await original_diagnose(*args) == (diagnosis, None)
            raise PostCommitError("fixture interruption after the diagnostic response")

        with monkeypatch.context() as interrupted:
            interrupted.setattr(engine.recovery, "_diagnose", interrupt_after_completion)
            with pytest.raises(PostCommitError):
                await engine.recovery.resume(run)
        completed = store.get(run, infra)
        await engine.recovery.resume(run)
    claim = store.get(run, infra)
    assert claim == completed
    assert (claim["role"], claim["status"]) == ("read_only", "completed")
    assert store.get(run, "invocation/" + operation)["result"] == diagnosis.model_dump()
    assert store.get(run, frozen_key) == frozen
    assert store.get(run, permit_key)["outcome"]["status"] == "validated"
    assert store.get(run, "recovery/budgets/diagnosis/" + task.id)["round"] == 1
    assert candidates.record(ref)["status"] == "PRECHECKED"

    repair_round = original_round + 1
    operation = spec.operation + "/workspace/" + str(repair_round)
    writer_key = "authoring/" + digest([spec.operation, repair_round])
    normal_invoke = engine.agent.invoke
    context = {"specification": store.get(run, "clarify")}

    async def missing_repair_writer(stage, *args, **kwargs):
        assert stage == "implement" and kwargs["access"].purpose == "task_repair"
        raise ControllerContractError("writer_registration")

    with monkeypatch.context() as stopped:
        stopped.setattr(engine.agent, "invoke", missing_repair_writer)
        with pytest.raises(ControllerContractError, match="作者派发入口"):
            await engine._candidate_task(run, task, source.base, contract, context)
    writer = store.get(run, writer_key)
    assert writer["status"] == "dispatched" and store.get(run, "invocation/" + operation) is None
    successor = CandidateRef.model_validate(writer["candidate"])
    repair_key = store.get(run, spec.operation)["recovery_permit"]
    permit = store.get(run, repair_key)
    repair = ImplementationMetadata(summary="Repaired protected test")
    program = Path(engine.sandbox.binary)
    script = program.read_text().replace(repr(diagnosis.model_dump_json()), repr(repair.model_dump_json()))
    replacement = "def test_example():\n    assert 1 + 1 == 2\n"
    repaired_file = Path(successor.source) / "tests/test_1.py"
    program.write_text(script.replace("result = json.loads(response)",
        f"pathlib.Path({str(repaired_file)!r}).write_text({replacement!r})\nresult = json.loads(response)"))

    class ReachedEnvironment(Exception):
        pass

    async def stop_at_environment(*args, **kwargs):
        raise ReachedEnvironment

    async def invoke_repair(stage, wire, schema, work, rid, op, fresh, *, access):
        ticket = engine.agent.ordinary_ticket(stage, wire, schema, work, rid, op, fresh, access)
        assert access.candidate.id == successor.id
        if stage == "review":
            assert (ticket.purpose, ticket.role) == ("protection_review", "read_only")
            return schema.model_validate(authority_review(wire).model_dump())
        assert (ticket.purpose, ticket.role) == ("task_repair", "author")
        return await normal_invoke(stage, wire, schema, work, rid, op, fresh, access=access)

    monkeypatch.setattr(engine.agent, "invoke", invoke_repair)
    monkeypatch.setattr(engine, "_candidate_environment", stop_at_environment)
    with launch.controller_lock(store.root):
        store.checkpoint(run, repair_key, {**permit, "task_scopes": {task.id: ["unrelated.py"]}})
        with pytest.raises(StateConflict, match="repair permit"):
            await engine._candidate_task(run, task, source.base, contract, context)
        assert store.get(run, writer_key) == writer and store.get(run, "invocation/" + operation) is None
        store.checkpoint(run, repair_key, permit)
        with pytest.raises(ReachedEnvironment):
            await engine._candidate_task(run, task, source.base, contract, context)
    assert store.get(run, "invocation/" + operation)["result"] == repair.model_dump()
    assert store.get(run, "rounds/T1")["round"] == repair_round
    assert test_file.read_bytes() == original and repaired_file.read_text() == replacement
    task_record = store.get(run, spec.operation)
    repaired = CandidateRef.model_validate(task_record["candidate"])
    data = candidates.record(repaired)
    assert data["status"] == "EXECUTION_AUTHORIZED"

    # Check the later dispatch independently of fixture environment execution.
    work = Path(repaired.source)
    access = WorkspaceAccess(mode="read_only", purpose="implementation_review", candidate=repaired, input_seal=repaired.seal)
    with source_identity_scope(repaired, data["spec"]["sensitive_paths"], data["placeholders"]):
        checks, source_hash = [{"exit_code": 0}], tree_hash(work)
        task_record.update(phase="tested", checks=checks, source_hash=source_hash)
        store.checkpoints(run, {spec.operation: task_record,
            consumer_key(task): {"phase": "pending", "checks": checks, "observation": digest(checks)}})
        op = spec.operation + "/candidate-review/" + digest([repaired.seal, task_record["observation_id"], repair_key])
        raw = {**task_record["request"], "review_kind": "implementation", "implementation": task_record["implementation"],
               "candidate_seal": repaired.seal, "checks": checks, "source_hash": source_hash,
               "verification_observation": {"checks_hash": digest(checks), "source_hash": source_hash}}
        wire, schema = engine._prepare_invocation_context("review", raw, ReviewResult, work, run, op, access)
        ticket = engine.agent.ordinary_ticket("review", wire, schema, work, run, op, True, access)
        assert (ticket.role, ticket.purpose) == ("read_only", "implementation_review")


@pytest.mark.parametrize("case", ["authority-completion", "authority-completion-negative",
                                  "authority-completion-slots-negative",
                                  "authority-completion-revision", "authority-completion-lines-negative",
                                  "authority-completion-reuse", "authority-completion-reuse-negative",
                                  "authority-completion-empty", "authority-completion-legacy-negative"])
async def test_ordinary_coverage_collects_only_missing_rows_and_replays(product, monkeypatch, case):
    from test_candidate_workspace import sealed

    from auto_agents_2.candidate_workspace import WorkspaceAccess, source_identity_scope
    from auto_agents_2.models import ReviewResult
    from auto_agents_2.ordinary_provider_ticket import coverage_source

    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    metadata = IntakeMetadata(summary="Original review assessment").model_dump()
    if case == "authority-completion-revision":
        from test_contract_reentry import rollback
        store.checkpoint(run, "clarify", metadata)
        rollback(engine, run, "clarify")
    candidates, spec = engine.authoring.candidates, make_spec(source)
    ref = sealed(candidates, candidates.create(spec, source.base), lambda work: None)
    candidates.precheck(ref)
    candidates.authorize_execution(ref)
    store.checkpoint(run, "candidate/clarify", {"spec": spec.model_dump(), "candidate": ref.model_dump(),
                                                "metadata": metadata, "phase": "sealed"})
    approved = not case.endswith("-negative")
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case=case)
    work, operation = Path(ref.source), "coverage-review/0"
    access = WorkspaceAccess(mode="read_only", purpose="coverage_review", candidate=ref, input_seal=ref.seal)
    data = candidates.record(ref)
    if case.startswith("authority-completion-reuse"):
        from auto_agents_2.review_authority import InvalidAuthorityReview
        def reject_old_response(rid, op, result, context, artifacts):
            assert op == operation
            raise InvalidAuthorityReview("previous_validator", result.model_dump())
        monkeypatch.setattr(engine.agent, "_validate_ordinary_review", reject_old_response)
    if case == "authority-completion-legacy-negative":
        from auto_agents_2.provider_failure import ProviderFailureFacts
        record = ProviderFailureFacts.record
        def legacy(self, **params):
            fact = record(self, **params)
            return {k: v for k, v in fact.items() if not k.startswith("stderr_")}
        monkeypatch.setattr(ProviderFailureFacts, "record", legacy)
    async def review():
        return await engine._invoke("coverage_review", {"assessment": metadata, "candidate_seal": ref.seal},
            ReviewResult, work, run, operation, fresh=True, workspace_access=access)
    with (launch.controller_lock(store.root), coverage_source(store, ref, operation),
          source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"])):
        if case == "authority-completion-slots-negative":
            from auto_agents_2.review_completion import ReviewCompletionStopped, Session
            save = Session.save
            def legacy_save(self, previous, updated):
                updated.pop("disposition_feedback", None)
                save(self, previous, updated)
            with monkeypatch.context() as patch:
                patch.setattr("auto_agents_2.response_fields.VERSION", 2)
                patch.setattr(Session, "save", legacy_save)
                with pytest.raises(ReviewCompletionStopped, match="连续两轮"):
                    await review()
            with store.connect() as db:
                key, = store.checkpoint_keys_db(db, run, prefix="authority-review-completion/")
            stopped = store.get(run, key)
            assert stopped["no_progress"] == 2 and stopped["round"] == 4
            assert not stopped["dispositions"] and len(stopped["disputed"]) == 1
            assert len(stopped["items"]) == len(stopped["credited"])
            occupied = "infra/" + key + "/round/4/" + alias
            store.checkpoint(run, occupied, {"pending": True})
            with pytest.raises(StateConflict):
                await review()
            assert store.get(run, key) == stopped
            store.checkpoint(run, occupied, None)
        if case == "authority-completion-empty":
            from auto_agents_2.review_completion import ReviewCompletionStopped
            for _ in range(2):
                with pytest.raises(ReviewCompletionStopped, match="完整重审"):
                    await review()
            assert len([event for event in store.events(run) if event["kind"] == "agent.started"]) == 2
            return
        if case == "authority-completion-legacy-negative" and kind != "codex":
            with pytest.raises(StateConflict, match="标准错误"):
                await review()
            return
        result = await review()
        assert result.approved == approved
        assert bool(result.findings) != approved
        inv = store.get(run, "invocation/" + operation)
        state = store.get(run, inv["completion"])
        assert len(state["items"]) == len(result.authority.coverage)
        if case == "authority-completion-slots-negative":
            assert state["round"] == 5 and state["disposition_retry_round"] == 4
            assert state["items"] == stopped["items"]
            assert stopped["observations"].items() <= state["observations"].items()
            assert next(iter(state["dispositions"].values()))["evidence_refs"] == ["candidate"]
            assert not result.approved
        elif case == "authority-completion-revision":
            assert state["round"] == 2 and result.authority.revision_dispositions == []
            assert state["revision_feedback"] == {"previous_dispositions": []}
        elif case.startswith("authority-completion-reuse"):
            assert state["reused_original"] and state["round"] == 1
            assert len([event for event in store.events(run) if event["kind"] == "agent.started"]) == 1
        elif case in {"authority-completion-lines-negative", "authority-completion-legacy-negative"}:
            assert state["round"] == 2 and len(state["dispositions"]) == 1
            assert bool(state.get("legacy_stderr")) == (case == "authority-completion-legacy-negative")
        else:
            assert state["full_review"]
            assert len(state["items"]) == state["round"] - 1
        assert store.get(run, "provider-result/" + operation) is None
        assert (await review()) == result
        child = next(k for k in state["observations"] if k.startswith("provider-cleanup/") or k == state["source"])
        store.checkpoint(run, child, {})
        with pytest.raises(StateConflict):
            await review()


@pytest.mark.parametrize("reselect", [False, True])
async def test_architecture_completion_replays_after_sealed_phase_records_review(product, monkeypatch, reselect):
    import asyncio

    from test_candidate_workspace import sealed

    from auto_agents_2.candidate_workspace import CandidateSpec, source_identity_scope
    from auto_agents_2.models import DocumentMetadata
    from auto_agents_2.ordinary_coverage_recovery import verify_cached_design

    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    spec = CandidateSpec.for_run(store, run=run, generation=1, allowed_paths=["docs/aa2/design.md"],
                                 stage="design", purpose="architecture", operation="design")
    candidates = engine.authoring.candidates
    def write(work):
        path = work / "docs/aa2/design.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("A fixture architecture")
    ref = sealed(candidates, candidates.create(spec, source.base), write)
    candidates.precheck(ref)
    candidates.authorize_execution(ref)
    data = candidates.record(ref)
    document = DocumentMetadata(summary="Fixture architecture")
    phase = {"spec": spec.model_dump(), "candidate": ref.model_dump(), "phase": "sealed", "request": {},
             "metadata": document.model_dump()}
    store.checkpoint(run, "candidate/design", phase)
    operation = "design/review/" + ref.seal["hash"]
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="authority-completion")
    with (launch.controller_lock(store.root),
          source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"])):
        if reselect:
            save = store.checkpoints
            def pause(rid, updates, **kwargs):
                save(rid, updates, **kwargs)
                if any(name.startswith("provider-result/authority-review-completion/") for name in updates):
                    raise asyncio.CancelledError("raw architecture contribution")
            with monkeypatch.context() as patch:
                patch.setattr(store, "checkpoints", pause)
                with pytest.raises(asyncio.CancelledError, match="raw architecture contribution"):
                    await engine._independent_design_review(run, ref, document, {}, operation)
            cfg = engine.config.load()
            cfg.providers[alias].extra_args = ["--model", "next-architecture-model"]
            write_json(engine.config.path, cfg.model_dump(mode="json"))
        result = await engine._independent_design_review(run, ref, document, {}, operation)
        assert result.approved
        saved = store.get(run, "invocation/" + operation)
        pending = {**phase, "review": result.model_dump(), "review_artifact": saved["artifact"]}
        store.checkpoint(run, "candidate/design", pending)
        if reselect:
            cfg.efforts["review"] = "deep"
            write_json(engine.config.path, cfg.model_dump(mode="json"))
            state = store.get(run, saved["completion"])
            starts = [event["data"] for event in store.events(run) if event["kind"] == "agent.started"]
            assert len(starts) == state["round"]
            for event in starts[1:]:
                assert state["round_selections"][event["operation"]]["selection"] == event["config_hash"]
        assert verify_cached_design(engine, run, ref, document, pending) is None
        candidates.retain_gate(ref, "design_review", [saved["artifact"]], passed=True)
        assert verify_cached_design(engine, run, ref, document, pending)


async def test_preview_supplements_every_missing_mapping_under_its_existing_permit(product, monkeypatch):
    from test_candidate_workspace import sealed
    from test_recovery_contracts import plan

    from auto_agents_2.preview_evidence import PreviewEvidence
    from auto_agents_2.preview_review_completion import compare
    from auto_agents_2.recovery import FailureRecord
    from auto_agents_2.workspace import tree_hash

    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    candidates = engine.authoring.candidates
    spec = make_spec(source, implementation=True)
    ref = sealed(candidates, candidates.create(spec, source.base), lambda _: None)
    candidates.precheck(ref)
    candidates.authorize_execution(ref)
    work, task_key = Path(ref.source), "develop/task/T1"
    draft = plan()
    task = next(row for row in draft.tasks if row.id == "T1")
    failure = FailureRecord.create(kind="checks", component="preview", origin_id=task.id, task_id=task.id,
                                  step="preview", obligations=[], evidence_refs=[])
    actions = [{"action": "click", "selector": "#" + x} for x in ("a", "b", "c")]
    current = {"preview_hash": digest(actions), "preview": {"actions": actions}}
    contracts = {"current": current, "chain": [current]}
    binding = {"contracts_hash": digest(contracts), "approval": {"identity": "fixture"}}
    permit_key = "recovery/permits/fixture-preview"
    key = "recovery/preview-rechecks/" + digest(permit_key)
    store.checkpoints(run, {task_key: {"workspace": str(work), "candidate": ref.model_dump()},
        "plan": draft.model_dump(), "recovery/active": {"permit": permit_key, "failure": failure.model_dump()},
        key: {"binding": binding, "phase": "comparing"}, permit_key: {"phase": "started",
        "action": {"action": "preview_recheck", "task_ids": [task.id], "failure_id": failure.id},
        "task_scopes": {task.id: task.allowed_paths}, "source_hash": tree_hash(work), "plan_hash": digest(draft.model_dump()),
        "preview_binding": binding}})
    service = PreviewEvidence(engine)
    monkeypatch.setattr(service, "binding", lambda *_: binding)
    monkeypatch.setattr(service, "contracts", lambda *_: contracts)
    def authorize(rid, key, *, expected=None, db=None):
        if key is None:
            return None
        assert key == permit_key and expected == {"preview_recheck"}
        return store.checkpoint_get_db(db, rid, key)
    monkeypatch.setattr(engine.recovery_policy, "validate_consumption", authorize)
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="authority-completion")
    request = {"preview_contracts": contracts, "review_kind": "preview_contract", "task": task.model_dump(),
               "feedback": failure.model_dump(), "project": {}}
    with launch.controller_lock(store.root):
        result = await compare(service, run, work, draft, task, failure, permit_key, key, request)
        assert service.comparison_valid(result, contracts)
        saved = store.get(run, "invocation/" + key + "/comparison")
        progress = store.get(run, saved["completion"])
        assert len(progress["mappings"]) == 3 and progress["round"] == 4


async def test_protected_change_completion_records_gate_only_after_join(product, monkeypatch):
    from test_candidate_workspace import sealed

    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    candidates, spec = engine.authoring.candidates, make_spec(source, implementation=True)
    def change(work):
        (work / "tests").mkdir(exist_ok=True)
        (work / "tests/test_change.py").write_text("def test_placeholder():\n    assert True\n")
    ref = sealed(candidates, candidates.create(spec, source.base), change)
    precheck = candidates.precheck(ref)
    assert candidates.artifacts.json(precheck)["protected_paths"]
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="authority-completion")
    with launch.controller_lock(store.root):
        await engine.authoring.review_protection(ref, {"project": {}, "purpose": "preserve existing assertions"})
    saved = store.get(run, "invocation/candidate-protection/" + ref.id + "/" + ref.seal["hash"])
    assert saved["completion"] and saved["result"]["approved"]
    assert candidates.record(ref)["status"] == "EXECUTION_AUTHORIZED"


async def test_historical_allocation_supplements_proposal_and_independent_assessment(product, monkeypatch):
    from test_candidate_intake import publish
    from auto_agents_2 import clause_migration
    from auto_agents_2.candidate_workspace import CandidateSpec

    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="allocation-completion")
    work = engine.workspaces.allocate(run, "integration", source.base)
    context = {"raw_requirements": engine.artifacts.read(store.get(run, "capture")["artifact"]),
               "submitted_answers": [], "project": engine.contexts.build(work)}
    new_spec = CandidateSpec.for_run
    def historical_spec(*args, **kwargs):
        # Exercise the real pre-schedule contract before independently migrating it.
        for name in ("acceptance_schedule", "intake_evidence", "intake_crosscheck", "intake_plan"):
            kwargs["contracts"].pop(name, None)
        return new_spec(*args, **kwargs)
    with launch.controller_lock(store.root):
        with monkeypatch.context() as legacy:
            legacy.setattr(CandidateSpec, "for_run", historical_spec)
            metadata = await engine._candidate_intake(run, work, context)
        review = await engine._candidate_intake_review(run, metadata, context, 0)
        publish(engine, run, metadata, review)
        engine._handoff_intake(run, work, metadata)
        spec = metadata.model_dump()
        await clause_migration.ensure(engine, run, spec)
        await clause_migration.ensure(engine, run, spec)
        assert {r["requirement_id"] for r in clause_migration.schedule(store, run, spec)} == {"R1", "R2", "R3"}
        for part in ("propose", "check"):
            original = clause_migration.slot(spec) + "/" + part
            assert store.get(run, original + "/completion")["round"] == 3
            assert store.get(run, "invocation/" + original + "/completed-response")
            assert store.get(run, "provider-result/" + original)["attempt"]


@pytest.mark.parametrize("reselect", [False, True])
async def test_author_metadata_resumes_with_two_separately_verified_fields(product, monkeypatch, reselect):
    import asyncio

    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="metadata-multifield")
    work = engine.workspaces.allocate(run, "integration", source.base)
    context = {"raw_requirements": engine.artifacts.read(store.get(run, "capture")["artifact"]),
               "submitted_answers": [], "project": engine.contexts.build(work)}
    save = store.checkpoints

    def interrupt_after_contribution(run_id, updates, **kwargs):
        save(run_id, updates, **kwargs)
        if any(k.startswith("metadata-completion/") and v["round"] == 2 for k, v in updates.items()):
            raise asyncio.CancelledError("fixture pause after the first field was validated")

    with launch.controller_lock(store.root):
        with monkeypatch.context() as crash:
            crash.setattr(store, "checkpoints", interrupt_after_contribution)
            with pytest.raises(asyncio.CancelledError):
                await engine._candidate_intake(run, work, context)
        with store.connect() as db:
            key, = store.checkpoint_keys_db(db, run, prefix="metadata-completion/")
        progress = store.get(run, key)
        assert progress["items"]["summary"] == "Metadata retained across both rounds"
        assert "acceptance_schedule" not in progress["items"]
        assert store.get(run, "clarify") is None
        first = store.get(run, "infra/" + key + "/round/1/" + alias)
        assert first["role"] == "read_only" and first["pending"]
        assert store.get(run, "provider-result/" + key + "/round/1") is None
        if reselect:
            config = engine.config.load()
            config.providers[alias].extra_args = ["--model", "new-metadata-fixture"]
            config.efforts["clarify"] = "balanced"
            write_json(engine.config.path, config.model_dump(mode="json"))
        metadata = await engine._candidate_intake(run, work, context)
        assert metadata.summary == progress["items"]["summary"] and len(metadata.acceptance_schedule) == 1
        assert (await engine._candidate_intake(run, work, context)) == metadata
        complete = store.get(run, key)
        assert complete["round"] == 3 and complete["result"]
        assert store.get(run, "infra/" + key + "/round/1/" + alias) == first
        with store.connect() as db:
            operations = [row[0] for row in db.execute(
                "SELECT json_extract(data,'$.operation') FROM events WHERE run_id=? AND kind='agent.started' ORDER BY seq",
                (run,))]
        assert operations == ["clarify/workspace/1", key + "/round/1", key + "/round/2"]


@pytest.mark.parametrize("valid_authority", [True, False])
async def test_readonly_branch_requires_original_review_authority(product, monkeypatch, valid_authority):
    from authority_review_fixtures import authority_review
    from test_candidate_workspace import sealed

    from auto_agents_2.candidate_workspace import WorkspaceAccess, source_identity_scope
    from auto_agents_2.models import ReviewResult
    from auto_agents_2.ordinary_provider_ticket import coverage_source
    from auto_agents_2.review_authority import InvalidAuthorityReview

    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    candidates, spec = engine.authoring.candidates, make_spec(source)
    ref = sealed(candidates, candidates.create(spec, source.base), lambda work: None)
    candidates.precheck(ref)
    candidates.authorize_execution(ref)
    metadata = IntakeMetadata(summary="original review assessment").model_dump()
    store.checkpoint(run, "candidate/clarify", {"spec": spec.model_dump(), "candidate": ref.model_dump(),
                                                "metadata": metadata, "phase": "sealed"})
    access = WorkspaceAccess(mode="read_only", purpose="coverage_review", candidate=ref, input_seal=ref.seal)
    work, stage, operation = Path(ref.source), "coverage_review", "coverage-review/0"
    data = candidates.record(ref)
    with (launch.controller_lock(store.root), coverage_source(store, ref, operation),
          source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"])):
        context, schema = engine._prepare_invocation_context(stage,
            {"assessment": metadata, "candidate_seal": ref.seal}, ReviewResult, work, run, operation, access)
        response = authority_review(context).model_dump(mode="json")
        if not valid_authority:
            response["authority"]["basis_hash"] = "0" * 64

        fixture_runtime(engine, alias, kind, monkeypatch, response=json.dumps(response),
                        case="success" if valid_authority else "legacy-stale-binding")
        built_in = dispatch._verified_adapter

        def checked_adapter(ticket, eff, policy, argv):
            assert ticket.role == "read_only" and policy.mounts[0].permission == "read"
            assert eff["model"] == "synthetic-selected-model" and "--model" in argv
            assert not any(row.permission == "write" and Path(row.source).is_relative_to(work)
                           for row in policy.mounts)
            if kind == "codex":
                assert "-s" not in argv  # Outer RO does not replace saved native policy.
            return built_in(ticket, eff, policy, argv)

        monkeypatch.setattr(dispatch, "_verified_adapter", checked_adapter)
        req = {"stage": stage, "context": context, "schema": schema, "workspace": work, "run": run,
               "operation": operation, "fresh": True, "access": access}
        if valid_authority:
            evidence = await call(engine.agent, req)
            assert evidence.approved
        else:
            with pytest.raises(InvalidAuthorityReview):
                await call(engine.agent, req)
    claim = store.get(run, "infra/" + operation + "/" + alias)
    inv = store.get(run, "invocation/" + operation)
    assert store.get(run, "candidate-cleanup/fixture-attempt") is None
    if valid_authority:
        assert claim["status"] == "completed" and inv["workspace_access"] == digest(access.model_dump())
    else:
        assert claim["pending"] is True and inv is None


def plan_review_case(product, monkeypatch, case, *, generation=1):
    from evidence_test_fixtures import evidence_plan, seed_requirements
    from test_candidate_workspace import sealed
    from test_recovery_contracts import plan

    from auto_agents_2.candidate_workspace import CandidateSpec, WorkspaceAccess, source_identity_scope
    from auto_agents_2.evidence_admission import admission_context
    from auto_agents_2.models import EvidencePlanReview, PlanMetadata

    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    candidates = engine.authoring.candidates
    spec = CandidateSpec.for_run(store, run=run, operation="plan", stage="plan", purpose="initial_plan",
                                generation=generation, allowed_paths=["docs/aa2/plan.md"])

    def write_plan(work):
        path = work / "docs/aa2/plan.md"
        path.parent.mkdir(parents=True)
        path.write_text("# Fixture plan" if generation == 1 else f"# Fixture plan revision {generation}")

    ref = sealed(candidates, candidates.create(spec, source.base), write_plan)
    candidates.precheck(ref)
    candidates.authorize_execution(ref)
    candidate_state = candidates.record(ref)
    if generation == 1:
        fixture_runtime(engine, alias, kind, monkeypatch, response="", case=case)
    else:
        store.update(run, replans=generation - 1)
    work, stage, operation = Path(ref.source), "review", "plan-review"
    draft = plan()
    seed_requirements(engine, run, draft)
    context = admission_context(lambda key: store.get(run, key))
    metadata = PlanMetadata.model_validate({**evidence_plan(draft, context).model_dump(exclude={"document"}),
        "output_protocol": spec.protocol, "document_refs": [candidates.document(ref, "docs/aa2/plan.md").model_dump()]
    }).model_dump()
    store.checkpoint(run, "candidate/plan", {"spec": spec.model_dump(), "phase": "sealed",
                                           "candidate": ref.model_dump(), "metadata": metadata})
    context.update(review_kind="plan", plan=metadata, project=engine.contexts.build(work),
                   candidate_seal=ref.seal, evidence_candidate_hash=digest(metadata))
    access = WorkspaceAccess(mode="read_only", purpose="plan_review", candidate=ref, input_seal=ref.seal)

    async def unexpected_question(*args, **kwargs):
        pytest.fail("The bounded, valid recovery decision unexpectedly went to the user")

    monkeypatch.setattr(engine, "_ask", unexpected_question)

    async def review():
        return await engine._invoke(stage, context, EvidencePlanReview, work, run, operation, fresh=True,
                                    interactive_retry=False, workspace_access=access)

    scope = source_identity_scope(ref, candidate_state["spec"]["sensitive_paths"], candidate_state["placeholders"])
    return engine, store, run, ref, candidate_state, scope, review


@pytest.mark.parametrize(("case", "prior_count"), [
    ("plan-response-resume", 0), ("plan-response-invalid-twice", 2),
])
async def test_native_plan_review_recovers_its_rejected_response(product, monkeypatch, case, prior_count):
    from auto_agents_2 import plan_review_completion
    from auto_agents_2.errors import RecoveryPathExhausted

    engine, store, run, ref, candidate_state, scope, review = plan_review_case(product, monkeypatch, case)
    _, _, alias, _, _ = product
    operation = "plan-review"
    counter = "proposal-recovery/count/proposal/" + digest(["review", operation])
    store.checkpoint(run, counter, prior_count)
    ticket = engine.agent.ordinary_ticket
    applies = plan_review_completion.applies
    monkeypatch.setattr(plan_review_completion, "applies", lambda *args: False)

    def interrupt_before_decision_dispatch(stage, *args, **kwargs):
        if stage == "decision":
            raise RuntimeError("Interrupted before the reserved decision could dispatch")
        return ticket(stage, *args, **kwargs)

    with launch.controller_lock(store.root), scope:
        with monkeypatch.context() as original:
            original.setattr(engine.agent, "ordinary_ticket", interrupt_before_decision_dispatch)
            with pytest.raises(RuntimeError, match="Interrupted before the reserved decision"):
                await review()
        with store.connect() as db:
            decision_key, = store.checkpoint_keys_db(db, run, prefix="decisions/requests/")
            proposal_key, = store.checkpoint_keys_db(db, run, prefix="proposal-recovery/requests/")
        stale = store.get(run, decision_key)
        rejected = store.get(run, proposal_key)
        parent = store.get(run, f"infra/{operation}/{alias}")
        assert stale["attempts"] == 1 and stale["pending"] is True
        assert rejected["authority_validation"]["code"] == "invalid_source_dispute_owner_or_method"
        assert store.get(run, "plan") is None and store.get(run, "invocation/" + operation) is None

        child = f"{operation}/response-retry/{prior_count + 1}"
        expected = [operation, decision_key + "/1", child]
        if case.endswith("invalid-twice"):
            for _ in range(2):
                with pytest.raises(RecoveryPathExhausted):
                    await review()
            assert store.get(run, proposal_key)["authority_rejections"] == 2
        else:
            result = await review()
            assert result.approved and (await review()) == result
            assert store.get(run, "invocation/" + operation)["recovered_from"] == child
        assert [event["data"]["operation"] for event in store.events(run)
                if event["kind"] == "agent.started"] == expected
        final = store.get(run, proposal_key)
        permit = store.get(run, final["permit"])
        assert permit["actor"] == "agent" and permit["phase"] == "completed"
        assert store.get(run, decision_key)["attempts"] == 1
        assert store.get(run, f"infra/{operation}/{alias}") == parent
        if case.endswith("invalid-twice"):
            monkeypatch.setattr(plan_review_completion, "applies", applies)
            result = await review()
            assert not result.approved and (await review()) == result
            assert store.get(run, proposal_key) == final and store.get(run, final["permit"]) == permit
            assert store.get(run, f"infra/{operation}/{alias}") == parent
            launched = [event["data"]["operation"] for event in store.events(run) if event["kind"] == "agent.started"]
            assert launched[:3] == expected and len(launched) == 4
            assert launched[-1].startswith("plan-review/completion/")
        assert engine.authoring.candidates.record(ref) == candidate_state and store.get(run, "plan") is None
        if case.endswith("invalid-twice"):
            original = store.get(run, "invocation/" + operation)
            cleanup_key = "provider-cleanup/" + parent["attempt"]
            cleanup = store.get(run, cleanup_key)
            error = StateConflict("Plan review still has a retained original dispatch")
            identity = digest([error.reason_code, error.phase, error.requirement.model_dump()])
            wait = store.request(run, "prerequisite/" + identity + "/0", error.requirement.prompt(), identity)
            other = store.request(run, "prerequisite/unrelated/0", "An unrelated prerequisite", "unrelated")
            for generation in (2, 3):
                _, _, _, successor, _, successor_scope, review_successor = plan_review_case(
                    product, monkeypatch, case, generation=generation)
                with successor_scope:
                    if generation == 2:
                        store.checkpoint(run, cleanup_key, {**cleanup, "outcome": "interrupted"})
                        with pytest.raises(StateConflict):
                            await review_successor()
                        assert not store.question(wait["id"])["superseded"]
                        assert store.get(run, "invocation/" + operation) == original
                        store.checkpoint(run, cleanup_key, cleanup)
                    assert (await review_successor()).approved
                current = store.get(run, "invocation/" + operation)
                assert current["generation"] == generation - 1 and current["candidate_seal"] == successor.seal
            archive = "invocation/" + operation + "/history/" + digest(original)
            assert store.get(run, archive) == original
            assert store.get(run, proposal_key) == final and store.get(run, final["permit"]) == permit
            assert store.get(run, f"infra/{operation}/{alias}") == parent
            assert store.question(wait["id"])["superseded"] and store.question(wait["id"])["answer"] is None
            assert not store.question(other["id"])["superseded"]
            launched = [event["data"]["operation"] for event in store.events(run) if event["kind"] == "agent.started"]
            assert len(launched) == 6 and len(set(launched)) == 6


@pytest.mark.parametrize("case", ["plan-response-progress", "plan-response-stalled", "plan-response-reselect"])
async def test_plan_review_only_rechecks_unverified_criteria(product, monkeypatch, case):
    import asyncio

    from auto_agents_2.plan_review_completion import INVOCATION, PREFIX, PlanReviewStopped

    reselect = case == "plan-response-reselect"
    engine, store, run, ref, candidate_state, scope, review = plan_review_case(
        product, monkeypatch, "plan-response-progress" if reselect else case)
    with launch.controller_lock(store.root), scope:
        if case.endswith("-stalled"):
            for _ in range(2):
                with pytest.raises(PlanReviewStopped, match="连续两轮"):
                    await review()
            assert store.get(run, INVOCATION) is None
        else:
            save = store.checkpoints

            def interrupt_after_raw_review(run, updates, **kwargs):
                save(run, updates, **kwargs)
                if any(name.startswith("provider-result/plan-review/completion/") for name in updates):
                    raise asyncio.CancelledError("Fixture interruption after the durable provider result")

            with monkeypatch.context() as interrupted:
                interrupted.setattr(store, "checkpoints", interrupt_after_raw_review)
                with pytest.raises(asyncio.CancelledError, match="durable provider result"):
                    await review()
            if reselect:
                config = engine.config.load()
                config.providers[config.active_provider].extra_args = ["--model", "new-plan-fixture", "--effort", "high"]
                write_json(engine.config.path, config.model_dump(mode="json"))
            result = await review()
            assert not result.approved and len(result.findings) == 1
            assert result.authority.findings[0].finding_index == 0
            assert (await review()) == result
        with store.connect() as db:
            key, = store.checkpoint_keys_db(db, run, prefix=PREFIX)
        saved = store.get(run, key)
        operations = [event["data"]["operation"] for event in store.events(run) if event["kind"] == "agent.started"]
        assert all(operation.startswith("plan-review/completion/") for operation in operations)
        if reselect:
            choices = [e["data"]["model"] for e in store.events(run) if e["kind"] == "agent.started"]
            assert choices == ["synthetic-selected-model"] + ["new-plan-fixture"] * (len(operations) - 1)
        # A retained blocker determines the aggregate; no extra verdict-only round.
        assert len(operations) == (3 if case.endswith("-stalled") else len(saved["items"]))
        assert engine.authoring.candidates.record(ref) == candidate_state and store.get(run, "plan") is None


@pytest.mark.parametrize(("kind", "flow"), [
    ("codex", "workflow"),
    ("antigravity", "workflow"),
    ("codex", "coverage-replan"),
    ("codex", "coverage-correction"),
    ("codex", "coverage-correction-twice"),
])
async def test_new_workflow_reaches_managed_author_and_independent_review_in_order(tmp_path, monkeypatch, kind, flow):
    import asyncio

    from auto_agents_2.config import ConfigStore
    from auto_agents_2.engine import WorkflowEngine
    from auto_agents_2.workspace import WorkspaceManager, git

    project = tmp_path / "disposable-project"
    project.mkdir()
    (project / "README.md").write_text("Baseline owned local fixture.")
    config = ConfigStore(project)
    config.initialize()
    WorkspaceManager(project).initialize()
    git(project, "add", "README.md")
    git(project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-m", "offline baseline")
    live = WorkflowEngine(project)
    baseline = git(project, "rev-parse", "HEAD")
    before = (project / "README.md").read_bytes()
    store = live.store
    fixture_runtime(live, kind, kind, monkeypatch, response="{}", case=flow)

    async def synthetic_preflight(*args, **kwargs):
        return {"version": 1, "ok": True, "checks": {}, "fixture": True}

    async def no_storage_change(*args, **kwargs):
        pass

    def forbidden(*args, **kwargs):
        pytest.fail("ordinary startup or dispatch entered a legacy native path")

    async def fail_on_prerequisite(run, error):
        failure = project.parent / "inert-driver-error"
        pytest.fail(f"Offline workflow hit an unexpected prerequisite: {error}; "
                    + (failure.read_text() if failure.exists() else "no inert driver error"))

    async def no_recovery_question(*args, **kwargs):
        pytest.fail("Offline workflow unexpectedly asked for recovery")

    monkeypatch.setattr(live, "_ask", no_recovery_question)
    monkeypatch.setattr(live, "_wait_prerequisite", fail_on_prerequisite)
    monkeypatch.setattr(live.toolchain, "check", synthetic_preflight)
    monkeypatch.setattr(live, "_storage_boundary", no_storage_change)
    for name in ("_legacy_effective", "_session_overlay", "_ensure_material_read"):
        monkeypatch.setattr(live.agent, name, forbidden)
    monkeypatch.setattr("auto_agents_2.transports.native_input_bytes", forbidden)
    _retain = live.authoring.candidates.retain_gate
    observed = []
    generation = 2 if flow == "coverage-replan" else 1
    correction = flow.startswith("coverage-correction")
    twice = flow == "coverage-correction-twice"
    original_review = f"coverage-review/{generation - 1}"
    review_operation = original_review + "/response-retry/1" if correction else original_review
    author_operation = f"clarify/workspace/{generation}"
    if (generation == 2 or correction) and not twice:
        save = store.checkpoints
        interrupted = []

        def crash_after_raw_review(run, values, **options):
            result = save(run, values, **options)
            if "provider-result/" + review_operation in values:
                assert not interrupted
                assert "ordinary_transport" in values["invocation/" + review_operation]
                first = store.get(run, "invocation/coverage-review/0")
                if correction:
                    assert first is None and store.get(run, "provider-result/coverage-review/0") is None
                    failed = store.get(run, "infra/coverage-review/0/" + kind)
                    cleanup = store.get(run, "provider-cleanup/" + failed["attempt"])
                    assert failed["pending"] and cleanup["outcome"] == "error"
                    assert not Path(cleanup["supervisor"]).exists()
                    interrupted.append((failed, cleanup))
                else:
                    assert first["result"]["approved"] is False
                    interrupted.append(first)
                raise asyncio.CancelledError("Offline fixture: stop after the managed review commit")
            return result

        monkeypatch.setattr(store, "checkpoints", crash_after_raw_review)

    def before_coverage_acceptance(ref, key, evidence, **kwargs):
        if key != "coverage_review":
            return _retain(ref, key, evidence, **kwargs)
        run = ref.run
        assert store.get(run, "candidate/clarify")["spec"]["generation"] == generation
        for operation, role in ((author_operation, "author"), (review_operation, "read_only")):
            inv = store.get(run, "invocation/" + operation)
            result = store.get(run, "provider-result/" + operation)
            claim = store.get(run, "infra/" + operation + "/" + kind)
            cleanup = store.get(run, "provider-cleanup/" + claim["attempt"])
            assert inv["provider_receipt"]["ordinary_transport"] == result["ordinary_transport"]
            assert claim["role"] == role and not claim["pending"] and claim["status"] == "completed"
            assert cleanup["outcome"] == "success" and not Path(cleanup["supervisor"]).exists()
            observed.append(operation)
        assert kwargs["passed"] is True
        assert store.get(run, "clarify") is None
        raise asyncio.CancelledError("Offline fixture: stop before coverage acceptance")

    monkeypatch.setattr(live.authoring.candidates, "retain_gate", before_coverage_acceptance)
    new = dict(requirements_text="Preserve the committed README in the disposable sample.", provider=kind)
    if twice:
        from auto_agents_2.errors import RecoveryPathExhausted

        result = await asyncio.wait_for(live.start(**new), timeout=50)
        run_id = result["id"]
        assert result["status"] == "PAUSED" and result["data"]["last_error"] == RecoveryPathExhausted.code
        assert not observed and store.get(run_id, "clarify") is None
        for operation in (original_review, review_operation):
            claim = store.get(run_id, "infra/" + operation + "/" + kind)
            cleanup = store.get(run_id, "provider-cleanup/" + claim["attempt"])
            assert claim["pending"] and cleanup["outcome"] == "error" and not Path(cleanup["supervisor"]).exists()
            assert store.get(run_id, "invocation/" + operation) is None
            assert store.get(run_id, "provider-result/" + operation) is None
        with store.connect() as db:
            slots = store.checkpoint_keys_db(db, run_id, prefix="infra/")
            assert len(slots) == 4  # Author, original review, decision, first retry; never a second.
            permit, = [store.get(run_id, key) for key in store.checkpoint_keys_db(db, run_id, prefix="recovery/permits/")]
            assert permit["phase"] == "completed" and permit["outcome"] == {"status": "invalid_structured_response"}
        assert git(project, "rev-parse", "HEAD") == baseline
        return
    if generation == 2 or correction:
        with pytest.raises(asyncio.CancelledError, match="stop after the managed review commit"):
            await asyncio.wait_for(live.start(**new), timeout=70)
        paused = store.current()
        assert paused["status"] == "PAUSED"
        assert paused["data"].get("replans", 0) == (0 if correction else 1)
        run_id = paused["id"]
        assert store.get(run_id, "invocation/" + review_operation)["ordinary_transport"]["logical_attempt"]
        with pytest.raises(asyncio.CancelledError, match="stop before coverage acceptance"):
            await asyncio.wait_for(live.start(run_id=run_id), timeout=35)
        assert store.current()["data"].get("replans", 0) == paused["data"].get("replans", 0)
        assert store.get(run_id, "author-sequence/clarify") == generation
        if correction:
            # Exercise completed-proposal replay too, with the actual ordinary
            # receipt and permit rather than only a cached result artifact.
            observed.clear()
            with pytest.raises(asyncio.CancelledError, match="stop before coverage acceptance"):
                await asyncio.wait_for(live.start(run_id=run_id), timeout=35)
            failed, cleanup = interrupted[0]
            assert store.get(run_id, "infra/coverage-review/0/" + kind) == failed
            assert store.get(run_id, "provider-cleanup/" + failed["attempt"]) == cleanup
            assert store.get(run_id, "provider-result/coverage-review/0") is None
            alias = store.get(run_id, "invocation/coverage-review/0")
            corrected = store.get(run_id, "invocation/" + review_operation)
            assert alias["recovered_from"] == review_operation
            assert alias["provider_receipt"] == corrected["provider_receipt"]
        else:
            assert store.get(run_id, "invocation/coverage-review/0") == interrupted[0]
            assert store.get(run_id, "provider-result/coverage-review/0")["ordinary_transport"] == (
                interrupted[0]["provider_receipt"]["ordinary_transport"])
        with store.connect() as db:
            attempts = [tuple(row) for row in db.execute(
                """SELECT json_extract(data,'$.operation') FROM events
                   WHERE run_id=? AND kind='agent.started' ORDER BY seq""", (run_id,))]
            assert len(attempts) == 4 and attempts[:2] == [("clarify/workspace/1",), ("coverage-review/0",)]
            assert attempts[-1] == (review_operation,)
            if correction:
                decision, = attempts[2]
                assert decision.startswith("decisions/requests/") and decision.endswith("/1")
                assert store.get(run_id, "invocation/" + decision)["result"]["selected_action"] == "recheck"
                permit, = [store.get(run_id, key) for key in store.checkpoint_keys_db(db, run_id, prefix="recovery/permits/")]
                assert permit["actor"] == "agent" and permit["phase"] == "completed" and permit["action"]["action"] == "recheck"
            else:
                assert attempts[2] == (author_operation,)
    else:
        with pytest.raises(asyncio.CancelledError, match="stop before coverage acceptance"):
            await asyncio.wait_for(live.start(**new), timeout=45)
    assert observed == [author_operation, review_operation]
    run = store.current()
    assert run["status"] == "PAUSED"
    assert store.get(run["id"], "clarify") is None and store.get(run["id"], "provider_research") is None
    assert git(project, "rev-parse", "HEAD") == baseline and (project / "README.md").read_bytes() == before


@pytest.mark.parametrize("case", ["prototype", "prototype-bad-basis"])
async def test_fresh_prototype_managed_review_needs_exact_browser_basis_and_still_needs_human(
        product, monkeypatch, case):
    from browser_fixtures import prototype_rows

    from auto_agents_2.candidate_workspace import current_execution
    from auto_agents_2.models import IntakeResult
    from auto_agents_2.prototype_review import InvalidPrototypeReview, PrototypeReview

    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    work = engine.workspaces.allocate(run, "integration", source.base)
    specification = IntakeResult(summary="UI", document="Show the fixture.", frontend=True)
    store.checkpoints(run, {"baseline": source.base, "clarify": specification.model_dump()})
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case=case)
    operation = "prototype-review"
    browser, human, observed = [], [], []
    requests = []

    class StopBeforeProposalRecovery(Exception):
        pass

    async def inspect_browser(directory, output, actions):
        binding = current_execution()
        assert binding and directory == Path(binding.candidate.source) / "design/prototypes"
        browser.append(binding.candidate)
        return prototype_rows(directory, actions, engine.artifacts)

    async def ensure_browser(*args):
        assert current_execution()

    async def ask(question):
        assert question["key"] == "prototype-approval"
        assert browser and observed == ["author", "read_only"]
        assert store.get(run, "prototype") is None
        assert store.get(run, "prototype/pending")["review"]["approved"]
        assert store.get(run, "invocation/" + operation)["result"]["approved"]
        human.append(question["id"])
        return "1"

    monkeypatch.setattr(engine, "_ensure_browser", ensure_browser)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", inspect_browser)
    monkeypatch.setattr(engine, "question_handler", ask)
    original_invoke = engine.agent.invoke

    async def observe(stage, context, schema, workspace, rid, key, fresh, *, access):
        args = (stage, context, schema, workspace, rid, key, fresh, access)
        ticket = engine.agent.ordinary_ticket(*args)
        observed.append(ticket.role)
        if key == operation:
            assert schema is PrototypeReview and ticket.producer == "prototype/pending"
            assert browser and access.candidate == browser[0]
            assert not access.lease and ticket.purpose == "prototype_review"
            assert "controller_review_basis" not in context
            assert ticket.source_seal == digest(access.candidate.seal)
            assert store.get(run, "prototype") is None
            with store.connect() as db:
                assert ticket.owns_db(store, db)
            for changed in ({**context, "controller_browser_report": None},
                            {**context, "extra_input": "unowned"},
                            {**context, "prototype_review_basis": {}}):
                with pytest.raises(PolicyViolation):
                    engine.agent.ordinary_ticket(stage, changed, schema, workspace, rid, key, fresh, access)
            with pytest.raises(PolicyViolation):
                engine.agent.ordinary_ticket(stage, context, schema, workspace, rid, key + "/refresh", fresh, access)
            for checkpoint in ("ui_design/brief", "clarify_context", "prototype_browser_report"):
                original = store.get(run, checkpoint)
                store.checkpoint(run, checkpoint, {"fixture": "concurrent authority or browser evidence change"})
                with store.connect() as db:
                    assert not ticket.owns_db(store, db)
                with pytest.raises(PolicyViolation):
                    engine.agent.ordinary_ticket(*args)
                store.checkpoint(run, checkpoint, original)
            requests.append(args)
        if key == operation and case == "prototype-bad-basis":
            with pytest.raises(InvalidPrototypeReview, match="stale_review_binding") as failure:
                await original_invoke(*args[:-1], access=access)
            record = engine.artifacts.json(failure.value.details["response_ref"])
            assert record["response"]["basis_hash"] == "0" * 64
            assert record["basis"] == context["prototype_review_basis"]
            raise StopBeforeProposalRecovery
        return await original_invoke(*args[:-1], access=access)

    monkeypatch.setattr(engine.agent, "invoke", observe)

    async def prepare():
        return await engine._prepare_prototype(run, work, specification, specification.model_dump(), {},
                                               "Show the fixture.", frozen_design_candidates=[])

    with launch.controller_lock(store.root):
        if case == "prototype":
            document, _ = await prepare()
        else:
            with pytest.raises(StopBeforeProposalRecovery):
                await prepare()

    assert observed == ["author", "read_only"] and len(browser) == 1
    with pytest.raises(PolicyViolation):
        engine.agent.ordinary_ticket(*requests[0])
    for name, role in (("prototype/workspace/1", "author"), (operation, "read_only")):
        claim = store.get(run, "infra/" + name + "/" + alias)
        cleanup = store.get(run, "provider-cleanup/" + claim["attempt"])
        assert claim["role"] == role and cleanup["command_pid"] > 0
        assert not Path(cleanup["supervisor"]).exists()
        success = role == "author" or case == "prototype"
        inv = store.get(run, "invocation/" + name)
        result = store.get(run, "provider-result/" + name)
        if success:
            assert not claim["pending"] and inv["provider_receipt"]["ordinary_transport"] == result["ordinary_transport"]
        else:
            assert claim["pending"] and inv is None and result is None
    pending = store.get(run, "prototype/pending")
    if case == "prototype":
        assert human and document.output_protocol == "workspace-files-v1" and pending["integrated"]
        assert store.get(run, "prototype_approval")["human"]["question_id"] == human[0]
    else:
        assert not human and "review" not in pending
        assert store.get(run, "prototype") is None and store.get(run, "prototype_approval") is None


@pytest.mark.parametrize("case", ["prototype-correction", "prototype-correction-twice", "prototype-correction-stalled",
                                  "prototype-correction-reconnect", "prototype-correction-refusal"])
async def test_managed_prototype_coverage_correction_preserves_the_candidate(product, monkeypatch, case):
    from browser_fixtures import prototype_rows

    from auto_agents_2 import ordinary_coverage_recovery, prototype_review_completion
    from auto_agents_2.candidate_workspace import current_execution
    from auto_agents_2.engine import Replan
    from auto_agents_2.errors import ControllerContractError, PrototypeBrowserError, ProviderError
    from auto_agents_2.models import IntakeResult

    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    work = engine.workspaces.allocate(run, "integration", source.base)
    specification = IntakeResult(summary="UI", document="Show the fixture.", frontend=True)
    store.checkpoints(run, {"baseline": source.base, "clarify": specification.model_dump()})
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case=case)
    browser, human = [], []
    inherited = case == "prototype-correction"
    legacy_error = case.endswith(("reconnect", "refusal"))
    if legacy_error and kind != "codex":
        pytest.skip("The saved failing native event uses the Codex protocol")

    async def inspect_browser(directory, output, actions):
        ref = current_execution().candidate
        browser.append(ref)
        rows = prototype_rows(directory, actions, engine.artifacts)
        if inherited and len(browser) == 1:
            rows[0].update(errors=["Wrong title"], actions=[], failed_action=actions[0].model_dump())
            raise PrototypeBrowserError("Wrong title", rows[:1], failure_kind="prototype_text_mismatch")
        return rows

    async def ensure_browser(*_):
        assert current_execution()

    async def ask(question):
        assert question["key"] == "prototype-approval"
        assert store.get(run, "prototype") is None
        human.append(question["id"])
        return "1"

    async def prepare():
        return await engine._prepare_prototype(run, work, specification, specification.model_dump(), {},
                                               "Show the fixture.", frozen_design_candidates=[])

    def started():
        with store.connect() as db:
            return [row[0] for row in db.execute(
                "SELECT json_extract(data,'$.operation') FROM events WHERE run_id=? AND kind='agent.started' ORDER BY seq",
                (run,))]

    monkeypatch.setattr(engine, "_ensure_browser", ensure_browser)
    monkeypatch.setattr(engine, "question_handler", ask)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", inspect_browser)
    with launch.controller_lock(store.root):
        if inherited:
            with pytest.raises(Replan) as failure:
                await prepare()
            engine._controller_replan(run, failure.value)
            await engine._resume_replan(run)
        # Recreate the old stop after the decision request was frozen, before managed launch.
        with monkeypatch.context() as old:
            old.setattr(ordinary_coverage_recovery, "prototype_review", lambda *_: False)
            with pytest.raises(ControllerContractError) as stopped:
                await prepare()
        assert stopped.value.reason_code == "decision_registration"
        before = started()
        operation = before[-1]
        assert operation.startswith("prototype-review")
        pending = store.get(run, "prototype/pending")
        assert pending["candidate"] == browser[-1].model_dump() and "review" not in pending
        frozen_report = pending["report"]
        with store.connect() as db:
            decision_key, = store.checkpoint_keys_db(db, run, prefix="decisions/requests/")
            proposal_key, = store.checkpoint_keys_db(db, run, prefix="proposal-recovery/requests/")
        rejected = store.get(run, proposal_key)
        assert rejected["phase"] == "rejected" and "permit" not in rejected
        assert store.get(run, decision_key)["attempts"] == 1
        assert store.get(run, "infra/" + decision_key + "/1/" + alias) is None

        retry = operation + "/response-retry/1"
        if inherited:
            checkpoint = store.checkpoint

            def pause_before_review(run_id, key, value, **kwargs):
                if key == "prototype/pending" and "review" in value:
                    raise RuntimeError("pause before consuming corrected review")
                return checkpoint(run_id, key, value, **kwargs)

            with monkeypatch.context() as paused:
                paused.setattr(store, "checkpoint", pause_before_review)
                with pytest.raises(RuntimeError, match="pause before consuming corrected review"):
                    await prepare()
            assert store.get(run, proposal_key)["phase"] == "completed"
            assert not human and "review" not in store.get(run, "prototype/pending")
            assert store.get(run, "invocation/" + operation)["recovered_from"] == retry
            assert store.get(run, "prototype/pending")["report"] == frozen_report
            await prepare()
            assert human and store.get(run, "prototype/pending")["integrated"]
        elif legacy_error:
            with monkeypatch.context() as old:
                old.setattr(prototype_review_completion, "normalize_observations", lambda reply, _: reply)
                from auto_agents_2.review_completion import ReviewCompletionStopped
                with pytest.raises(ReviewCompletionStopped, match="回执"):
                    await prepare()
            key = "prototype-review-completion/" + proposal_key.rsplit("/", 1)[-1]
            first = store.get(run, "invocation/" + key + "/round/1")
            failed_key = "infra/" + key + "/round/2/" + alias
            failed = store.get(run, failed_key)
            assert failed["pending"] and store.get(run, "provider-cleanup/" + failed["attempt"])["status"] == "cleaned"
            assert store.get(run, key)["no_progress"] == 1
            if case.endswith("-refusal"):
                with pytest.raises(ReviewCompletionStopped, match="原生拒绝"):
                    await prepare()
                assert not human and "review" not in store.get(run, "prototype/pending")
            else:
                await prepare()
                assert human and store.get(run, "prototype/pending")["integrated"]
                assert store.get(run, key)["replayed_round"] == 1
            assert store.get(run, failed_key) == failed
            assert store.get(run, "invocation/" + key + "/round/1") == first
        elif case.endswith("-stalled"):
            from auto_agents_2.review_completion import ReviewCompletionStopped
            for _ in range(2):
                with pytest.raises(ReviewCompletionStopped, match="连续两轮"):
                    await prepare()
            assert not human and "review" not in store.get(run, "prototype/pending")
        else:
            await prepare()
            assert human and store.get(run, "prototype/pending")["integrated"]
            assert store.get(run, proposal_key)["authority_rejections"] == 2
            assert store.get(run, "invocation/" + operation) is None

    expected = [*before, decision_key + "/1", retry]
    if not inherited:
        expected.append("prototype-review-completion/" + proposal_key.rsplit("/", 1)[-1] + "/round/1")
        if case.endswith("-stalled") or legacy_error:
            expected.append(expected[-1].removesuffix("/1") + "/2")
    assert started() == expected
    assert len(browser) == (2 if inherited else 1)
    assert store.get(run, "prototype/pending")["report"] == frozen_report
    assert store.get(run, "provider-result/" + operation) is None


@pytest.mark.parametrize("mode", ["new", "legacy", "legacy-refails", "legacy-reselect"])
async def test_prototype_disposition_feedback_and_resume_preserve_rejection(product, monkeypatch, mode):
    from browser_fixtures import prototype_rows

    from auto_agents_2 import prototype_review_completion
    from auto_agents_2.candidate_workspace import current_execution
    from auto_agents_2.engine import Replan
    from auto_agents_2.models import IntakeResult, Requirement
    from auto_agents_2.review_completion import ReviewCompletionStopped

    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    work = engine.workspaces.allocate(run, "integration", source.base)
    specification = IntakeResult(summary="UI", document="Keep the fixture control visible.", frontend=True,
        requirements=[Requirement(id="FR-02", description="Show the control", acceptance=["Demonstrate the control"])])
    store.checkpoints(run, {"baseline": source.base, "clarify": specification.model_dump()})
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="prototype-correction-dispositions-" + mode)
    browser = []

    async def inspect_browser(directory, output, actions):
        browser.append(current_execution().candidate)
        return prototype_rows(directory, actions, engine.artifacts)

    async def ensure_browser(*_):
        assert current_execution()

    async def prepare():
        return await engine._prepare_prototype(run, work, specification, specification.model_dump(), {},
                                               "Show the fixture.", frozen_design_candidates=[])

    monkeypatch.setattr(engine, "_ensure_browser", ensure_browser)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", inspect_browser)
    with launch.controller_lock(store.root):
        if mode != "new":
            save = prototype_review_completion.completion.save

            def save_legacy(store, run, key, previous, state, **kwargs):
                if previous is None:
                    state.pop("disposition_feedback")
                return save(store, run, key, previous, state, **kwargs)

            with monkeypatch.context() as legacy:
                legacy.setattr(prototype_review_completion.completion, "save", save_legacy)
                legacy.setattr(prototype_review_completion, "retry_legacy_dispositions", lambda *_: None)
                with pytest.raises(ReviewCompletionStopped, match="连续两轮"):
                    await prepare()
            with store.connect() as db:
                key, = store.checkpoint_keys_db(db, run, prefix="prototype-review-completion/")
            stopped = store.get(run, key)
            report = store.get(run, "prototype/pending")["report"]
            assert stopped["round"] == 4 and stopped["no_progress"] == 2
            assert len(stopped["disputed"]) == 1 and not stopped["dispositions"]
            assert len(stopped["items"]) == 4 and len(stopped["visuals"]) == 4

        if mode == "legacy-reselect":
            config = engine.config.load()
            config.providers[alias].extra_args = ["--model", "new-prototype-fixture"]
            write_json(engine.config.path, config.model_dump(mode="json"))
        if mode.endswith("-refails"):
            for _ in range(2):
                with pytest.raises(ReviewCompletionStopped):
                    await prepare()
            result = store.get(run, key)
            assert result["stopped"] and "result" not in result
        else:
            with pytest.raises(Replan) as rejection:
                await prepare()
            assert rejection.value.diagnostic == "prototype_review_defect"
            review = store.get(run, "prototype/pending")["review"]
            assert review["approved"] is False
            assert [f["criterion_id"] for f in review["findings"]] == ["specification:document"]
            assert len(review["coverage"]) == 4 and len(review["visual_assessment"]) == 4
            assert store.get(run, "prototype_approval") is None
        if mode != "new":
            final = store.get(run, key)
            assert final["round"] == 5 and final["disposition_retry_round"] == 4
            assert final["items"] == stopped["items"] and final["visuals"] == stopped["visuals"]
            assert stopped["observations"].items() <= final["observations"].items()
            assert store.get(run, "prototype/pending")["report"] == report
    assert len(browser) == 1


@pytest.mark.parametrize("case", ["prototype-slots-missing", "prototype-scheduled", "prototype-scheduled-resume",
                                  "prototype-scheduled-refusal", "prototype-scheduled-partial"])
async def test_prototype_answer_positions_fill_later_clauses_and_supplement_only_the_missing_answer(product, monkeypatch, case):
    from browser_fixtures import prototype_rows

    from auto_agents_2.acceptance_clauses import AcceptanceClause, criteria
    from auto_agents_2.models import IntakeResult, Requirement
    from auto_agents_2 import prototype_review_completion
    from auto_agents_2.review_completion import ReviewCompletionStopped

    engine, source, alias, kind, _ = product
    failed_child = case.endswith(("-refusal", "-resume"))
    if failed_child and kind != "codex":
        pytest.skip("The failed native event fixture uses the Codex protocol")
    if case.startswith("prototype-scheduled"):
        monkeypatch.setattr("auto_agents_2.prototype_review_slots.present", lambda *_: None)
    store, run = engine.store, source.run
    work = engine.workspaces.allocate(run, "integration", source.base)
    specification = IntakeResult(summary="UI", document="Show the fixture.", frontend=True,
        requirements=[Requirement(id="FR-17", description="Verify the outbound request", acceptance=["Check actual request"])])
    accepted = {**specification.model_dump(), "acceptance_schedule": [AcceptanceClause(
        key="request", requirement_id="FR-17", acceptance_index=0, behavior="Check actual request",
        source_ref="specification", quote="Check actual request", owner="verify", due="verify", evidence="execution").model_dump()]}
    deferred, = criteria(accepted, "prototype", prototype=True)
    store.checkpoints(run, {"baseline": source.base, "clarify": accepted})
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case=case)
    browser_calls, approvals = [], []

    async def inspect_browser(directory, output, actions):
        browser_calls.append(directory)
        return prototype_rows(directory, actions, engine.artifacts)

    async def approve(question):
        approvals.append(question["key"])
        return "1"

    async def ensure_browser(*_):
        pass

    monkeypatch.setattr(engine, "_ensure_browser", ensure_browser)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", inspect_browser)
    monkeypatch.setattr(engine, "question_handler", approve)
    async def prepare():
        await engine._prepare_prototype(run, work, specification, accepted, {}, "Show the fixture.",
                                        frozen_design_candidates=[])
    with launch.controller_lock(store.root):
        if failed_child:
            with monkeypatch.context() as old:
                old.setattr(prototype_review_completion, "complete_scheduled", lambda *_: None)
                with pytest.raises(ReviewCompletionStopped):
                    await prepare()
            with store.connect() as db:
                key, = store.checkpoint_keys_db(db, run, prefix="prototype-review-completion/")
            before = store.get(run, key)
            child = key + "/round/1"
            claim_key = "infra/" + child + "/" + alias
            claim = store.get(run, claim_key)
            assert claim["pending"] and before["round"] == 1 and not approvals
            if case.endswith("-refusal"):
                with pytest.raises(ReviewCompletionStopped, match="拒绝"):
                    await prepare()
                assert store.get(run, key) == before and store.get(run, claim_key) == claim
                assert len(browser_calls) == 1 and not approvals
                return
            cleanup_key = "provider-cleanup/" + claim["attempt"]
            cleanup = store.get(run, cleanup_key)
            store.checkpoint(run, cleanup_key, {**cleanup, "input_identity": "different-input"})
            with pytest.raises(ReviewCompletionStopped):
                await prepare()
            assert store.get(run, key) == before and not approvals
            store.checkpoint(run, cleanup_key, cleanup)

            import asyncio
            save = store.checkpoints

            def interrupt_after_completion(rid, updates, **kwargs):
                saved = save(rid, updates, **kwargs)
                if updates.get(key, {}).get("result"):
                    raise asyncio.CancelledError("local completion persisted")
                return saved

            with monkeypatch.context() as interrupted:
                interrupted.setattr(store, "checkpoints", interrupt_after_completion)
                with pytest.raises(asyncio.CancelledError, match="local completion persisted"):
                    await prepare()
            assert not approvals and store.get(run, key)["result"]
        await prepare()
    with store.connect() as db:
        key, = store.checkpoint_keys_db(db, run, prefix="prototype-review-completion/")
    state = store.get(run, key)
    review = engine.artifacts.json(state["result"])
    coverage = {row["criterion_id"]: row for row in review["coverage"]}
    assert review["approved"]
    if case == "prototype-slots-missing":
        assert state["round"] == 2
    else:
        assert state["scheduled_deferrals"] == [deferred["id"]]
        assert state["round"] == (2 if case.endswith("-partial") else 1)
        assert store.get(run, "provider-result/" + key + "/round/" + str(state["round"])) is None
        if failed_child:
            assert store.get(run, claim_key) == claim
            assert "provider-failure/" + claim["attempt"] in state["observations"]
        elif case.endswith("-partial"):
            assert store.get(run, "provider-result/" + key + "/round/1")
        else:
            assert store.get(run, "infra/" + key + "/round/1/" + alias) is None
    assert coverage[deferred["id"]]["status"] == "later_stage"
    assert coverage[deferred["id"]]["evidence_refs"] == ["requirements"]
    assert len(browser_calls) == 1 and approvals == ["prototype-approval"]


@pytest.mark.parametrize("change", ["model", "provider", "legacy", "legacy_provider", "between_rounds",
                                     "occupied", "scope", "other_option", "profile"])
async def test_coverage_supplement_honors_user_selection(product, monkeypatch, change):
    from test_candidate_workspace import sealed

    from auto_agents_2 import authority_completion, completion_dispatch
    from auto_agents_2.candidate_workspace import WorkspaceAccess, source_identity_scope
    from auto_agents_2.models import ReviewResult
    from auto_agents_2.ordinary_provider_ticket import coverage_source

    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    candidates, spec = engine.authoring.candidates, make_spec(source)
    ref = sealed(candidates, candidates.create(spec, source.base), lambda work: None)
    candidates.precheck(ref)
    candidates.authorize_execution(ref)
    metadata = IntakeMetadata(summary="Review fixture").model_dump()
    store.checkpoint(run, "candidate/clarify", {"spec": spec.model_dump(), "candidate": ref.model_dump(),
                                                "metadata": metadata, "phase": "sealed"})
    case = "authority-completion" if change in {"between_rounds", "occupied"} else "authority-completion-lines-negative"
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case=case)
    config = engine.config.load().model_dump(mode="json")
    other = "antigravity" if kind == "codex" else "codex"
    config["providers"][other]["binary"] = config["providers"][alias]["binary"]
    config["providers"][other]["extra_args"] = ["--model", "second-fixture-model"]
    if change in {"legacy", "legacy_provider"}:
        config["providers"][alias]["extra_args"] = []
    write_json(engine.config.path, config)
    original = engine.config.resolve_ordinary("coverage_review")["fingerprint"]
    operation = "coverage-review/0"
    access = WorkspaceAccess(mode="read_only", purpose="coverage_review", candidate=ref, input_seal=ref.seal)
    data = candidates.record(ref)

    async def review():
        return await engine._invoke("coverage_review", {"assessment": metadata, "candidate_seal": ref.seal},
            ReviewResult, Path(ref.source), run, operation, fresh=True, workspace_access=access)

    class Pause(Exception):
        pass

    normal_round = completion_dispatch.run_round
    async def pause(current):
        if current.state["round"] == 1:
            return await normal_round(current)
        raise Pause

    def pause_before_marker(*args):
        raise Pause

    with (launch.controller_lock(store.root), coverage_source(store, ref, operation),
          source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"])):
        with monkeypatch.context() as patch:
            if change in {"between_rounds", "occupied"}:
                patch.setattr(completion_dispatch, "run_round", pause)
            else:
                patch.setattr(authority_completion, "marker", pause_before_marker)
            with pytest.raises(Pause):
                await review()
        claim = store.get(run, "infra/" + operation + "/" + alias)
        slot = "review-completion/rejections/" + claim["attempt"]
        if change in {"legacy", "legacy_provider"}:
            evidence = engine.artifacts.json(store.get(run, slot))
            evidence.pop("review_scope")
            store.checkpoint(run, slot, engine.artifacts.put(evidence, "rejected_ordinary_review"))
        saved = store.get(run, slot)
        if change in {"provider", "legacy_provider", "between_rounds", "occupied"}:
            home = engine.project.parent / "synthetic-linux-home"
            (home / (".codex" if other == "codex" else ".gemini")).mkdir(mode=0o700)
            program = Path(engine.sandbox.binary)
            program.write_text(program.read_text().replace(f"sys.argv[0], {kind!r}", f"sys.argv[0], {other!r}"))
            if change == "occupied":
                with store.connect() as db:
                    key, = store.checkpoint_keys_db(db, run, prefix="authority-review-completion/")
                child = key + "/round/2"
                store.checkpoint(run, "infra/" + child + "/" + alias,
                                 {"operation": child, "pending": True, "status": "reserved"})
            old, new = engine.config.activate(other)
            store.event(None, "provider.changed", {"from": old, "to": new, "reason": "explicit"})
        else:
            config["providers"][alias]["extra_args"] = ["--model", "updated-fixture-model", "--effort", "high"]
            if change == "profile":
                config["efforts"]["coverage_review"] = "deep"
                config["providers"][alias]["extra_args"] = []
                config["providers"][alias]["profile_map"]["deep"].update(model="profile-model", effort="high")
            if change == "other_option":
                config["providers"][alias]["extra_args"].extend(["--print-timeout", "10"])
            if change == "scope":
                config["sensitive_paths"].append("private-input")
            write_json(engine.config.path, config)
        selected = engine.config.resolve_ordinary("coverage_review")
        assert selected["fingerprint"] != original
        if change in {"other_option", "scope", "occupied"}:
            with pytest.raises(StateConflict):
                await review()
            assert len([e for e in store.events(run) if e["kind"] == "agent.started"]) == (2 if change == "occupied" else 1)
            return
        result = await review()
        assert result.approved == (change == "between_rounds")
        assert store.get(run, slot) == saved
        assert store.get(run, "infra/" + operation + "/" + alias) == claim
        assert store.get(run, "provider-cleanup/" + claim["attempt"])["config_hash"] == original
        logical = store.get(run, "invocation/" + operation)
        state = store.get(run, logical["completion"])
        assert state["original_selection"] == {"provider": alias, "selection": original}
        child = logical["completion"] + "/round/" + str(state["round"] - 1)
        assert state["round_selections"][child] == {"provider": selected["provider"],
                                                  "selection": selected["fingerprint"]}
        if change == "between_rounds":
            assert state["round_selections"][logical["completion"] + "/round/1"]["selection"] == original
        if change in {"profile", "model", "between_rounds"}:
            assert (await review()) == result
            following = engine.config.load()
            following.providers[following.active_provider].extra_args = ["--model", "next-fixture-model"]
            write_json(engine.config.path, following.model_dump(mode="json"))
        assert (await review()) == result
        assert store.get(run, "invocation/" + operation) == logical
        assert len([e for e in store.events(run) if e["kind"] == "agent.started"]) == state["round"]
