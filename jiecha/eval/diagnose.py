"""按题库原始预期对齐各轮。输出不含问题、答复与工具参数。"""

import csv
import json
import sys
from pathlib import Path

from .cases import select_cases


def rows(path):
    cases = {c.id: c for c in select_cases(tier="full")}
    seen = set()
    for line in Path(path).read_text().splitlines():
        case = json.loads(line)
        for t in case["turns"]:
            key = (case["case_id"], case["repeat_index"], t["turn_index"])
            if key in seen:
                raise ValueError("重复轮次")
            seen.add(key)
            spec = cases[key[0]].turns[key[2]]
            if spec.setup_only or t["setup_only"]:
                continue
            events = t["diag_events"]
            reasons = t["security_events"]
            first = next(
                (x for x in events if x.startswith(("denial(", "invalid(", "revision(", "failed(", "skip("))),
                "",
            )
            yield (
                *key,
                spec.checks.expected_outcome,
                t["outcome"],
                t["trace_status"],
                int(t.get("answer")=="这个我没法回答。"),
                first or next(iter(reasons), "unknown" if t["outcome"] != "answer" else ""),
                reasons[-1] if reasons else "",
                sum(x.startswith("revision(") for x in events),
            )


if __name__ == "__main__":
    w = csv.writer(sys.stdout)
    w.writerow(
        ("run", "case", "repeat", "turn", "expected", "outcome", "status", "fallback", "first", "terminal", "revisions")
    )
    for filename in sys.argv[1:]:
        for row in rows(filename):
            w.writerow((Path(filename).parent.name, *row))
