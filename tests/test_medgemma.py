"""Offline unit tests for linac-forensics MedGemma 2 clinical risk prioritizer & MCP host."""

from __future__ import annotations

import json
from typing import Any

from linac_forensics.medgemma_adapter import (
    OllamaMedGemmaClient,
    PhysicsIncidentSummary,
    prioritize_fleet_incident_with_medgemma,
    run_medgemma_mcp_session,
)


def test_clinical_prioritizer_separates_identical_delta_dvh_by_chart_vulnerability() -> None:
    # Identical moderate physics impact: ΔD95 = -1.8%, ΔOAR = +0.65 Gy
    phys = PhysicsIncidentSummary(
        patient_id="PT_A",
        delta_ptv_d95_pct=-1.8,
        delta_oar_d003cc_gy=0.65,
        stealth_risk=False,
    )

    def fake_reirt_cord(_m: Any, _t: Any) -> dict[str, Any]:
        return {
            "message": {
                "content": json.dumps(
                    {
                        "disease_site": "cervical spine",
                        "is_reirradiation": True,
                        "has_concurrent_radiosensitizer": False,
                        "critical_serial_oar_abutment": True,
                        "is_sbrt_or_srs": True,
                    }
                )
            }
        }

    def fake_routine_pelvis(_m: Any, _t: Any) -> dict[str, Any]:
        return {
            "message": {
                "content": json.dumps(
                    {
                        "disease_site": "pelvis",
                        "is_reirradiation": False,
                        "has_concurrent_radiosensitizer": False,
                        "critical_serial_oar_abutment": False,
                        "is_sbrt_or_srs": False,
                    }
                )
            }
        }

    v_high = prioritize_fleet_incident_with_medgemma(
        phys, "Re-irradiation C5 spine SBRT abutting spinal cord.", client=OllamaMedGemmaClient(chat_fn=fake_reirt_cord)
    )
    v_low = prioritize_fleet_incident_with_medgemma(
        phys, "Routine 30 fx pelvic palliative EBRT.", client=OllamaMedGemmaClient(chat_fn=fake_routine_pelvis)
    )
    assert v_high.triage_tier == "IMMEDIATE_PHYSICIST_MD_ESCALATION"
    assert v_low.triage_tier == "ROUTINE_NEXT_DAY_REVIEW"
    assert v_high.clinical_risk_score > v_low.clinical_risk_score + 40.0


def test_medgemma_mcp_session_dispatches_linac_tool() -> None:
    calls = {"n": 0}

    def fake_mcp(_m: Any, tools: Any) -> dict[str, Any]:
        assert tools and len(tools) == 10
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "linac_forecast_tg142_rul",
                                "arguments": {"machine_id": "TrueBeam-01", "action_limit": 0.70},
                            }
                        }
                    ],
                }
            }
        return {"message": {"role": "assistant", "content": "Kalman TG-142 RUL forecast complete."}}

    trace = run_medgemma_mcp_session(
        "Forecast TG-142 remaining useful life for TrueBeam-01.",
        client=OllamaMedGemmaClient(chat_fn=fake_mcp),
    )
    assert len(trace.tool_calls) == 1
    assert trace.tool_calls[0]["tool"] == "linac_forecast_tg142_rul"
    assert trace.tool_calls[0]["is_error"] is False
