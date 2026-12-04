/**
 * utils/graphLayout.ts – a topológia gráf oszlopos elrendezése
 *
 * A ServiceGraph (incidens-nézet) és a PredictionReplay (előrejelzés-nézet)
 * ugyanazt az elrendezést használja, hogy a csomópontok mindkét nézetben
 * ugyanott legyenek.
 */

import type { KialiGraph } from '../types/api'

const COLUMN_WIDTH = 230
const ROW_HEIGHT = 90
export const X_OFFSET = 30
export const Y_OFFSET = 30

/**
 * Minden csomóponthoz kiszámítja a "mélységét" (hány hívási lépésre van a
 * belépési pontoktól). A belépési pontok (nincs bejövő él) depth = 0.
 * Az X koordináta a depth-ből, az Y az azonos depth-en belüli sorszámból jön.
 */
export function computeLayout(graph: KialiGraph): Map<string, { x: number; y: number }> {
  // service → bejövő élek száma (indegree) a belépési pontok megtalálásához
  const indegree = new Map<string, number>()
  const adjacency = new Map<string, string[]>()

  // A Kiali élek node ID-kra hivatkoznak (source/target = KialiNode.id),
  // ezért előbb egy id → service leképezést készítünk.
  const idToService = new Map<string, string>()
  for (const n of graph.nodes) {
    idToService.set(n.id, n.service)
    indegree.set(n.service, 0)
    adjacency.set(n.service, [])
  }

  for (const e of graph.edges) {
    const src = idToService.get(e.source)
    const tgt = idToService.get(e.target)
    if (!src || !tgt) continue
    adjacency.get(src)!.push(tgt)
    indegree.set(tgt, (indegree.get(tgt) ?? 0) + 1)
  }

  // BFS a belépési pontoktól (indegree 0), hogy minden node depth-et kapjon.
  const depth = new Map<string, number>()
  const queue: string[] = []
  for (const [service, deg] of indegree) {
    if (deg === 0) {
      depth.set(service, 0)
      queue.push(service)
    }
  }
  // Ha minden node-nak van bejövő éle (kör), fallback: az első node depth 0.
  if (queue.length === 0 && graph.nodes.length > 0) {
    const first = graph.nodes[0].service
    depth.set(first, 0)
    queue.push(first)
  }

  while (queue.length > 0) {
    const current = queue.shift()!
    const d = depth.get(current) ?? 0
    for (const next of adjacency.get(current) ?? []) {
      if (!depth.has(next) || (depth.get(next) ?? 0) < d + 1) {
        depth.set(next, d + 1)
        queue.push(next)
      }
    }
  }

  // Node-ok, amik kimaradtak (izolált, nincs él sem be, sem ki): depth 0.
  for (const n of graph.nodes) {
    if (!depth.has(n.service)) depth.set(n.service, 0)
  }

  // Oszloponkénti sorszám az Y-hoz
  const rowInColumn = new Map<number, number>()
  const positions = new Map<string, { x: number; y: number }>()
  for (const n of graph.nodes) {
    const d = depth.get(n.service) ?? 0
    const row = rowInColumn.get(d) ?? 0
    rowInColumn.set(d, row + 1)
    positions.set(n.service, {
      x: X_OFFSET + d * COLUMN_WIDTH,
      y: Y_OFFSET + row * ROW_HEIGHT,
    })
  }

  return positions
}
