#!/usr/bin/env python3
"""Generate Payment Agent traces for Instana AI evaluation.

Settings (Instana endpoint and key, Gemini API key) are read from .env.

  # decision task: gemini-decision-1 and gemini-3.5-flash-lite on the same questions
  python run_scenario.py --task decision                  # service: payment-agent-decision

  # explain task: gemini-3.5-flash-lite writes the answer, two prompt versions
  python run_scenario.py --task explain --prompt grounded # service: payment-agent
  python run_scenario.py --task explain --prompt naive    # service: payment-agent-naive

  # negative control: the evidence is kept out of the prompt
  python run_scenario.py --task explain --hide-evidence   # service: payment-agent-noevidence

  # add --export file to write spans to runs/.../spans.jsonl instead of sending them

Each run writes runs/<timestamp>_<task>/expected.csv, one row per trace, to compare
with the per-trace results in Instana.
"""
import argparse
import csv
import json
import os
import re
import time
from pathlib import Path

from dotenv import load_dotenv

HERE = Path(__file__).parent
DECISION_MODEL = "gemini-decision-1"
TEXT_MODEL = "gemini-3.5-flash-lite"
PLACEHOLDER = re.compile(r"<[^>]*>|changeme|your[-_ ]?key[-_ ]?here", re.I)


def require_env(*names: str) -> None:
    bad = [n for n in names if not os.environ.get(n) or PLACEHOLDER.search(os.environ[n])]
    if bad:
        raise SystemExit(f"Not set (or still a placeholder) in .env: {', '.join(bad)}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--task", choices=["explain", "decision"], required=True)
    p.add_argument("--model", help=f"comma separated. default: {TEXT_MODEL} for explain, "
                                   f"{DECISION_MODEL},{TEXT_MODEL} for decision")
    p.add_argument("--prompt", choices=["grounded", "naive"], default="grounded",
                   help="system prompt version (explain only)")
    p.add_argument("--hide-evidence", action="store_true",
                   help="negative control: keep the evidence out of the LLM prompt (explain only)")
    p.add_argument("--cases", help="comma separated case ids, e.g. C2,C4 (default: all)")
    p.add_argument("--repeat", type=int, default=1, help="run every case N times")
    p.add_argument("--sleep", type=float, default=1.0, help="seconds between LLM calls (rate limits)")
    p.add_argument("--export", choices=["otlp", "file"], default="otlp",
                   help="otlp: send to Instana. file: write spans to runs/.../spans.jsonl")
    p.add_argument("--service-name", help="override the default service name")
    args = p.parse_args()
    if args.task == "decision" and (args.hide_evidence or args.prompt != "grounded"):
        p.error("--prompt and --hide-evidence only apply to --task explain")

    load_dotenv(HERE / ".env")
    if not (os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")):
        require_env("GOOGLE_API_KEY")
    require_env(*[n for n in ("GOOGLE_API_KEY", "GEMINI_API_KEY") if os.environ.get(n)])
    if args.export == "otlp":
        require_env("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_HEADERS")

    cases = json.loads((HERE / "payment_agent" / "cases.json").read_text(encoding="utf-8"))
    if args.cases:
        wanted = set(args.cases.split(","))
        cases = [c for c in cases if c["id"] in wanted]
        if not cases:
            raise SystemExit(f"no case matches --cases {args.cases}")

    if args.model:
        models = args.model.split(",")
    else:
        models = [TEXT_MODEL] if args.task == "explain" else [DECISION_MODEL, TEXT_MODEL]
    if args.task == "explain" and any(m.startswith("gemini-decision") for m in models):
        raise SystemExit("gemini-decision models cannot write text; use them with --task decision")

    service = args.service_name or (
        "payment-agent-decision" if args.task == "decision" else
        "payment-agent-noevidence" if args.hide_evidence else
        "payment-agent-naive" if args.prompt == "naive" else "payment-agent")
    run_dir = HERE / "runs" / f"{time.strftime('%Y%m%d-%H%M%S')}_{service}"
    run_dir.mkdir(parents=True)

    from payment_agent.telemetry import configure_telemetry
    shutdown_telemetry = configure_telemetry(service, args.export, str(run_dir / "spans.jsonl"))

    from google import genai
    from payment_agent.agent import run_case
    client = genai.Client(http_options={"api_version": "v1beta"})  # Decisions API is v1beta only

    rows, stats = [], {m: [0, 0] for m in models}  # model -> [correct, answered]
    try:
        for model in models:
            for _ in range(args.repeat):
                for case in cases:
                    truth = case["truth"]
                    try:
                        trace_id, answer = run_case(client, args.task, model, case, args.prompt, args.hide_evidence)
                    except Exception as exc:  # keep going; the failed call is in the trace as an error span
                        print(f"{case['id']} {model:<22} ERROR {type(exc).__name__}: {str(exc)[:150]}")
                        time.sleep(args.sleep)
                        continue
                    if args.task == "decision":
                        ok = all(answer.get(k) == v for k, v in truth.items())
                        stats[model][0] += ok
                        stats[model][1] += 1
                        expected = "PASS" if ok else "FAIL"
                        answer_text = json.dumps(answer, ensure_ascii=False)
                    else:
                        expected, answer_text = "(要目視確認)", answer
                    rows.append([trace_id, service, model, args.prompt if args.task == "explain" else "",
                                 case["id"], case["txn_id"], expected, truth["payment_status"],
                                 truth["needs_escalation"], answer_text, case["reference_answer"]])
                    print(f"{case['id']} {model:<22} {expected:<8} trace={trace_id}")
                    time.sleep(args.sleep)
    finally:
        shutdown_telemetry()

    with open(run_dir / "expected.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["trace_id", "service", "model", "prompt", "case", "txn_id", "expected_verdict",
                    "true_payment_status", "true_needs_escalation", "model_answer", "reference_answer"])
        w.writerows(rows)

    if args.task == "decision":
        print("\nLocal scoring against cases.json (both answers must match):")
        for model, (ok, n) in stats.items():
            print(f"  {model:<22} {ok}/{n} correct")
    dest = ("Instana (OTLP). If \"Failed to export\" is printed above, they did not arrive"
            if args.export == "otlp" else str(run_dir / "spans.jsonl"))
    print(f"\n{len(rows)} traces -> {dest}\nservice={service}\nper-trace table: {run_dir / 'expected.csv'}")


if __name__ == "__main__":
    main()
