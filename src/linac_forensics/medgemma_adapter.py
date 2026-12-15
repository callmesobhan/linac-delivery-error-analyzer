"""Local MedGemma 2 Clinical Risk Prioritizer & Zero-PHI MCP Host for linac-forensics.

Adds the missing clinical vulnerability context layer on top of linac-forensics' deterministic
delivery physics engine (`ΔDVH`, 95% ellipsoidal stealth risks, Fleet-Safe Routing Matrix):
  1. `prioritize_fleet_incident_with_medgemma`: extracts patient-specific clinical risk multipliers
     from unstructured oncology chart notes (re-irradiation history, concurrent radiosensitizers,
     serial OAR abutment <=3 mm, SBRT/SRS hypofractionation, disease site) and deterministically
     combines them with physics-computed `ΔPTV D95`, `ΔOAR D0.03cc`, stealth risk, and fleet backup
     availability to assign a transparent priority score (0-100) and triage tier:
       - `IMMEDIATE_PHYSICIST_MD_ESCALATION`
       - `SAME_DAY_REROUTE`
       - `ROUTINE_NEXT_DAY_REVIEW`
  2. `run_medgemma_mcp_session`: connects local MedGemma 2 native tool calling directly to all 10
     provenance-gated `TOOL_SPECS` + `dispatch_tool` in `linac_forensics.harness.mcp_server`.

RESEARCH SOFTWARE — NOT A MEDICAL DEVICE.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from linac_forensics.harness.mcp_server import TOOL_SPECS, dispatch_tool

ChatFn = Callable[[list[dict[str, Any]], list[dict[str, Any]] | None], dict[str, Any]]

_JSON_BLOCK = re.compile(r"\{[\s\S]*\}")
_THOUGHT_BLOCK = re.compile(r"<(?:thought|think)>[\s\S]*?</(?:thought|think)>", re.IGNORECASE)


def _parse_json_object(raw: str) -> dict[str, Any]:
    cleaned = _THOUGHT_BLOCK.sub("", raw or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    m = _JSON_BLOCK.search(cleaned)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return {}


class OllamaMedGemmaClient:
    """Zero-dependency stdlib HTTP client for local Ollama MedGemma 2."""

    def __init__(
        self,
        model: str = "medgemma2",
        base_url: str = "http://127.0.0.1:11434",
        *,
        timeout: float = 120.0,
        think: bool = False,
        chat_fn: ChatFn | None = None,
    ) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.think = think
        self._chat_fn = chat_fn

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
    ) -> dict[str, Any]:
        if self._chat_fn is not None:
            return self._chat_fn(messages, tools)

        payload: dict[str, Any] = {
            "model": self.model,
            "stream": False,
            # Thinking mode ensures reliable tool routing across all 10 linac-forensics MCP tools.
            "think": True if tools else self.think,
            "options": {"temperature": 0.0, "num_predict": 1536},
            "messages": messages,
        }
        if json_mode and not tools:
            payload["format"] = "json"
        if tools:
            payload["tools"] = tools

        req = urllib.request.Request(
            f"{self.base_url}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"MedGemma 2 Ollama request failed ({self.base_url}, model={self.model!r}): {exc}"
            ) from exc


@dataclass(frozen=True)
class PhysicsIncidentSummary:
    """Deterministic delivery-forensics summary for one patient on a degraded linac."""

    patient_id: str
    delta_ptv_d95_pct: float  # negative = target underdose (e.g., -2.8%)
    delta_oar_d003cc_gy: float  # positive = OAR overdose (e.g., +0.85 Gy)
    stealth_risk: bool = False
    reroute_available: bool = True
    recommended_backup_linac: str | None = "TrueBeam-02"


@dataclass(frozen=True)
class ClinicalPriorityVerdict:
    """Combined deterministic physics + MedGemma 2 clinical-context escalation verdict."""

    patient_id: str
    disease_site: str
    is_reirradiation: bool
    has_concurrent_radiosensitizer: bool
    critical_serial_oar_abutment: bool
    is_sbrt_or_srs: bool
    clinical_risk_score: float  # 0..100 deterministic composite
    triage_tier: str  # "IMMEDIATE_PHYSICIST_MD_ESCALATION" | "SAME_DAY_REROUTE" | "ROUTINE_NEXT_DAY_REVIEW"
    clinical_factors: list[str]
    rationale: str


_CHART_CONTEXT_SYSTEM = (
    "You are a radiation oncology clinical physicist extracting patient vulnerability factors from a "
    "treatment chart note after a linac MLC/delivery fault is detected.\n"
    "Extract ONLY explicitly supported facts into STRICT JSON:\n"
    "1. `disease_site` (str): concise anatomical site (e.g. 'cervical spine', 'oropharynx', 'prostate', 'pelvis').\n"
    "2. `is_reirradiation` (bool): true if patient had PRIOR overlapping/in-field radiotherapy to this region.\n"
    "3. `has_concurrent_radiosensitizer` (bool): true if receiving concurrent chemotherapy/radiosensitizer "
    "(e.g. cisplatin, carboplatin, cetuximab, temozolomide, capecitabine, 5-FU).\n"
    "4. `critical_serial_oar_abutment` (bool): true if PTV abuts or lies within <=3 mm of a critical serial OAR "
    "(spinal cord, brainstem, optic chiasm/nerves, brachial plexus, bowel/esophagus near tolerance).\n"
    "5. `is_sbrt_or_srs` (bool): true if high-dose hypofractionated SBRT / SRS (typically <=5 fractions or >=5 Gy/fx).\n"
    "Return ONLY valid JSON: "
    '{"disease_site": str, "is_reirradiation": bool, "has_concurrent_radiosensitizer": bool, '
    '"critical_serial_oar_abutment": bool, "is_sbrt_or_srs": bool}'
)


def prioritize_fleet_incident_with_medgemma(
    physics: PhysicsIncidentSummary,
    chart_note: str,
    *,
    client: OllamaMedGemmaClient | None = None,
    model: str = "medgemma2",
    base_url: str = "http://127.0.0.1:11434",
) -> ClinicalPriorityVerdict:
    """Extract clinical vulnerability context via MedGemma 2 and compute deterministic escalation priority."""
    mg = client or OllamaMedGemmaClient(model=model, base_url=base_url)
    resp = mg.chat(
        [
            {"role": "system", "content": _CHART_CONTEXT_SYSTEM},
            {"role": "user", "content": f"Extract clinical vulnerability context from this chart note:\n\n{chart_note}"},
        ],
        json_mode=True,
    )
    d = _parse_json_object(str((resp.get("message") or {}).get("content") or ""))

    site = str(d.get("disease_site") or "unspecified").strip()
    is_reirt = bool(d.get("is_reirradiation", False))
    chemo = bool(d.get("has_concurrent_radiosensitizer", False))
    oar_abut = bool(d.get("critical_serial_oar_abutment", False))
    is_sbrt = bool(d.get("is_sbrt_or_srs", False))

    # Deterministic composite score (physics impact + clinical vulnerability multipliers)
    phys_score = (
        min(35.0, abs(min(0.0, physics.delta_ptv_d95_pct)) * 6.0)
        + min(35.0, max(0.0, physics.delta_oar_d003cc_gy) * 20.0)
        + (15.0 if physics.stealth_risk else 0.0)
    )
    clin_bonus = 0.0
    factors: list[str] = []
    if is_reirt:
        clin_bonus += 28.0
        factors.append("REIRRADIATION_CUMULATIVE_TOLERANCE_RISK")
    if oar_abut:
        clin_bonus += 22.0
        factors.append("CRITICAL_SERIAL_OAR_ABUTMENT")
    if is_sbrt:
        clin_bonus += 20.0
        factors.append("SBRT_SRS_HIGH_DOSE_PER_FRACTION")
    if chemo:
        clin_bonus += 10.0
        factors.append("CONCURRENT_RADIOSENSITIZER")

    score = round(min(100.0, phys_score + clin_bonus), 1)

    # Deterministic escalation policy:
    # - Immediate Physicist + MD escalation if severe physics error OR score >= 60 OR (re-RT/SBRT + OAR abutment with non-trivial ΔOAR/ΔD95)
    severe_physics = (physics.delta_oar_d003cc_gy >= 1.5) or (physics.delta_ptv_d95_pct <= -4.0)
    high_clinical_hazard = (is_reirt and oar_abut) or (is_sbrt and oar_abut) or (is_reirt and is_sbrt)
    nontrivial_phys = (physics.delta_oar_d003cc_gy >= 0.4) or (physics.delta_ptv_d95_pct <= -1.5) or physics.stealth_risk

    if severe_physics or score >= 60.0 or (high_clinical_hazard and nontrivial_phys):
        tier = "IMMEDIATE_PHYSICIST_MD_ESCALATION"
        rationale = (
            f"HOLD treatment immediately (score {score}/100): ΔD95={physics.delta_ptv_d95_pct:+.1f}%, "
            f"ΔOAR={physics.delta_oar_d003cc_gy:+.2f} Gy compounded by {', '.join(factors) or 'severe delivery error'}."
        )
    elif score >= 28.0 or (nontrivial_phys and (chemo or oar_abut or is_sbrt or is_reirt)):
        tier = "SAME_DAY_REROUTE"
        rationale = (
            f"Same-day fleet reroute to {physics.recommended_backup_linac or 'verified backup linac'} "
            f"(score {score}/100): moderate delivery perturbation with {', '.join(factors) or 'clinical sensitivity'}."
        )
    else:
        tier = "ROUTINE_NEXT_DAY_REVIEW"
        rationale = (
            f"Routine next-day physics review (score {score}/100): minor ΔDVH without critical re-RT/SBRT/OAR-abutment risk."
        )

    return ClinicalPriorityVerdict(
        patient_id=physics.patient_id,
        disease_site=site,
        is_reirradiation=is_reirt,
        has_concurrent_radiosensitizer=chemo,
        critical_serial_oar_abutment=oar_abut,
        is_sbrt_or_srs=is_sbrt,
        clinical_risk_score=score,
        triage_tier=tier,
        clinical_factors=factors,
        rationale=rationale,
    )


@dataclass
class MCPSessionTrace:
    """Auditable trace of a local MedGemma 2 native tool-calling session over linac-forensics MCP tools."""

    prompt: str
    final_answer: str
    tool_calls: list[dict[str, Any]]
    rounds: int


def run_medgemma_mcp_session(
    prompt: str,
    *,
    client: OllamaMedGemmaClient | None = None,
    model: str = "medgemma2",
    base_url: str = "http://127.0.0.1:11434",
    max_rounds: int = 5,
) -> MCPSessionTrace:
    """Drive linac-forensics' 10 deterministic MCP tools locally using MedGemma 2 native tool calling."""
    mg = client or OllamaMedGemmaClient(model=model, base_url=base_url)
    tools = [
        {
            "type": "function",
            "function": {
                "name": s["name"],
                "description": s["description"],
                "parameters": s["inputSchema"],
            },
        }
        for s in TOOL_SPECS
    ]
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                "You are a local radiotherapy linac-forensics physics assistant. NEVER guess ΔDVH, "
                "causal BIC fault attribution, or Kalman TG-142 RUL days—ALWAYS invoke the deterministic "
                "linac-forensics tools and quote their exact numerical outputs."
            ),
        },
        {"role": "user", "content": prompt},
    ]
    executed: list[dict[str, Any]] = []
    final_text = ""
    rounds = 0
    for _ in range(max_rounds):
        rounds += 1
        resp = mg.chat(messages, tools=tools)
        msg = resp.get("message") or {}
        messages.append(msg)
        calls = msg.get("tool_calls") or []
        if not calls:
            final_text = str(msg.get("content") or "")
            break
        for tc in calls:
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "")
            raw_args = fn.get("arguments") or {}
            if isinstance(raw_args, str):
                raw_args = _parse_json_object(raw_args)
            try:
                out = dispatch_tool(name, dict(raw_args))
                is_err = False
            except Exception as exc:  # noqa: BLE001
                out = {"error": str(exc)}
                is_err = True
            executed.append({"tool": name, "arguments": raw_args, "output": out, "is_error": is_err})
            messages.append({"role": "tool", "name": name, "content": json.dumps(out)})
    return MCPSessionTrace(prompt=prompt, final_answer=final_text, tool_calls=executed, rounds=rounds)
