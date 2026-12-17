"""Gemini calls, each wrapped in a hand-made GenAI span.

Two APIs are used:
  generate_content  gemini-3.5-flash-lite  free text (and JSON) output
  decisions.create  gemini-decision-1      yes/no and choice answers only, no text

Every call records what Instana needs for GenAI observability and AI evaluation:
operation, provider, request/response model, token usage, and the prompt and
answer text (gen_ai.input.messages / gen_ai.output.messages).
"""
import json
import time
from contextlib import contextmanager

from opentelemetry import metrics, trace
from opentelemetry.trace import SpanKind, Status, StatusCode

PROVIDER = "gcp.gemini"
DECISION_MODEL_PREFIX = "gemini-decision"

tracer = trace.get_tracer("payment-agent")
_instruments = None


def _metrics():
    # created lazily so the MeterProvider set in configure_telemetry() is used
    global _instruments
    if _instruments is None:
        meter = metrics.get_meter("payment-agent")
        _instruments = (
            meter.create_histogram("gen_ai.client.token.usage", unit="{token}"),
            meter.create_histogram("gen_ai.client.operation.duration", unit="s"),
        )
    return _instruments


def _messages(*pairs) -> str:
    return json.dumps([{"role": role, "parts": [{"type": "text", "content": text}]}
                       for role, text in pairs if text], ensure_ascii=False)


@contextmanager
def _chat_span(model: str, system: str | None, user: str):
    """Yields a function to call with (answer_text, input_tokens, output_tokens, response_model)."""
    start = time.monotonic()
    # Span name must end with ".chat": Instana's GenAI pipeline (AgenticSpanFilter) drops other names,
    # and then AI evaluation finds no traces.
    with tracer.start_as_current_span(f"{model}.chat", kind=SpanKind.CLIENT) as span:
        span.set_attribute("gen_ai.operation.name", "chat")
        span.set_attribute("gen_ai.provider.name", PROVIDER)
        span.set_attribute("gen_ai.system", PROVIDER)
        span.set_attribute("gen_ai.request.model", model)
        span.set_attribute("gen_ai.input.messages", _messages(("system", system), ("user", user)))

        def finish(answer: str, input_tokens: int | None, output_tokens: int | None,
                   response_model: str | None = None) -> None:
            span.set_attribute("gen_ai.response.model", response_model or model)
            span.set_attribute("gen_ai.output.messages", _messages(("assistant", answer)))
            span.set_attribute("gen_ai.usage.input_tokens", input_tokens or 0)
            span.set_attribute("gen_ai.usage.output_tokens", output_tokens or 0)
            tokens, _ = _metrics()
            base = {"gen_ai.operation.name": "chat", "gen_ai.provider.name": PROVIDER,
                    "gen_ai.request.model": model}
            tokens.record(input_tokens or 0, {**base, "gen_ai.token.type": "input"})
            tokens.record(output_tokens or 0, {**base, "gen_ai.token.type": "output"})

        try:
            yield finish
        except Exception as exc:
            span.set_attribute("error.type", type(exc).__name__)
            span.set_status(Status(StatusCode.ERROR, str(exc)[:200]))
            raise
        finally:
            _metrics()[1].record(time.monotonic() - start, {
                "gen_ai.operation.name": "chat", "gen_ai.provider.name": PROVIDER,
                "gen_ai.request.model": model})


def generate_text(client, model: str, system: str, user: str) -> str:
    with _chat_span(model, system, user) as finish:
        resp = client.models.generate_content(
            model=model, contents=user,
            config={"system_instruction": system, "temperature": 0})
        text = resp.text or ""
        usage = resp.usage_metadata
        finish(text, getattr(usage, "prompt_token_count", None),
               getattr(usage, "candidates_token_count", None), resp.model_version)
        return text


def decide(client, model: str, instruction: str, evidence: str, questions: dict) -> dict:
    """Answers `questions` about `evidence`. Returns {key: str | bool} plus "confidence" when available.

    questions: {key: {"type": "choice", "instructions": str, "criteria": {option: description}}
                   | {"type": "noul",   "instructions": str, "criteria": {"true_description", "false_description"}}}
    """
    # The span input shows the judge the same thing for both models: questions + evidence.
    question_text = json.dumps(questions, ensure_ascii=False, indent=1)
    system = f"{instruction}\n\n【判定項目】\n{question_text}"
    with _chat_span(model, system, evidence) as finish:
        if model.startswith(DECISION_MODEL_PREFIX):
            resp = client.decisions.create(model=model, input=evidence, questions=questions)
            result, confidence = {}, {}
            for key, ans in resp.answers.items():
                result[key] = ans.choice if ans.type == "choice" else ans.noul >= 0.5
                confidence[key] = round(ans.confidence, 3)
            result["confidence"] = confidence
            usage = resp.usage
            tokens_in = getattr(usage, "total_input_tokens", None)
            tokens_out = getattr(usage, "total_output_tokens", None)
            response_model = None
        else:
            schema = {"type": "OBJECT", "required": list(questions), "properties": {
                key: ({"type": "STRING", "enum": list(q["criteria"])} if q["type"] == "choice"
                      else {"type": "BOOLEAN"})
                for key, q in questions.items()}}
            resp = client.models.generate_content(
                model=model, contents=evidence,
                config={"system_instruction": system, "temperature": 0,
                        "response_mime_type": "application/json", "response_schema": schema})
            result = json.loads(resp.text)
            usage = resp.usage_metadata
            tokens_in = getattr(usage, "prompt_token_count", None)
            tokens_out = getattr(usage, "candidates_token_count", None)
            response_model = resp.model_version
        finish(json.dumps(result, ensure_ascii=False), tokens_in, tokens_out, response_model)
        return result
