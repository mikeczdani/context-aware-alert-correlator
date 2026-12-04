"""
api/prediction_routes.py – Hibaelőrejelzés replay végpont

  GET /api/v1/predictions/{scenario_id}?step=N

A forgatókönyv `timeline` szekciójából (szintetikus hibaarány-idősor) visszajátssza az
időt: az N. időpontig ismert mintákat adja a fault_predictor-nak, és visszaadja az
akkori állapotot, az előrejelzést és (összevetésül) a későbbi valóságot.

Miért replay és nem az élő webhook-útvonal?
  A MOCK forgatókönyvek gráfja a VÉGÁLLAPOTOT írja le, ahol már minden szolgáltatás
  hibás, így nincs mit előrejelezni. A replay időlépésenként mutatja meg, mikor mit
  lehetett volna tudni.

A végpont nem használ Redis-t, és nem módosít semmit.
Nem fut zajszűrés: a timeline csak valódi hibákat tartalmaz (lásd a JSON megjegyzését).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List

from fastapi import APIRouter, HTTPException, Query, status

from app.collectors.kiali_collector import SCENARIO_FILE_MAP
from app.core.config import settings
from app.engine.fault_predictor import (
    ALERT_THRESHOLD,
    HORIZON_SECONDS,
    first_crossing_seconds,
    predict_faults,
)
from app.engine.graph_correlator import build_topology_graph
from app.schemas.prediction import PredictionFrame, PredictionNode, PredictionState
from app.schemas.topology import KialiGraph

router = APIRouter(prefix="/api/v1", tags=["Prediction"])

_BACKEND_ROOT = Path(__file__).parent.parent.parent
_SCENARIOS_DIR = _BACKEND_ROOT / settings.SCENARIOS_DIR


def _load_scenario(scenario_id: str) -> dict:
    filename = SCENARIO_FILE_MAP.get(scenario_id)
    if filename is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown scenario_id: '{scenario_id}'. Available: {list(SCENARIO_FILE_MAP)}",
        )
    filepath = _SCENARIOS_DIR / filename
    if not filepath.exists():
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Scenario file not found: {filepath}",
        )
    with open(filepath, encoding="utf-8") as f:
        return json.load(f)


@router.get(
    "/predictions/{scenario_id}",
    response_model=PredictionFrame,
    summary="Hibaelőrejelzés egy időpontban (replay)",
    description=(
        "A forgatókönyv timeline szekciójának N. időpontjához visszaadja a csomópontok "
        "állapotát (FAILING / AT_RISK / OK / NO_DATA), az előrejelzést (eta_seconds) "
        "és az összevetéshez a tényleges későbbi küszöbátlépést (actual_in_seconds)."
    ),
)
async def get_prediction_frame(
    scenario_id: str,
    step: int = Query(0, ge=0, description="Az idősor mintaindexe (0-tól)."),
) -> PredictionFrame:
    data = _load_scenario(scenario_id)

    timeline = data.get("timeline")
    if not timeline:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario '{scenario_id}' has no timeline – prediction is not available.",
        )

    interval = float(timeline["interval_seconds"])
    full: Dict[str, List[float]] = timeline["error_rate"]
    steps = len(next(iter(full.values())))

    if step >= steps:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"step must be between 0 and {steps - 1}.",
        )

    topology = KialiGraph.model_validate(data["kiali_graph"])
    graph = build_topology_graph(topology)

    # Az előrejelző csak az adott időpontig ismert mintákat látja.
    history = {service: series[: step + 1] for service, series in full.items()}
    failing = {s for s, series in history.items() if series[-1] >= ALERT_THRESHOLD}

    predictions = {
        p.service: p
        for p in predict_faults(graph, failing, history, interval)
    }

    nodes: List[PredictionNode] = []
    for node in topology.nodes:
        service = node.service

        if service not in full:
            nodes.append(PredictionNode(service=service, state=PredictionState.NO_DATA))
            continue

        rate = history[service][-1]

        if service in failing:
            nodes.append(PredictionNode(
                service=service, state=PredictionState.FAILING, error_rate=rate,
            ))
            continue

        actual = first_crossing_seconds(full[service], step, interval)
        prediction = predictions.get(service)

        if prediction is not None:
            nodes.append(PredictionNode(
                service=service,
                state=PredictionState.AT_RISK,
                error_rate=rate,
                risk=prediction.risk,
                via=prediction.via,
                eta_seconds=prediction.eta_seconds,
                actual_in_seconds=actual,
            ))
        else:
            nodes.append(PredictionNode(
                service=service,
                state=PredictionState.OK,
                error_rate=rate,
                actual_in_seconds=actual,
            ))

    return PredictionFrame(
        scenario_id=scenario_id,
        step=step,
        steps=steps,
        interval_seconds=interval,
        time_seconds=step * interval,
        threshold=ALERT_THRESHOLD,
        horizon_seconds=HORIZON_SECONDS,
        nodes=nodes,
        topology=topology,
    )
