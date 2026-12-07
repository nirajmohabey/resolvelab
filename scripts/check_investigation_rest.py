"""Run the app's two read-only Cortex turns against the provisioned A-100 stage."""
import json
import sys

from resolvelab.cortex_agent import run_turn
from resolvelab.schemas import DomainError


def main():
    _, first = run_turn("eligibility")
    _, second = run_turn("policy", first)
    if first[0] != second[0] or first[1] == second[1]:
        raise ValueError("The follow-up did not advance the same conversation.")
    print(json.dumps({"status": "passed", "provider": "Snowflake REST", "order": "A-100",
                      "verified_turns": ["eligibility", "policy"]}))


if __name__ == "__main__":
    try:
        main()
    except (DomainError, ValueError) as exc:
        sys.exit(exc.message if isinstance(exc, DomainError) else str(exc))
