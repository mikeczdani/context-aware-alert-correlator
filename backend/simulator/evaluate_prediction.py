"""
simulator/evaluate_prediction.py – a hibaelőrejelzés kiértékelése

A forgatókönyvek "timeline" szekciójából (szolgáltatásonkénti hibaarány-idősor)
visszajátssza az időt: minden vizsgált időpontban (as_of) csak az addigi mintákat
adja az előrejelzőnek, majd összeveti a jóslatot azzal, ami a későbbi mintákban
ténylegesen történt.

Három módszert hasonlít össze:
  trend      – csak a lineáris trend (gráf nélkül)
  gráf       – csak a gráf: minden hibás csomóponttól függő szolgáltatás, időbecslés nélkül
  gráf+trend – a fault_predictor.predict_faults: a gráf dönt, a trend időbecslést ad

Mérőszámok (az összes forgatókönyv és időpont összevonva):
  precision – a jósoltak hányada bizonyult igaznak
  recall    – a ténylegesen hibássá válók hányada, amit előre jeleztünk
  ETA db    – hány helyesen jósolt esethez tartozik időbecslés
  MAE       – a jósolt és a tényleges hibásodási idő átlagos eltérése (mp),
              azokra a helyes jóslatokra, amelyeknél van időbecslés

Használat (a backend/ mappából):
    python -m simulator.evaluate_prediction

Korlát: az idősorok szintetikusak (kézzel írt, a scenarios/*.json-ban), a kiértékelés
ezért a módszer működését szemlélteti, nem valós rendszeren mért pontosságot.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set

import networkx as nx

from app.engine.fault_predictor import (
    ALERT_THRESHOLD,
    HORIZON_SECONDS,
    MIN_SAMPLES,
    graph_risk,
    predict_faults,
    seconds_to_threshold,
)
from app.engine.graph_correlator import build_topology_graph
from app.schemas.topology import KialiGraph

SCENARIOS_DIR = Path(__file__).resolve().parent.parent / "scenarios"

SCENARIO_FILES = {
    "cascading_db_timeout": "02_cascading_latency.json",
    "mixed_storm": "03_mixed_failure.json",
}


# ---------------------------------------------------------------------------
# Módszerek: (gráf, hibás halmaz, addigi idősorok, mintavételi idő) → {service: eta}
# ---------------------------------------------------------------------------

Method = Callable[
    [nx.DiGraph, Set[str], Dict[str, List[float]], float], Dict[str, Optional[float]]
]


def method_graph_trend(graph, failing, history, interval) -> Dict[str, Optional[float]]:
    preds = predict_faults(graph, failing, history, interval)
    return {p.service: p.eta_seconds for p in preds}


def method_trend_only(graph, failing, history, interval) -> Dict[str, Optional[float]]:
    out: Dict[str, Optional[float]] = {}
    for service, series in history.items():
        if service in failing:
            continue
        eta = seconds_to_threshold(series, interval)
        if eta is not None and eta <= HORIZON_SECONDS:
            out[service] = eta
    return out


def method_graph_only(graph, failing, history, interval) -> Dict[str, Optional[float]]:
    rates = {s: history[s][-1] for s in failing if s in history}
    return {
        service: None  # a csak-gráf módszer nem ad időbecslést
        for service in history
        if service not in failing
        and graph_risk(graph, service, failing, rates) is not None
    }


METHODS: Dict[str, Method] = {
    "trend": method_trend_only,
    "gráf": method_graph_only,
    "gráf+trend": method_graph_trend,
}


# ---------------------------------------------------------------------------
# Kiértékelés
# ---------------------------------------------------------------------------

@dataclass
class Tally:
    tp: int = 0
    fp: int = 0
    fn: int = 0
    abs_errors: List[float] = field(default_factory=list)

    @property
    def precision(self) -> Optional[float]:
        return self.tp / (self.tp + self.fp) if (self.tp + self.fp) else None

    @property
    def recall(self) -> Optional[float]:
        return self.tp / (self.tp + self.fn) if (self.tp + self.fn) else None

    @property
    def mae(self) -> Optional[float]:
        return sum(self.abs_errors) / len(self.abs_errors) if self.abs_errors else None


def _load(scenario_id: str):
    with open(SCENARIOS_DIR / SCENARIO_FILES[scenario_id], encoding="utf-8") as f:
        data = json.load(f)
    graph = build_topology_graph(KialiGraph.model_validate(data["kiali_graph"]))
    timeline = data["timeline"]
    return graph, timeline["error_rate"], float(timeline["interval_seconds"])


def _actual_fail_times(
    series: List[float], as_of: int, interval: float
) -> Optional[float]:
    """Hány mp múlva lépi át a küszöböt a horizonton belül (None, ha nem)."""
    for idx in range(as_of + 1, len(series)):
        t = (idx - as_of) * interval
        if t > HORIZON_SECONDS:
            break
        if series[idx] >= ALERT_THRESHOLD:
            return t
    return None


def evaluate_scenario(scenario_id: str, tallies: Dict[str, Tally]) -> None:
    graph, full, interval = _load(scenario_id)
    n = len(next(iter(full.values())))

    # Időpontok: legyen elég múltbeli minta, és maradjon legalább 2 jövőbeli
    for as_of in range(MIN_SAMPLES - 1, n - 2):
        history = {s: series[: as_of + 1] for s, series in full.items()}
        failing = {s for s, series in history.items() if series[-1] >= ALERT_THRESHOLD}
        if not failing:
            continue

        truth = {
            s: t
            for s, series in full.items()
            if s not in failing
            for t in [_actual_fail_times(series, as_of, interval)]
            if t is not None
        }

        for name, method in METHODS.items():
            predicted = method(graph, failing, history, interval)
            tally = tallies[name]
            for service, eta in predicted.items():
                if service in truth:
                    tally.tp += 1
                    if eta is not None:
                        tally.abs_errors.append(abs(eta - truth[service]))
                else:
                    tally.fp += 1
            tally.fn += len(set(truth) - set(predicted))


def _fmt(value: Optional[float], digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def main() -> int:
    tallies = {name: Tally() for name in METHODS}
    for scenario_id in SCENARIO_FILES:
        evaluate_scenario(scenario_id, tallies)

    print(
        f"Küszöb: {ALERT_THRESHOLD:.0%}, horizont: {HORIZON_SECONDS:.0f} mp, "
        f"forgatókönyvek: {', '.join(SCENARIO_FILES)}\n"
    )
    print(
        f"{'módszer':<12}{'TP':>4}{'FP':>4}{'FN':>4}"
        f"{'precision':>11}{'recall':>9}{'ETA db':>8}{'MAE (mp)':>10}"
    )
    for name, t in tallies.items():
        print(
            f"{name:<12}{t.tp:>4}{t.fp:>4}{t.fn:>4}"
            f"{_fmt(t.precision):>11}{_fmt(t.recall):>9}"
            f"{len(t.abs_errors):>8}{_fmt(t.mae, 1):>10}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
