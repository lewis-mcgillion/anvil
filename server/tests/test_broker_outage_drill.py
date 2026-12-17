"""Broker-outage drill: the model provider refuses every connection the broker opens.

Live-model dispatch exists only in the broker (`anvil_server.broker_policy`);
no job dispatches through it yet, because the API rejects live re-execution.
So this drill drives the broker directly, with an approved operator profile,
and the kernel refuses each connection it opens. It needs no database.
"""

import pytest

from anvil_server.broker_policy import (BrokerDenied, BudgetLedger, LiveBudget, OperatorProfile,
                                        dispatch_operator_profile)
from failure_drills import drill, refuse_provider

ENDPOINT = "https://provider.example/v1/models/example:generate"
PAYLOAD = {"model": "example-model", "messages": [{"role": "user", "content": "drill"}]}


def _ledger(ledger: BudgetLedger) -> dict:
    return {"model_calls": ledger.model_calls, "input_tokens": ledger.input_tokens,
            "output_tokens": ledger.output_tokens, "micro_usd": ledger.micro_usd}


@pytest.mark.asyncio
async def test_refused_provider_is_metered_once_per_dispatch_without_fallback(monkeypatch, request):
    with drill("broker_outage", request.node) as evidence:
        attempts = refuse_provider(monkeypatch)
        ledger = BudgetLedger(LiveBudget(model_calls=2))

        def profile(approved):
            return lambda profile_id: OperatorProfile(endpoint=ENDPOINT, credential="drill-credential",
                                                      approved=approved)

        # Before dispatch: a profile the operator has not approved never connects or charges.
        with pytest.raises(BrokerDenied, match="approved opt-in") as refused:
            await dispatch_operator_profile(profile_id="drill", lookup=profile(False),
                                            payload=PAYLOAD, ledger=ledger)
        evidence["unapproved"] = {"error": str(refused.value), "connection_attempts": len(attempts),
                                  "ledger": _ledger(ledger)}
        assert (attempts, ledger.model_calls) == ([], 0)

        # After dispatch: each refused call is metered once, to the first resolved
        # address only, and fails explicitly; the broker does not retry or fall back.
        outcomes = []
        for _ in range(2):
            with pytest.raises(BrokerDenied) as failed:
                await dispatch_operator_profile(profile_id="drill", lookup=profile(True),
                                                payload=PAYLOAD, ledger=ledger)
            outcomes.append({"error": str(failed.value), "connection_attempts": len(attempts),
                             "ledger": _ledger(ledger)})
        evidence["refused_dispatches"] = outcomes
        evidence["connections_tried"] = [list(attempt) for attempt in attempts]
        assert [outcome["error"] for outcome in outcomes] == ["Model provider transport failed"] * 2
        assert attempts == [("203.0.113.10", 443)] * 2
        assert [outcome["ledger"]["model_calls"] for outcome in outcomes] == [1, 2]
        assert ledger.micro_usd == 0 and ledger.output_tokens == 0

        # The metered attempts used the call budget, so a third call is refused
        # before it can connect: an outage cannot turn into unmetered calls.
        with pytest.raises(BrokerDenied, match="budget exhausted"):
            await dispatch_operator_profile(profile_id="drill", lookup=profile(True),
                                            payload=PAYLOAD, ledger=ledger)
        evidence["over_budget"] = {"connection_attempts": len(attempts), "ledger": _ledger(ledger)}
        assert len(attempts) == 2
        evidence["scope"] = ("broker_policy.dispatch_operator_profile in process; no job dispatches "
                             "through the broker because live re-execution is rejected at the API")
