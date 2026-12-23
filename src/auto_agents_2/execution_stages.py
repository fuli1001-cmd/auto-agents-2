"""The existing task lifecycle, shared by model roles; not a programmable workflow."""
from typing import Literal

from .util import digest

STAGE_CONTRACT_VERSION = 'task-stages-v1'
TimingProducer = Literal['protected_review', 'environment', 'checks', 'acceptance']

STAGE_CONTRACT = """
<controller_stage_contract version="task-stages-v1">
The controller owns this fixed task lifecycle:
1. prerequisites: accepted requirements/design, applicable human approval and permissions,
   and necessary source/history material with its actual coverage boundaries.
2. candidate_generation: the implementation agent reads material and proposes changes,
   including a historical assertion/configuration/node correspondence when required.
   It does not apply files, approve changes, execute controller checks or certify its mapping.
3. protected_review: for protected test/config changes, the existing independent review examines the candidate
   and the supplied historical evidence BEFORE application. It may reject missing material,
   weakened assertions, changed collection behaviour or unauthorized dependencies.
4. application: the controller applies only a valid, authorized candidate.
5. environment: EnvironmentManager prepares dependencies and their actual resolution evidence.
6. checks: the controller runs the accepted commands against the current source/environment.
7. acceptance: independent implementation review and controller evidence checks accept the task.
Final integration checks and delivery acceptance remain separate and mandatory.

A plan describes business obligations inside these stages; prose cannot create another
controller gate, grant authority or move a downstream result ahead of its producer.
The protected_review verdict for a candidate cannot be required before candidate_generation.
Fresh checks and environment resolution for proposed changes are not pre-application results.
Missing necessary source material is a genuine prerequisite: identify exact unavailable inputs
and their relevance. Do not invent absence proof, ignore original user approval/order, or treat
archived proposals, old checks, a plan approval or a diagnosis as implementation acceptance.
An unsupported or ambiguous blocker is a request for evidence-backed diagnosis, not a new gate.
If an accepted plan explicitly contradicts this lifecycle, request a formal plan_patch; do not
silently ignore it. A new plan or plan amendment must not introduce the contradiction.
Reviewers check the actual phase and substantive obligations, not just the author's claim.
</controller_stage_contract>
"""


def stage_contract():
    """A supplied controller protocol, never a receipt for project facts or acceptance."""
    record = {'version': STAGE_CONTRACT_VERSION, 'reference_version': 1,
              'authority': 'workflow_timing_only', 'content': STAGE_CONTRACT}
    return {**record, 'hash': digest(record)}


def current_stage_contract(value):
    # A digest alone, a matching version alone or a proposal copy is not authority.
    return value == stage_contract()


def workspace_candidate(context, purpose):
    if context.get("candidate_protocol") == "workspace-files-v1":
        return True
    for key in {"implementation": ("implementation",), "plan": ("plan",), "verify": ("plan",), "design": ("design",),
                "plan_patch": ("patch", "controller_plan_proposal")}.get(purpose, ()):
        record = context.get(key)
        if isinstance(record, dict) and record.get("output_protocol") == "workspace-files-v1":
            return True
    return False


def stage_instructions(stage, context, purpose):
    if purpose not in {'plan', 'plan_patch', 'implement', 'implementation', 'test_changes',
                       'recovery_diagnosis', 'decision', 'verify'}:
        return ''
    if stage not in {'plan', 'implement', 'review', 'recovery_diagnosis', 'decision', 'verify'}:
        return ''
    evidence = context.get("decision_request", {}).get("evidence", {}) if stage == "decision" else context
    supplied = current_stage_contract(evidence.get("controller_stage_contract"))
    if supplied:
        text = ("\nUse the supplied timing contract. For workspace-files-v1 the author edits an isolated "
                "candidate before sealing. Application refers to admitting it to formal execution after "
                "precheck and any required protected review. There is no second file patch.\n")
    elif workspace_candidate(evidence, purpose):
        text = """
In workspace-files-v1, candidate_generation edits the isolated source directly within approved paths.
The controller seals and prechecks those files. For protected changes, protected_review examines the
actual sealed delta and historical evidence before formal execution. In older timing language,
application here means allowing the sealed candidate into execution. There is no second file patch.
Reject weakened assertions, collection changes that lose coverage, or unauthorized dependencies.
Environment preparation, controller checks, independent acceptance, integration and delivery still
follow in order. Missing necessary source material blocks the affected assessment. Human approval
and original prerequisites still apply. Preserve all obligations and request a formal plan_patch
for a proven conflict with the accepted schedule.
"""
    else:
        text = STAGE_CONTRACT
    text += """
When controller_stage_contract is supplied in the controller context (inside evidence for a
decision), cite that record or its supplied hash for workflow timing only. It cannot prove
source availability, user consent, passing checks, preserved assertions or task acceptance.
Ground a proposed action or timing correction in separate actual project evidence as well.
Only supplied current records are referenceable; a prompt heading does not mint an evidence ID.
"""
    if purpose == 'plan_patch':
        from .contract_corrections import CONTRACT_CORRECTION_INSTRUCTIONS
        text += CONTRACT_CORRECTION_INSTRUCTIONS
        text += """
For a proven scheduling defect in accepted task.acceptance, use PlanPatch.timing_corrections.
Each item identifies task_id, zero-based acceptance_index, exact previous text, full replacement,
the existing downstream producer (protected_review/environment/checks/acceptance), reason and
supplied evidence_refs. This is a TIMING-ONLY amendment: retain every substantive obligation,
historical assertion/configuration/collection requirement, environment proof and review.
Keep all task IDs, origins, requirements, dependencies, allowed_paths, checks and test minima,
and all environment/delivery contracts exactly unchanged. No task additions/removals, no new
acceptance obligations and no unrelated edits. upsert_tasks must contain exactly the corrected
tasks, with acceptance in the same order; change only the mapped clauses and related description.
Align document and descriptions with the corrected timing without hiding old obligations.
If a separate scope/check change is necessary, request a separate ordinary amendment first.
Never use timing_corrections to move an actual user-required prerequisite or missing source
material out of the prerequisite stage. Unknown semantics require diagnosis or clarification.
Without timing_corrections or explicit contract_corrections, literal acceptance preservation still applies.
"""
        if stage == 'review':
            text += """
For a timing amendment return TimingPlanReview with one timing_reviews item per correction,
matching task_id and acceptance_index. Independently assess timing_only, obligations_preserved
and user_order_preserved, with a specific reason and evidence_refs to previous_plan,
specification/design or other supplied controller evidence. Do not cite only patch/plan claims.
Reject substantive weakening, legitimate prerequisites moved later, unsupported equivalence,
contradictory descriptions or missing historical obligations, even if structured checks match.
An approved timing review changes scheduling only; it does not certify the candidate's historical
mapping, dependency compatibility, passing checks or final acceptance. Those original gates remain.
"""
    if stage in {'recovery_diagnosis', 'decision'}:
        text += """
Use plan_patch for a supported phase conflict in an accepted contract, repair for an actual
in-scope candidate defect, and recheck only when the existing commands have executable inputs.
Another diagnose is useful only if it can answer a specific unresolved question from available
evidence. A request to diagnose again does not run an audit or produce an approval receipt.
Do not evade a controller-excluded repeated action by changing wording or moving to another
owning stage without evidence of a genuine defect in that stage.
"""
    return text
