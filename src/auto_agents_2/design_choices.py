"""Turn an explicit preference in a reviewed version into a new, unapproved revision."""
from copy import deepcopy

from .design_availability import label
from .faults import StateConflict
from .interaction import choice_spec
from .visual_parameters import LABELS

INSTRUCTION = (
    " Follow user_choices for this version over the original recommendations. Preserve unrelated "
    "decisions. Comparison observations refer to the original samples, not approval of this revision."
)


def groups(study):
    """One set of identities for the gallery, the human choice and the revision."""
    for kind, row in study.get("parameters", {}).get("factors", {}).items():
        yield kind, LABELS[kind], row["selected"], [f'{o["label"]} · {o["value"]}' for o in row["options"]]
    for key, row in study.get("interactions", {}).items():
        yield key, row["scenario"], row["selected"], [
            f'桌面 {opt["desktop"]}　手机 {opt["mobile"]}' for opt in row["options"]]
    directions = study.get("decision", {}).get("directions", [])
    if len(directions) > 1 and "direction_candidates" in study and study.get("selection") in directions:
        yield "direction", "整体视觉方向", directions.index(study["selection"]), [
            label(d["references"][0]["url"]) for d in directions]


def alternatives(study):
    result = {}
    if not study.get("decision_protocol"):
        return result
    for key, title, selected, choices in groups(study):
        for index, option in enumerate(choices):
            if index != selected:
                name = f"{key}/{index}"
                result[name] = (f"{title[:48]} · {chr(65 + index)}　{option}", key, index)
    return result


def menu(study, ref, parent):
    options = alternatives(study)
    labels = [" ".join(text.split())[:130] for text, _, _ in options.values()]
    return {**choice_spec([*labels, "返回版本菜单"], [*options, "back"]),
            "design_study": ref["hash"], "prototype_version": parent}


def feedback(study, selection):
    options = alternatives(study)
    if selection not in options:
        raise StateConflict("设计选项与该版本封存的备选方案不符。")
    _, key, index = options[selection]
    name = LABELS.get(key, "整体视觉方向" if key == "direction" else "交互 " + key)
    value = "（" + study["parameters"]["factors"][key]["options"][index]["value"] + "）" if key in LABELS else ""
    return f"将{name}改为封存方案 {chr(65 + index)}{value}，其他选择保持不变。"


def bind_sample(study, key):
    path, source = study["sample_sources"][key]
    study.update(winning_source_path=path, winning_source=source,
                 winning_views=[row for row in study["comparison_views"] if row["page"] == key + ".html"])


def apply(study, selection):
    updated = deepcopy(study)
    _, key, index = alternatives(study)[selection]
    if key == "direction":
        updated["selection"] = updated["decision"]["directions"][index]
        updated["primary"] = updated["selection"]["references"][0]["url"]
        if updated.get("sample_sources"):
            bind_sample(updated, ("a", "b")[index])
        else:
            for field in ("winning_source", "winning_source_path", "winning_views"):
                updated.pop(field, None)
    elif key in LABELS:
        updated["parameters"]["factors"][key].update(selected=index, status="user")
    else:
        updated["interactions"][key]["selected"] = index
    updated.setdefault("user_choices", {})[key] = index
    if INSTRUCTION not in updated["instruction"]:
        updated["instruction"] = INSTRUCTION + updated["instruction"]
    return updated


def require(engine, rid, variant):
    """Re-derive the selected option from the exact answered menu, including on restart."""
    study = engine.artifacts.json(variant["design_choice"]["study"])
    question = engine.store.question(variant["feedback_question"])
    main = engine.store.question(variant["question"])
    require_answers(rid, variant, study, main, question)


def require_answers(rid, variant, study, main, question):
    binding = variant["design_choice"]
    ref, selection = binding["study"], binding["selection"]
    parent = variant["parent"]
    expected = menu(study, ref, parent)
    if (not main or not question or not parent or main["superseded"] or question["superseded"]
            or main["run_id"] != rid or question["run_id"] != rid
            or main["key"] != "prototype-approval/history/" + variant["question"]
            or main["interaction"].get("prototype_version") != parent
            or main["interaction"].get("design_study") != ref["hash"]
            or main["artifact_hash"] != question["artifact_hash"]
            or question["key"] != f"prototype-version/{variant['question']}/design"
            or question["interaction"] != expected or variant["feedback"] != feedback(study, selection)
            or not any(o["key"] == main["answer"] and o["value"] == "design" for o in main["interaction"]["options"])
            or not any(o["key"] == question["answer"] and o["value"] == selection for o in expected["options"])):
        raise StateConflict("原型设计选项失去了原版本或用户选择记录。")
