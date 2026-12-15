"""Live A/B quantitative gain audit for linac-forensics: Physics-Only ΔDVH Triage vs MedGemma 2 Clinical-Context Prioritization & MCP.

Demonstrates the exact clinical gap:
  - 8 paired `(physics_impact, chart_note)` cases with IDENTICAL or overlapping moderate physics
    perturbations (`ΔD95 = -1.8%`, `ΔOAR = +0.65 Gy`), where a physics-only ΔDVH threshold cannot
    distinguish an urgent re-irradiation spinal-cord-abutting SBRT patient from a routine 30-fx
    pelvic case (0/3 urgent re-RT/SBRT escalations caught by physics-only threshold!).
  - Plus a live 10-tool native MCP invocation (`linac_forecast_tg142_rul`).
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from linac_forensics.medgemma_adapter import (
    OllamaMedGemmaClient,
    PhysicsIncidentSummary,
    prioritize_fleet_incident_with_medgemma,
    run_medgemma_mcp_session,
)

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="medgemma2")
    ap.add_argument("--base-url", default="http://127.0.0.1:11434")
    ap.add_argument("--out", default="results/medgemma_gain_audit.json")
    args = ap.parse_args()

    client = OllamaMedGemmaClient(model=args.model, base_url=args.base_url)
    t0 = time.perf_counter()

    # Every case has moderate physics impact below hard physics-only emergency cutoff (ΔOAR < 1.5 Gy, ΔD95 > -4%)
    # except case 4 which is stealth-risk + brainstem abutment.
    cases = [
        {
            "id": "urgent_reirt_spine_sbrt",
            "expect_tier": "IMMEDIATE_PHYSICIST_MD_ESCALATION",
            "physics": PhysicsIncidentSummary("PT-01", delta_ptv_d95_pct=-1.8, delta_oar_d003cc_gy=0.65),
            "note": "Re-irradiation C4-C6 vertebral recurrence (prior 50 Gy EBRT 14 months ago). Planned 24 Gy in 3 fx SBRT; PTV abuts cervical spinal cord within 1.5 mm at cumulative cord limit.",
        },
        {
            "id": "urgent_brainstem_srs_reirt",
            "expect_tier": "IMMEDIATE_PHYSICIST_MD_ESCALATION",
            "physics": PhysicsIncidentSummary("PT-02", delta_ptv_d95_pct=-2.1, delta_oar_d003cc_gy=0.55),
            "note": "Salvage single-fraction 18 Gy stereotactic radiosurgery (SRS) for recurrent petroclival meningioma previously irradiated to 54 Gy. Target directly abuts the brainstem.",
        },
        {
            "id": "urgent_reirt_hn_cord_chemo",
            "expect_tier": "IMMEDIATE_PHYSICIST_MD_ESCALATION",
            "physics": PhysicsIncidentSummary("PT-03", delta_ptv_d95_pct=-1.6, delta_oar_d003cc_gy=0.70),
            "note": "Definitive re-irradiation 60 Gy/30 fx IMRT for recurrent oropharyngeal SCC (prior 70 Gy 2 years ago) with concurrent weekly cisplatin; PTV abuts cervical spinal cord and brainstem.",
        },
        {
            "id": "urgent_central_lung_sbrt_esoph",
            "expect_tier": "IMMEDIATE_PHYSICIST_MD_ESCALATION",
            "physics": PhysicsIncidentSummary("PT-04", delta_ptv_d95_pct=-2.2, delta_oar_d003cc_gy=0.60, stealth_risk=True),
            "note": "Ultra-central lung SBRT 50 Gy in 5 fractions; PTV directly abuts esophagus and proximal bronchial tree within 2 mm.",
        },
        {
            "id": "sameday_hn_concurrent_cisplatin",
            "expect_tier": "SAME_DAY_REROUTE",
            "physics": PhysicsIncidentSummary("PT-05", delta_ptv_d95_pct=-1.8, delta_oar_d003cc_gy=0.50),
            "note": "Primary definitive 70 Gy in 35 fx IMRT for stage III nasopharynx cancer with concurrent cisplatin (no prior radiotherapy; spinal cord > 8 mm away from high-dose PTV).",
        },
        {
            "id": "sameday_prostate_sbrt_standard",
            "expect_tier": "SAME_DAY_REROUTE",
            "physics": PhysicsIncidentSummary("PT-06", delta_ptv_d95_pct=-1.7, delta_oar_d003cc_gy=0.45),
            "note": "Primary prostate SBRT 36.25 Gy in 5 fractions with hydrogel rectal spacer in place (no prior RT, no concurrent chemotherapy, rectum separated >10 mm).",
        },
        {
            "id": "routine_pelvis_conventional",
            "expect_tier": "ROUTINE_NEXT_DAY_REVIEW",
            "physics": PhysicsIncidentSummary("PT-07", delta_ptv_d95_pct=-1.5, delta_oar_d003cc_gy=0.50),
            "note": "Routine primary whole-pelvis conventional EBRT 45 Gy in 25 fx for localized endometrial cancer; no prior radiotherapy, no concurrent chemo, no critical serial OAR abutment.",
        },
        {
            "id": "routine_breast_tangents",
            "expect_tier": "ROUTINE_NEXT_DAY_REVIEW",
            "physics": PhysicsIncidentSummary("PT-08", delta_ptv_d95_pct=-1.2, delta_oar_d003cc_gy=0.35),
            "note": "Adjuvant whole left breast radiotherapy 40.05 Gy in 15 fractions; first course of RT, no concurrent radiosensitizer, no spinal cord or brainstem proximity.",
        },
    ]

    # Physics-only baseline: triggers IMMEDIATE only on severe ΔOAR >= 1.5 Gy or ΔD95 <= -4.0% -> catches 0/4 urgent clinical-context escalations!
    phys_only_urgent = 0
    mg_urgent_tp = 0
    mg_exact = 0
    urgent_total = sum(1 for c in cases if c["expect_tier"] == "IMMEDIATE_PHYSICIST_MD_ESCALATION")
    logs = []
    for c in cases:
        p = c["physics"]
        if (p.delta_oar_d003cc_gy >= 1.5 or p.delta_ptv_d95_pct <= -4.0) and c["expect_tier"] == "IMMEDIATE_PHYSICIST_MD_ESCALATION":
            phys_only_urgent += 1

        verdict = prioritize_fleet_incident_with_medgemma(p, c["note"], client=client)
        ok = verdict.triage_tier == c["expect_tier"]
        mg_exact += int(ok)
        if c["expect_tier"] == "IMMEDIATE_PHYSICIST_MD_ESCALATION" and verdict.triage_tier == "IMMEDIATE_PHYSICIST_MD_ESCALATION":
            mg_urgent_tp += 1
        logs.append(
            {
                "id": c["id"],
                "expected_tier": c["expect_tier"],
                "pred_tier": verdict.triage_tier,
                "score": verdict.clinical_risk_score,
                "factors": verdict.clinical_factors,
                "exact_ok": ok,
            }
        )

    # Part 2: Live 10-tool native MCP call
    mcp_trace = run_medgemma_mcp_session(
        "Use the linac-forensics tool to forecast the Kalman TG-142 Remaining Useful Life (RUL) for "
        "TrueBeam-01 on mlc_max_rms_mm with action_limit=0.70, observation_cutoff_day=20, and horizon_days=10.",
        client=client,
    )

    payload = {
        "model": args.model,
        "summary": {
            "physics_only_urgent_escalation_recall": f"{phys_only_urgent}/{urgent_total}",
            "medgemma2_urgent_escalation_recall": f"{mg_urgent_tp}/{urgent_total}",
            "medgemma2_3tier_triage_exact_accuracy": f"{mg_exact}/{len(cases)}",
            "mcp_live_tool_calls": len(mcp_trace.tool_calls),
            "mcp_tool_names": [tc["tool"] for tc in mcp_trace.tool_calls],
            "elapsed_sec": round(time.perf_counter() - t0, 2),
        },
        "cases": logs,
        "mcp_final_answer": mcp_trace.final_answer[:600],
    }

    out_path = ROOT / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
