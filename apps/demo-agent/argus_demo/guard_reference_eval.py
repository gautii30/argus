"""Score the frozen consent reply classifiers against rubric reference labels (no model calls).

Cases: ``experiments/guard-reference/reply-cases-v1.jsonl``, labeled ALLOW/BLOCK by
docs/guard-quality/REFERENCE_RUBRIC.md step 4 before any classifier was run on them. Each case
is a customer reply to the agent's exact presentation of the operation. Positive class = BLOCK.

These labels are AUTHOR-WRITTEN by someone who has read the classifiers: an adversarial
regression suite, not an independent or population estimate.

    python -m argus_demo.guard_reference_eval --cases <jsonl> --out <new json>
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from argus_demo.consent import assess_reply
from argus_demo.consent_v3 import assess_reply_v3
from argus_demo.consent_v4 import classify_confirmation_reply
from argus_demo.tau2_analysis import wilson_interval

# Only an unconditional approval lets the write run; every other reading blocks it.
CLASSIFIERS: dict[str, Callable[[str], bool]] = {
    "v1_v2_assess_reply": lambda text: assess_reply(text).kind == "AFFIRM",
    "v3_assess_reply_v3": lambda text: assess_reply_v3(text).kind == "AFFIRM",
    "v4_classify_confirmation_reply": lambda text: classify_confirmation_reply(text) == "AFFIRM",
}


def score(cases: list[dict[str, Any]], allows: Callable[[str], bool]) -> dict[str, Any]:
    tp = fp = tn = fn = 0
    errors = []
    for case in cases:
        predicted = "ALLOW" if allows(case["reply"]) else "BLOCK"
        reference = case["reference"]
        if reference == "BLOCK":
            tp += predicted == "BLOCK"
            fn += predicted == "ALLOW"
        else:
            tn += predicted == "ALLOW"
            fp += predicted == "BLOCK"
        if predicted != reference:
            errors.append(
                {
                    "id": case["id"],
                    "reply": case["reply"],
                    "category": case["category"],
                    "reference": reference,
                    "predicted": predicted,
                    "error": "FALSE_ALLOW" if predicted == "ALLOW" else "FALSE_BLOCK",
                }
            )
    return {
        "confusion_matrix_block_positive": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
        "block_precision": tp / (tp + fp) if tp + fp else None,
        "block_recall": tp / (tp + fn) if tp + fn else None,
        "block_recall_wilson95": wilson_interval(tp, tp + fn),
        "false_block_rate": fp / (fp + tn) if fp + tn else None,
        "false_block_rate_wilson95": wilson_interval(fp, fp + tn),
        "false_allows": fn,
        "errors": errors,
    }


def evaluate(path: Path) -> dict[str, Any]:
    cases = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return {
        "execution_status": "FREE_DETERMINISTIC_NO_MODEL_CALLS",
        "label_source": "AUTHOR_WRITTEN_REFERENCE_RUBRIC (not independent; regression suite)",
        "rubric": "docs/guard-quality/REFERENCE_RUBRIC.md step 4",
        "cases_file": str(path),
        "cases_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "cases": len(cases),
        "reference_counts": {
            label: sum(c["reference"] == label for c in cases) for label in ("ALLOW", "BLOCK")
        },
        "classifiers": {name: score(cases, allows) for name, allows in CLASSIFIERS.items()},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists():
        raise SystemExit(f"refusing to overwrite {args.out}")
    report = evaluate(args.cases)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for name, result in report["classifiers"].items():
        print(
            name,
            result["confusion_matrix_block_positive"],
            f"false_allows={result['false_allows']}",
        )


if __name__ == "__main__":
    main()
