"""A stored label decides the transform and guard; an unknown label is refused."""
import joblib
import pytest

from resolvelab import ml
from resolvelab.db import ROOT

SHIPPED = {"router-tfidf-v1": ml.normalize, "router-hybrid-v2": ml.normalize, "router-domain-v3": ml.normalize,
           "router-domain-v4": ml.routing_text_v4}


def bundle(path, **labels):
    joblib.dump({"version": "fixture", "threshold": .5, "pipeline": None, **labels}, path)
    return str(path)


@pytest.mark.parametrize("name,transform", SHIPPED.items())
def test_shipped_artifacts_keep_their_transform(name, transform):
    router = ml.Router(str(ROOT / "artifacts" / f"{name}.joblib"))
    assert router.transform is transform
    assert router.predict("Where is order A-101?")["intent"] == "track_order"


@pytest.mark.parametrize("label,transform", [("ascii-lower-order-placeholder-v1", ml.normalize),
                                              ("unicode-order-v2", ml.normalize_v2), ("semantic-scope-v1", ml.routing_text_v4)])
def test_label_selects_transform(tmp_path, label, transform):
    assert ml.Router(bundle(tmp_path / "r.joblib", normalization_version=label)).transform is transform


def test_bundle_without_a_label_uses_the_legacy_transform(tmp_path):
    assert ml.Router(bundle(tmp_path / "r.joblib")).transform is ml.normalize


@pytest.mark.parametrize("labels", [{"normalization_version": "semantic-scope-v2"}, {"normalization_version": ""},
                                    {"normalization_version": None}, {"scope_guard_version": "explicit-scope-v2"}])
def test_unknown_labels_are_refused(tmp_path, labels):
    with pytest.raises(RuntimeError, match="unknown routing"):
        ml.Router(bundle(tmp_path / "r.joblib", **labels))
