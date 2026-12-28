"""The wider human-request rule stays a measured candidate, outside the serving code."""
import json
import sys

from resolvelab import ml
from resolvelab.db import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
from evaluate_handoff_candidate import OUTPUT, human_requested_candidate, main


def test_saved_report_is_reproduced():
    saved = json.loads(OUTPUT.read_text(encoding="utf-8"))
    fresh = json.loads(json.dumps(main(list(saved["results"]))))
    assert fresh == saved
    human = {name: [saved["results"]["validation"][name]["by_intent"]["human_handoff"][0]] for name in ("v4", "candidate")}
    assert human == {"v4": [7], "candidate": [20]}


def test_serving_rule_is_unchanged():
    message = "I need a person to help change an address on an order."
    assert human_requested_candidate(message) and not ml.human_requested(message)
    assert ml.scope_guard_v1(message) == "explicit_unsupported_topic"
    assert not human_requested_candidate("Cancel A-100, no human needed.")
