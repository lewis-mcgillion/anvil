"""Bridge passive Google ADK events into an active Anvil SDK run."""

from typing import Any

from anvil import Invocation, RunCapture

from . import Ineligible


class SDKSink:
    def __init__(self, run: RunCapture):
        self._run = run
        self._open: dict[tuple[str, str, str, str, str | None], Invocation] = {}

    @staticmethod
    def _key(kind: str, correlation: dict[str, Any]) -> tuple[str, str, str, str, str | None]:
        return (
            kind.split(".", 1)[0],
            correlation["adk_invocation_id"],
            correlation["branch"],
            correlation["agent_name"],
            correlation["function_call_id"],
        )

    def __call__(
        self, kind: str, payload: dict[str, Any], correlation: dict[str, Any],
    ) -> None:
        if kind == "message.created":
            self._run.emit(kind, payload)
            return

        key = self._key(kind, correlation)
        if kind.endswith(".requested"):
            if key in self._open:
                raise Ineligible("invocation already has a pending request")
            invocation = self._run.invocation()
            self._open[key] = invocation
        elif kind == "model.chunk":
            try:
                invocation = self._open[key]
            except KeyError:
                raise Ineligible("model chunk has no pending request") from None
        elif kind.endswith((".completed", ".failed")):
            try:
                invocation = self._open.pop(key)
            except KeyError:
                raise Ineligible("completion has no pending request") from None
        else:
            raise Ineligible(f"unsupported capture event: {kind}")
        self._run.emit(kind, payload, invocation=invocation)
