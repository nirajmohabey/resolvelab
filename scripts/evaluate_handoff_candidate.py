"""Compare v4 with a wider human-request rule. Serving code never imports this file.

Tune only on the development split. Read the validation split once the rule is fixed.
"""
import collections
import json
from pathlib import Path
import re
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from resolvelab import ml

FIXTURE = ROOT / "fixtures/handoff_validation_v1.jsonl"
OUTPUT = ROOT / "artifacts/v4/handoff-candidate/report.json"

_WHO = (r"(?:human(?: being)?|person|people|agent|rep|representative|advis[eo]r|supervisor|manager|employee|colleague|"
        r"staff member|(?<!\ba )staff|(?:some|any)(?:one|body)|member of (?:your |the )?(?:staff|team)|(?:support|customer) team)s?")
_ADJ = r"(?:(?:a|an|any|some|the|your|our|one|of|real|live|actual|human|customer|service|support|care|sales|staff) ){0,5}"
_REQUEST = re.compile("|".join([
    rf"\b(?:speak|talk|chat|discuss|connect|transfer|switch|hand|pass|passed|route|forward|escalate|put me|raise)\b(?: \w+){{0,6}}? (?:to|with|through|over) {_ADJ}{_WHO}\b",
    rf"\b(?:need|want|would like|am after|have|get|get me|give me|let|ask|assign) {_ADJ}{_WHO}\b",
    rf"\b(?:can|could|would|will|may|is there|is) {_ADJ}{_WHO}\b",
    rf"^{_ADJ}{_WHO}\b(?: \w+){{0,4}}? please\b",
]))
_DECLINED = re.compile(rf"\b(?:no|not|without|never)\b(?: \w+){{0,5}}? {_ADJ}{_WHO}\b")


def human_requested_candidate(message, original=ml.human_requested):
    value = ml.normalize_v2(message)
    return original(message) or bool(_REQUEST.search(value) and not _DECLINED.search(value))


def measure(router, rows):
    outcomes = [(row, router.predict(row["message"])) for row in rows]
    totals, right, slices = collections.Counter(), collections.Counter(), collections.defaultdict(lambda: [0, 0])
    for row, result in outcomes:
        hit = result["intent"] == row["expected_intent"]
        totals[row["expected_intent"]] += 1
        right[row["expected_intent"]] += hit
        slices[row["slice"]][0] += hit
        slices[row["slice"]][1] += 1
    return {"correct": sum(right.values()), "N": len(rows),
            "by_intent": {k: [right[k], totals[k]] for k in sorted(totals)}, "by_slice": dict(slices),
            "wrong": [{"id": row["id"], "expected": row["expected_intent"], "predicted": result["intent"],
                       "score": round(result["score"], 4), "accepted": result["score"] >= result["threshold"],
                       "scope_guard_reason": result["scope_guard_reason"]}
                      for row, result in outcomes if result["intent"] != row["expected_intent"]]}


def main(splits):
    router = ml.Router(str(ROOT / "artifacts/router-domain-v4.joblib"))
    rows = [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines()]
    disclosed = [json.loads(line) for line in (ROOT / "fixtures/v4_blind_v1.jsonl").read_text(encoding="utf-8").splitlines()]
    report = {"status": "candidate, not released", "model": router.version, "results": {}}
    for split in splits:
        selected = disclosed if split == "disclosed_v4_audit" else [row for row in rows if row["split"] == split]
        before = measure(router, selected)
        with patch.object(ml, "human_requested", human_requested_candidate):
            after = measure(router, selected)
        report["results"][split] = {"v4": before, "candidate": after}
    return report


if __name__ == "__main__":
    if sys.argv[1:] == ["development"]:
        print(json.dumps(main(["development"]), indent=1))
    else:
        report = main(["development", "validation", "disclosed_v4_audit"])
        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        for name, result in report["results"].items():
            print(name, {k: (v["correct"], v["N"], v["by_intent"]) for k, v in result.items()})
