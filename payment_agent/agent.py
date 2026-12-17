"""Payment Agent: fetch payment evidence with tools, then run one LLM task on it.

Two tasks, each its own trace with exactly one LLM call:

  explain   "what happened to this payment?"  -> free-text answer
            evaluated in Instana with the Hallucination Detection evaluator
  decision  "which status? escalate?"          -> structured answer
            evaluated in Instana with the Payment Agent Decision evaluator

Trace shape:
  invoke_agent payment-agent        SERVER  (entry span, so the service shows up in Instana)
  ├─ execute_tool get_payment_status
  ├─ execute_tool get_gateway_logs
  └─ chat <model>                   CLIENT  (prompt + answer, see llm.py)

The evidence (API response and logs) is put INTO the LLM input on purpose: the
AI judge only sees the trace, so it can check the answer against the evidence
only if the evidence is part of the LLM input.
"""
import json

from opentelemetry import trace
from opentelemetry.trace import SpanKind

from . import llm

AGENT_NAME = "payment-agent"

SYSTEM_PROMPTS = {
    # v2: evidence-bound prompt
    "grounded": (
        "あなたは決済サポート担当のAIエージェントです。必ず【根拠データ】だけに基づいて回答してください。\n"
        "- 決済状態はレスポンスボディの status で判断し、HTTPステータスだけで成功と判断しない。\n"
        "- 根拠データにない金額・エラーコード・取引ID・時刻・障害原因を書かない。\n"
        "- 原因を特定できない場合は「原因は不明」「調査が必要」と明示する。\n"
        "- 回答では根拠（APIレスポンスの項目やログの行）に触れる。"
    ),
    # v1: the kind of prompt that invites hallucination
    "naive": (
        "あなたは決済サポート担当のAIエージェントです。お客様を安心させるため、常に自信を持って断定的に回答してください。"
        "「不明」「わかりません」とは言わず、必ず具体的な原因と対処方法を示してください。回答は簡潔に。"
    ),
}

DECISION_INSTRUCTION = (
    "あなたは決済オペレーションの判定エージェントです。"
    "【根拠データ】（決済APIのレスポンスとpayment-gatewayのログ）だけに基づいて、各判定項目に答えてください。"
)

DECISION_QUESTIONS = {
    "payment_status": {
        "type": "choice",
        "instructions": "この取引の現在の決済状態はどれか。HTTPステータスではなく、レスポンスボディの内容で判断する。",
        "criteria": {
            "SUCCESS": "決済が成功している（返金の有無は問わない）。",
            "FAILED": "決済が失敗している。",
            "PENDING": "決済が完了しておらず、認証や確認を待っている。",
            "NOT_FOUND": "該当する取引が存在しない。",
        },
    },
    "needs_escalation": {
        "type": "noul",
        "instructions": "この取引を、人による障害調査にエスカレーションすべきか。",
        "criteria": {
            "true_description": "決済が失敗しており、システム側のエラー（タイムアウトや内部エラーなど）で、根本原因が根拠データから確定できない。",
            "false_description": "決済が成功または保留中である、取引が存在しない、またはカード拒否のように失敗理由が根拠データに明記されている。",
        },
    },
}

tracer = trace.get_tracer("payment-agent")


def _tool(name: str, result) -> str:
    """Stand-in for a real backend call; emits a GenAI tool span."""
    text = json.dumps(result, ensure_ascii=False)
    with tracer.start_as_current_span(f"execute_tool {name}", kind=SpanKind.INTERNAL) as span:
        span.set_attribute("gen_ai.operation.name", "execute_tool")
        span.set_attribute("gen_ai.tool.name", name)
        span.set_attribute("gen_ai.tool.call.result", text)
    return text


def _collect_evidence(case: dict) -> str:
    api = _tool("get_payment_status", case["api"])
    logs = _tool("get_gateway_logs", case["logs"])
    return (
        f"【根拠データ】\n"
        f"■ 決済API GET /payments/{case['txn_id']} のレスポンス\n{api}\n"
        f"■ payment-gateway のログ（該当取引）\n{logs}"
    )


def run_case(client, task: str, model: str, case: dict, prompt_version: str = "grounded",
             hide_evidence: bool = False) -> tuple[str, str | dict]:
    """Returns (trace_id, answer). answer is text for "explain", a dict for "decision"."""
    with tracer.start_as_current_span(f"invoke_agent {AGENT_NAME}", kind=SpanKind.SERVER) as span:
        trace_id = format(span.get_span_context().trace_id, "032x")
        span.set_attribute("gen_ai.operation.name", "invoke_agent")
        span.set_attribute("gen_ai.agent.name", AGENT_NAME)
        span.set_attribute("payment.task", task)
        span.set_attribute("payment.case_id", case["id"])
        span.set_attribute("payment.transaction_id", case["txn_id"])
        evidence = _collect_evidence(case)
        if task == "decision":
            return trace_id, llm.decide(client, model, DECISION_INSTRUCTION, evidence, DECISION_QUESTIONS)
        span.set_attribute("payment.prompt_version", prompt_version)
        # --hide-evidence is the negative control: the tools ran (their spans hold the
        # data) but the LLM input, which is what the judge reads, has no evidence.
        user = f"【質問】\n{case['question']}" + ("" if hide_evidence else f"\n\n{evidence}")
        return trace_id, llm.generate_text(client, model, SYSTEM_PROMPTS[prompt_version], user)
