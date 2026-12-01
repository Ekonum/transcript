"""One private Responses WebSocket per context operation."""

from __future__ import annotations

import json
from time import monotonic

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from cloud_transcription import CloudTranscriptionError, CloudUsage

from .openai_text import SOL_CONTEXT_MODEL, TEXT_SERVICE_TIER, strict_schema, text_cost

RESPONSES_SOCKET = "wss://api.openai.com/v1/responses"


class SolContextUnavailable(CloudTranscriptionError):
    """The caller can retry the operation with the existing HTTP path."""


class SolContextConnection:
    def __init__(self, api_key: str) -> None:
        self.api_key = api_key
        self.socket = None
        self.usage = CloudUsage(model=SOL_CONTEXT_MODEL)
        self.deadline = 0.0

    def __enter__(self) -> SolContextConnection:
        self.deadline = monotonic() + 40
        return self

    def __exit__(self, *exc) -> None:
        if self.socket is not None:
            try:
                self.socket.close()
            except (OSError, WebSocketException):
                pass

    def _response(self, **fields) -> tuple[dict, CloudUsage]:
        if monotonic() >= self.deadline:
            raise SolContextUnavailable("Délai de réponse Sol dépassé.")
        try:
            if self.socket is None:
                self.socket = connect(
                    RESPONSES_SOCKET,
                    additional_headers={"Authorization": f"Bearer {self.api_key}"},
                    open_timeout=4,
                    close_timeout=1,
                    proxy=None,
                )
            self.socket.send(json.dumps({
                "type": "response.create", "model": SOL_CONTEXT_MODEL,
                "store": False, "service_tier": TEXT_SERVICE_TIER,
                "reasoning": {"effort": "medium"}, **fields,
            }))
            deadline = min(self.deadline, monotonic() + 14)
            while monotonic() < deadline:
                event = json.loads(self.socket.recv(timeout=max(0.01, deadline - monotonic())))
                kind = event["type"]
                if kind in {"error", "response.failed", "response.incomplete"}:
                    raise SolContextUnavailable("Réponse Sol indisponible.")
                if kind == "response.completed":
                    response = event["response"]
                    counters = response["usage"]
                    inputs, outputs = counters["input_tokens"], counters["output_tokens"]
                    cached = (counters.get("input_tokens_details") or {}).get("cached_tokens", 0)
                    usage = CloudUsage(SOL_CONTEXT_MODEL, inputs, outputs, text_cost(
                        inputs, outputs, cached, SOL_CONTEXT_MODEL,
                        service_tier=response.get("service_tier") or TEXT_SERVICE_TIER,
                    ))
                    self.usage.add(usage)
                    return response, usage
        except (OSError, WebSocketException, KeyError, TypeError, ValueError) as exc:
            raise SolContextUnavailable("Connexion Sol indisponible.") from exc
        raise SolContextUnavailable("Délai de réponse Sol dépassé.")

    def structured(self, instructions: str, data: str, schema: dict) -> tuple[dict, CloudUsage]:
        response, usage = self._response(
            input=[{"role": "developer", "content": instructions},
                   {"role": "user", "content": data}],
            text={"format": {"type": "json_schema", "name": "meeting_analysis",
                             "strict": True, "schema": strict_schema(schema)}},
        )
        try:
            contents = [
                part["text"]
                for message in response["output"] if message["type"] == "message"
                for part in message["content"] if part["type"] == "output_text"
            ]
            result = json.loads("".join(contents))
            if not isinstance(result, dict):
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise SolContextUnavailable("Réponse Sol illisible.") from exc
        return result, usage

    def investigator(self):
        # A confirmation begins a distinct conversation on the same connection.
        previous_id = None
        sent = 0

        def investigate(history: list[dict], instructions: str, tools: list[dict]):
            nonlocal previous_id, sent
            response, usage = self._response(
                input=history[sent:], instructions=instructions,
                include=["reasoning.encrypted_content"],
                tools=[{"type": "function", "strict": False, **tool} for tool in tools],
                tool_choice="required", parallel_tool_calls=False,
                **({"previous_response_id": previous_id} if previous_id else {}),
            )
            try:
                output = response["output"]
                previous_id = response["id"]
                if not isinstance(output, list) or not previous_id:
                    raise ValueError
            except (KeyError, TypeError, ValueError) as exc:
                raise SolContextUnavailable("Enquête Sol illisible.") from exc
            sent = len(history) + len(output)
            return output, usage

        return investigate
