"""
engine/fault_predictor.py – Hibaterjedés-előrejelzés (gráf + trend)

A korrelációs motor (graph_correlator) azt mondja meg, MI TÖRTÉNT: melyik csomópont
a gyökérok és melyek a következmények. Ez a modul azt becsüli meg, MI FOG TÖRTÉNNI:
mely, még nem riasztó szolgáltatások fognak a közeljövőben hibássá válni.

Két egyszerű jel, eltérő szereppel:

  1. GRÁF (kire?):  egy hiba a hívási láncban felfelé terjed. Csak azok a szolgáltatások
                    kerülhetnek veszélybe, amelyek (tranzitívan) függnek egy már hibás
                    csomóponttól. A kockázat a távolsággal csillapodik:
                        risk(v) = DAMPING^d * hibaarány(hibás függőség)
                    ahol d a legrövidebb hívási út hossza v-től a hibás csomópontig.
                    EZ DÖNTI EL, hogy egy szolgáltatás szerepel-e az előrejelzésben.

  2. TREND (mikor?): a szolgáltatás saját hibaarány-idősorára egyenest illesztünk
                    (legkisebb négyzetek, az utolsó WINDOW minta), és kiszámoljuk, mikor
                    éri el a riasztási küszöböt:
                        eta = (küszöb - aktuális) / meredekség
                    Ha a hibaarány emelkedik, és a küszöböt a HORIZON_SECONDS-on belül
                    eléri, az eta ki van töltve, különben None. A trend NEM szűr.

Miért nem szűr a trend?
  Amikor a hiba egy függőségben elindul, a hívó szolgáltatás hibaaránya még lapos,
  és csak később kezd emelkedni (gyorsuló kezdet). A lineáris trend ezt nem látja,
  így szűrőként sok valódi hibásodást kihagyna (alacsony recall). A kiértékelés
  (simulator/evaluate_prediction.py) ezt számszerűen is mutatja.

A modul szándékosan egyszerű, determinisztikus, nem használ tanulást, Redis-t vagy
hálózatot, így egyedileg tesztelhető és kiértékelhető.
Korlát: a lineáris extrapoláció nem tudja, hogy egy hibaarány-emelkedés telítődik-e,
és a gráf-alapú jel minden függő szolgáltatást megjelöl, akkor is, ha az végül
nem romlik el.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set

import networkx as nx

# ---------------------------------------------------------------------------
# Paraméterek
# ---------------------------------------------------------------------------

# Ennél a hibaaránynál tekintjük a szolgáltatást hibásnak (egyezik a riasztási
# küszöbbel: 5%, lásd a forgatókönyvek riasztásainak "threshold: 5%" szövegét).
ALERT_THRESHOLD = 0.05

# Hány másodpercen belüli hibásodást jelzünk előre.
HORIZON_SECONDS = 60.0

# A trendhez használt utolsó minták száma, és az ehhez szükséges minimum.
WINDOW = 4
MIN_SAMPLES = 3

# A kockázat csillapítása hívási lépésenként (felfelé a láncon).
DAMPING = 0.5


@dataclass(frozen=True)
class PredictedFault:
    """
    Egy előrejelzett hibásodás.

      service:     a veszélyeztetett (még nem riasztó) szolgáltatás
      risk:        gráf-alapú kockázati érték (csak rangsorolásra, nem valószínűség)
      via:         az a hibás függőség, amelyik a kockázatot adja
      eta_seconds: a trend szerint ennyi másodperc múlva éri el a küszöböt;
                   None, ha nincs emelkedő trend a horizonton belül
    """

    service: str
    risk: float
    via: str
    eta_seconds: Optional[float] = None


# ---------------------------------------------------------------------------
# Trend
# ---------------------------------------------------------------------------

def linear_slope(samples: Sequence[float]) -> float:
    """
    Az egyenes meredeksége (érték / minta) a legkisebb négyzetek módszerével.
    Egyenletes mintavételt feltételez (x = 0, 1, 2, ...). Kevesebb mint 2 mintára 0.0.
    """
    n = len(samples)
    if n < 2:
        return 0.0
    mean_x = (n - 1) / 2
    mean_y = sum(samples) / n
    num = sum((i - mean_x) * (y - mean_y) for i, y in enumerate(samples))
    den = sum((i - mean_x) ** 2 for i in range(n))
    return num / den


def seconds_to_threshold(
    samples: Sequence[float],
    interval_seconds: float,
    threshold: float = ALERT_THRESHOLD,
    window: int = WINDOW,
) -> Optional[float]:
    """
    Hány másodperc múlva éri el a hibaarány a küszöböt a lineáris trend szerint.

      0.0   – már eléri vagy meghaladja
      None  – nincs elég minta, vagy a trend nem emelkedő (nem éri el)
    """
    if len(samples) < MIN_SAMPLES:
        return None

    current = samples[-1]
    if current >= threshold:
        return 0.0

    slope_per_second = linear_slope(samples[-window:]) / interval_seconds
    if slope_per_second <= 0.0:
        return None

    return (threshold - current) / slope_per_second


def first_crossing_seconds(
    series: Sequence[float],
    as_of: int,
    interval_seconds: float,
    threshold: float = ALERT_THRESHOLD,
    horizon_seconds: float = HORIZON_SECONDS,
) -> Optional[float]:
    """
    A TÉNYLEGES küszöbátlépés ideje az `as_of` indexű mintától számítva (másodperc),
    ha az a horizonton belül történik; különben None.

    Ez a kiértékelés és a replay "valóság" oldala: a teljes idősorból olvassa ki,
    mi történt az `as_of` után. Az előrejelző maga sosem használja.
    """
    for idx in range(as_of + 1, len(series)):
        elapsed = (idx - as_of) * interval_seconds
        if elapsed > horizon_seconds:
            break
        if series[idx] >= threshold:
            return elapsed
    return None


# ---------------------------------------------------------------------------
# Gráf
# ---------------------------------------------------------------------------

def graph_risk(
    graph: nx.DiGraph,
    service: str,
    failing: Set[str],
    rates: Dict[str, float],
    damping: float = DAMPING,
) -> Optional[tuple]:
    """
    A szolgáltatás gráf-alapú kockázata a hibás függőségei alapján.

    Visszatér: (kockázat, a kockázatot adó hibás függőség neve), vagy None, ha a
    szolgáltatás nem függ egyetlen hibás csomóponttól sem.
    Döntetlennél a névsorban első függőség nyer (determinisztikus).
    """
    if service not in graph:
        return None

    failing_deps = sorted(nx.descendants(graph, service) & failing)
    best: Optional[tuple] = None

    for dep in failing_deps:
        distance = nx.shortest_path_length(graph, service, dep)
        risk = (damping ** distance) * rates.get(dep, 0.0)
        if best is None or risk > best[0]:
            best = (risk, dep)

    return best


# ---------------------------------------------------------------------------
# Előrejelzés
# ---------------------------------------------------------------------------

def predict_faults(
    graph: nx.DiGraph,
    failing: Set[str],
    history: Dict[str, List[float]],
    interval_seconds: float,
    threshold: float = ALERT_THRESHOLD,
    horizon_seconds: float = HORIZON_SECONDS,
) -> List[PredictedFault]:
    """
    Előrejelzi, mely még nem hibás szolgáltatások kerülnek veszélybe, és ahol a
    trend ad rá támpontot, mikor válnak hibássá a horizonton belül.

    Paraméterek:
      graph:            a topológia DiGraph-ja (caller → callee), lásd
                        graph_correlator.build_topology_graph().
      failing:          a jelenleg hibás (valódi, nem elnyomott) szolgáltatások.
      history:          { service → hibaarány-minták időrendben }, az utolsó elem a
                        jelenlegi érték. Azok a szolgáltatások, amelyeknek nincs
                        idősoruk, nem értékelhetők.
      interval_seconds: két minta közti idő másodpercben.

    Visszatér: a kockázat szerint csökkenő (döntetlennél név szerinti) lista.
    """
    # A hibás csomópontok jelenlegi hibaaránya: az idősor utolsó eleme, ha van,
    # különben a gráf node attribútuma.
    rates: Dict[str, float] = {}
    for service in failing:
        series = history.get(service)
        if series:
            rates[service] = series[-1]
        elif service in graph:
            rates[service] = graph.nodes[service].get("http_error_rate", 0.0)
        else:
            rates[service] = 0.0

    predictions: List[PredictedFault] = []

    for service in sorted(history):
        if service in failing:
            continue

        risk_info = graph_risk(graph, service, failing, rates)
        if risk_info is None:
            continue

        eta = seconds_to_threshold(history[service], interval_seconds, threshold)
        if eta is not None and eta > horizon_seconds:
            eta = None

        predictions.append(
            PredictedFault(
                service=service,
                risk=round(risk_info[0], 4),
                via=risk_info[1],
                eta_seconds=None if eta is None else round(eta, 1),
            )
        )

    predictions.sort(key=lambda p: (-p.risk, p.service))
    return predictions
