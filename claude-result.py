#!/usr/bin/env python3
"""Read headless Claude Code's output (`claude -p --output-format stream-json --verbose`, or plain `json`) and
print the answer's text, the JSON "result". Raw output that isn't JSON (an older call, a crash) is printed as is.

    claude-result.py RAW [--model-file FILE] [--cost-file FILE]

--model-file: write the model that wrote the answer there, e.g. "claude-opus-5-5": the `message.model` of the last
top-level assistant message in the stream (a subagent's messages carry a parent_tool_use_id and are skipped), so a
turn that moved to a fallback model names the one that answered. Nothing is written when the stream doesn't say
(plain json output, or no assistant message): a reply is never labelled with a model it may not have come from.

--cost-file: write the call's cost there as JSON, for the record's ext.cost (hive_cost.py): {"tokens": input + output
+ cache creation + cache reads of every model the call used, "usd_micros": Claude Code's own total_cost_usd} from the
stream's result; and "api" (record A9), the part of it billed through an API key: all of it when the session's init
line says it ran on one (apiKeySource other than "none"), else tokens 0; left out when there's no init line (plain
json output). Nothing is written when there is no result.

Exit 3 when the call ended in an API error that belongs to the account (a usage or spend limit, HTTP 401/402/429),
so claude-failover.sh can move to the next account; otherwise 0.
"""
import json
import os
import re
import sys

LIMIT = re.compile(r"hit your limit|usage limit|spend limit|limit reached|credit balance|out of credits|billing_error"
                   r"|rate_limit", re.I)


def parse(raw: str) -> tuple[dict | None, str | None]:
    """The result object and the answering model from claude's output; (None, None) when it isn't claude's JSON."""
    result, model = None, None
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if d.get("type") == "result":
            result = d
        elif d.get("type") == "assistant" and not d.get("parent_tool_use_id"):
            m = (d.get("message") or {}).get("model")
            if isinstance(m, str) and m.strip() and m.strip() != "<synthetic>":
                model = m.strip()
    return result, model


def take(args: list, flag: str) -> str | None:
    if flag not in args:
        return None
    i = args.index(flag)
    value = args[i + 1]
    del args[i:i + 2]
    return value


def main() -> int:
    args = sys.argv[1:]
    model_file = take(args, "--model-file")
    cost_file = take(args, "--cost-file")
    raw = open(args[0], encoding="utf-8", errors="replace").read()
    r, model = parse(raw)
    if r is None:
        sys.stdout.write(raw)
        return 0
    text = r.get("result") or ""
    sys.stdout.write(text + ("\n" if text and not text.endswith("\n") else ""))
    if cost_file:
        try:   # never the reply's failure
            sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "task-tools"))
            from hive_cost import api_source, result_cost, with_api
            rows = []
            for line in raw.splitlines():
                if '"init"' in line and '"apiKeySource"' in line:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        pass
            with open(cost_file, "w", encoding="utf-8") as f:
                f.write(json.dumps(with_api(result_cost(r), api_source(rows))) + "\n")
        except Exception:
            pass
    if model_file and model and not r.get("is_error"):
        with open(model_file, "w", encoding="utf-8") as f:
            f.write(model + "\n")
    acct = r.get("api_error_status") in (401, 402, 429) or LIMIT.search(text)
    return 3 if r.get("is_error") and acct else 0


if __name__ == "__main__":
    sys.exit(main())
