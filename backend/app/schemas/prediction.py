"""
schemas/prediction.py – A hibaelőrejelzés replay végpontjának válaszmodelljei

A GET /api/v1/predictions/{scenario_id}?step=N válasza: a forgatókönyv idősorának
egyetlen időpontja ("kocka"), az akkori állapottal és az előrejelzéssel.

Ez a modell NEM része a CorrelatedIncident-nek, és nem kerül Redis-be.
"""

from __future__ import annotations

from enum import Enum
from typing import List, Optional

from pydantic import BaseModel

from app.schemas.topology import KialiGraph


class PredictionState(str, Enum):
    """
    Egy csomópont állapota az adott időpontban.

      FAILING:  a hibaarány a riasztási küszöb fölött van
      AT_RISK:  még nem hibás, de függ egy hibás csomóponttól (az előrejelző jelöli)
      OK:       nem hibás és nem veszélyeztetett
      NO_DATA:  a forgatókönyv idősora nem tartalmaz adatot erről a szolgáltatásról
    """

    FAILING = "FAILING"
    AT_RISK = "AT_RISK"
    OK = "OK"
    NO_DATA = "NO_DATA"


class PredictionNode(BaseModel):
    """
    Egy szolgáltatás állapota és előrejelzése egy időpontban.

      error_rate:          a hibaarány az adott időpontban (None, ha NO_DATA)
      risk:                gráf-alapú kockázat (csak AT_RISK esetén > 0)
      via:                 a kockázatot adó hibás függőség (csak AT_RISK)
      eta_seconds:         az előrejelzés: ennyi mp múlva éri el a küszöböt
                           (None, ha nincs emelkedő trend a horizonton belül)
      actual_in_seconds:   a VALÓSÁG: a teljes idősor szerint ennyi mp múlva lépi
                           át ténylegesen a küszöböt a horizonton belül (None, ha nem).
                           Csak AT_RISK és OK csomópontokra van kitöltve. Az előrejelző
                           ezt nem használja, csak az összevetéshez jelenik meg.
    """

    service: str
    state: PredictionState
    error_rate: Optional[float] = None
    risk: float = 0.0
    via: Optional[str] = None
    eta_seconds: Optional[float] = None
    actual_in_seconds: Optional[float] = None


class PredictionFrame(BaseModel):
    """
    A replay egy időpontja.

      step / steps:    az aktuális minta indexe (0-tól) / a minták száma
      time_seconds:    az időpont a forgatókönyv elejétől számítva
      topology:        a forgatókönyv gráfja, hogy a replay ne függjön a Redis-től
                       és az incidensek futtatásától
    """

    scenario_id: str
    step: int
    steps: int
    interval_seconds: float
    time_seconds: float
    threshold: float
    horizon_seconds: float
    nodes: List[PredictionNode]
    topology: KialiGraph
