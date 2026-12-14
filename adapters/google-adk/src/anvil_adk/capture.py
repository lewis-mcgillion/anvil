"""Send passive Google ADK capture through an active Anvil SDK run.

``RunCapture.emit`` applies the client's ``RedactionPolicy`` before the event
reaches the exporter, spool or transport, so nothing unredacted is persisted.
"""

from typing import Any

from anvil import Invocation, RunCapture

from . import Ineligible

_Key = tuple[str, str, str, str, str | None]


class SDKSink:
    """A ``CapturePlugin`` sink that emits each ADK event on ``run``.

    ADK reports a request and its completion from separate callbacks, so one
    SDK ``Invocation`` is held open per call until its completion or failure.
    Sealing pairs the two by that invocation ID.
    """

    def __init__(self, run: RunCapture):
        self._run = run
        self._open: dict[_Key, Invocation] = {}

    def __call__(self, kind: str, payload: dict[str, Any], correlation: dict[str, Any]) -> None:
        if kind == "message.created":
            self._run.emit(kind, payload)
            return
        key = (
            kind.split(".", 1)[0], correlation["adk_invocation_id"], correlation["branch"],
            correlation["agent_name"], correlation["function_call_id"],
        )
        if kind.endswith(".requested"):
            if key in self._open:
                raise Ineligible("overlapping calls have an ambiguous causal identity")
            invocation = self._open[key] = self._run.invocation()
        elif kind == "model.chunk" and key in self._open:
            invocation = self._open[key]
        elif kind.endswith((".completed", ".failed")) and key in self._open:
            invocation = self._open.pop(key)
        else:
            raise Ineligible(f"{kind} has no unambiguous pending request")
        self._run.emit(kind, payload, invocation=invocation)
