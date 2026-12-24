"""The same visible page can keep its structure despite mandatory component changes."""
import pytest
from pydantic import ValidationError

from auto_agents_2 import reference_previews as screens
from auto_agents_2.models import strict_schema


def assessment(view, **changes):
    return {"view": view, "page": "作品库", "features": "窄顶栏和等距封面网格",
            "fit": "保留主区的封面网格", "limits": "封面改成 16:9，标题移至图下",
            "task": "same", "coverage": "page", "local_detail": "封面之间的间距",
            "layout": "match", "hierarchy": "partial", "density": "partial",
            "family": "暗色封面网格", **changes}


def gallery(*items):
    table = {"r1": {"url": "https://example.org/projects", "preview": {"image_artifact": {"hash": "full"}}}}
    views = {k: {"source": "r1", "image": {"image_artifact": {"hash": k}}}
             for k in ["full", "part"]}
    review = screens.AssessmentReview(screens=list(items))
    return screens.gallery([(review, views, table)], {"gaps": []}, [])


def test_screen_judgment_has_no_aggregate_role_or_search_results():
    schema = strict_schema(screens.AssessmentReview)
    assert set(schema["properties"]) == {"screens"}
    fields = schema["$defs"]["ScreenAssessment"]["properties"]
    assert "role" not in fields
    for key in ["coverage", "task", "layout", "hierarchy", "density", "local_detail"]:
        value = assessment("full")
        del value[key]
        with pytest.raises(ValidationError):
            screens.AssessmentReview(screens=[value])
    with pytest.raises(ValidationError):
        screens.AssessmentReview(screens=[assessment("full", role="main")])


@pytest.mark.parametrize("changes", [
    {"task": "other"}, {"task": "unknown"}, {"coverage": "fragment"}, {"coverage": "unknown"},
    {"layout": "conflict"}, {"layout": "unknown"}, {"hierarchy": "conflict"}, {"hierarchy": "unknown"},
    {"density": "conflict"}, {"density": "unknown"},
])
def test_incomplete_evidence_and_conflicts_only_allow_a_named_detail(changes):
    kept, _ = gallery(assessment("part", **changes))
    assert kept["r1"]["screen"]["role"] == "detail"
    assert kept["r1"]["screen"].items() >= changes.items()
    kept, materials = gallery(assessment("part", local_detail="", **changes))
    assert not kept and len(materials["gaps"]) == 1
    if "conflict" in changes.values():
        assert materials["gaps"][0]["status"] == "ScreenConflict"
        assert materials["gaps"][0]["dimensions"] == list(changes)


def test_adaptable_structure_survives_card_changes_but_an_editor_does_not():
    kept, _ = gallery(assessment("full", layout="partial", local_detail=""))
    assert kept["r1"]["screen"]["role"] == "main"
    assert "16:9" in kept["r1"]["screen"]["limits"]
    kept, _ = gallery(assessment("part", task="other", page="剪辑器", local_detail="播放器控件"))
    assert kept["r1"]["screen"]["role"] == "detail"
    kept, _ = gallery(assessment("unbound"))
    assert not kept


def test_conflicting_views_of_the_same_pixels_do_not_override_a_concern():
    with pytest.raises(ValidationError):
        screens.AssessmentReview(screens=[assessment("full", layout="conflict"), assessment("full")])
