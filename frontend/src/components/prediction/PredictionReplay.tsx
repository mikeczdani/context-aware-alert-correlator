/**
 * components/prediction/PredictionReplay.tsx – hibaelőrejelzés időléptető (replay)
 *
 * A forgatókönyv hibaarány-idősorát játssza vissza egy csúszkával. Minden időpontban:
 *   FAILING  (piros)    – a hibaarány a küszöb fölött van
 *   AT_RISK  (narancs)  – még nem hibás, de függ egy hibás csomóponttól;
 *                         az "ETA" az előrejelzés (a tényleges kimenetel a csomópont
 *                         fölé húzva, tooltipben látszik)
 *   OK       (zöld)     – nincs teendő
 *
 * Az idősorral nem rendelkező szolgáltatások (NO_DATA) nincsenek megjelenítve.
 *
 * Adatforrás: GET /api/v1/predictions/{scenario}?step=N. A válasz a gráfot is
 * tartalmazza, ezért a nézet nem függ a Redis-től és az incidensektől.
 */

import { useEffect, useMemo, useState } from 'react'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import ReactFlow, {
  Handle,
  Position,
  type Edge,
  type Node,
  type NodeProps,
} from 'reactflow'
import 'reactflow/dist/style.css'

import { fetchPrediction } from '../../api/incidentsApi'
import type { KialiGraph, PredictionNode, PredictionState } from '../../types/api'
import { computeLayout, X_OFFSET, Y_OFFSET } from '../../utils/graphLayout'
import styles from './PredictionReplay.module.css'

const SCENARIOS = [
  { id: 'cascading_db_timeout', label: '02. Cascading DB' },
  { id: 'mixed_storm', label: '03. Storm' },
]

const PLAY_INTERVAL_MS = 1200

// ---------------------------------------------------------------------------
// Csomópont
// ---------------------------------------------------------------------------

const STATE_CLASS: Record<PredictionState, string> = {
  FAILING: styles['node--failing'],
  AT_RISK: styles['node--atRisk'],
  OK: styles['node--ok'],
  NO_DATA: styles['node--ok'],
}

function percent(value: number | null): string {
  return value === null ? '-' : `${(value * 100).toFixed(0)}%`
}

function seconds(value: number | null, none: string): string {
  return value === null ? none : `~${value.toFixed(0)} s`
}

/** A csomópont egyetlen státuszsora. */
function nodeLine(node: PredictionNode): string {
  switch (node.state) {
    case 'FAILING':
      return `FAILING ${percent(node.error_rate)}`
    case 'AT_RISK':
      return `AT RISK · ETA ${seconds(node.eta_seconds, 'n/a')}`
    default:
      return `OK ${percent(node.error_rate)}`
  }
}

/** Tooltip: az előrejelzés és a tényleges kimenetel összevetése. */
function nodeTitle(node: PredictionNode): string {
  if (node.state !== 'AT_RISK') return node.service
  return (
    `${node.service}\n` +
    `via: ${node.via ?? '-'}\n` +
    `predicted: ${seconds(node.eta_seconds, 'n/a')}\n` +
    `actual: ${seconds(node.actual_in_seconds, 'none')}`
  )
}

function PredictionServiceNode({ data }: NodeProps<PredictionNode>) {
  return (
    <div className={`${styles.node} ${STATE_CLASS[data.state]}`} title={nodeTitle(data)}>
      <Handle type="target" position={Position.Left} className={styles.handle} />
      <div className={styles.nodeName}>{data.service}</div>
      <div className={styles.nodeLine}>{nodeLine(data)}</div>
      <Handle type="source" position={Position.Right} className={styles.handle} />
    </div>
  )
}

const nodeTypes = { prediction: PredictionServiceNode }

// ---------------------------------------------------------------------------
// Fő komponens
// ---------------------------------------------------------------------------

export default function PredictionReplay() {
  const [scenarioId, setScenarioId] = useState(SCENARIOS[0].id)
  const [step, setStep] = useState(0)
  const [playing, setPlaying] = useState(false)

  const { data: frame, isError } = useQuery({
    queryKey: ['prediction', scenarioId, step],
    queryFn: () => fetchPrediction(scenarioId, step),
    placeholderData: keepPreviousData,
  })

  const steps = frame?.steps ?? 1
  const lastStep = steps - 1

  // A lejátszás az utolsó időpontnál magától megáll (nem kell setState az effektben).
  const isPlaying = playing && step < lastStep

  useEffect(() => {
    if (!isPlaying) return
    const timer = setTimeout(() => setStep(s => s + 1), PLAY_INTERVAL_MS)
    return () => clearTimeout(timer)
  }, [isPlaying, step])

  function handleScenarioChange(id: string) {
    setScenarioId(id)
    setStep(0)
    setPlaying(false)
  }

  function handlePlayToggle() {
    if (isPlaying) {
      setPlaying(false)
      return
    }
    if (step >= lastStep) setStep(0)
    setPlaying(true)
  }

  const { nodes, edges } = useMemo<{ nodes: Node[]; edges: Edge[] }>(() => {
    if (!frame) return { nodes: [], edges: [] }

    // Csak az idősorral rendelkező szolgáltatásokat mutatjuk (egyszerűbb gráf).
    const visibleNodes = frame.nodes.filter(n => n.state !== 'NO_DATA')
    const visible = new Set(visibleNodes.map(n => n.service))

    const idToService = new Map(frame.topology.nodes.map(n => [n.id, n.service]))
    const visibleIds = new Set(
      frame.topology.nodes.filter(n => visible.has(n.service)).map(n => n.id),
    )

    const visibleGraph: KialiGraph = {
      ...frame.topology,
      nodes: frame.topology.nodes.filter(n => visibleIds.has(n.id)),
      edges: frame.topology.edges.filter(
        e => visibleIds.has(e.source) && visibleIds.has(e.target),
      ),
    }

    const positions = computeLayout(visibleGraph)
    const stateByService = new Map(visibleNodes.map(n => [n.service, n.state]))

    const rfNodes: Node[] = visibleNodes.map(n => ({
      id: n.service,
      type: 'prediction',
      position: positions.get(n.service) ?? { x: X_OFFSET, y: Y_OFFSET },
      data: n,
      draggable: false,
    }))

    const rfEdges: Edge[] = visibleGraph.edges.flatMap(e => {
      const src = idToService.get(e.source)
      const tgt = idToService.get(e.target)
      if (!src || !tgt) return []

      const srcState = stateByService.get(src)
      const tgtState = stateByService.get(tgt)

      // A hiba felfelé terjed: hibás függőség → veszélyeztetett hívó = a következő lépés
      const spreading = srcState === 'AT_RISK' && tgtState === 'FAILING'
      const failing = srcState === 'FAILING' && tgtState === 'FAILING'

      const stroke = spreading
        ? 'var(--risk)'
        : failing
          ? 'var(--danger)'
          : 'rgba(0, 255, 102, 0.25)'

      return [{
        id: e.id,
        source: src,
        target: tgt,
        animated: spreading,
        style: { stroke, strokeWidth: spreading || failing ? 2 : 1 },
      }]
    })

    return { nodes: rfNodes, edges: rfEdges }
  }, [frame])

  const failingCount = frame?.nodes.filter(n => n.state === 'FAILING').length ?? 0
  const atRiskCount = frame?.nodes.filter(n => n.state === 'AT_RISK').length ?? 0

  return (
    <div className={styles.root}>
      <div className={styles.controls}>
        <select
          value={scenarioId}
          onChange={e => handleScenarioChange(e.target.value)}
          className={styles.select}
          aria-label="Scenario"
        >
          {SCENARIOS.map(s => (
            <option key={s.id} value={s.id}>{s.label}</option>
          ))}
        </select>

        <button type="button" className={styles.btn} onClick={handlePlayToggle}>
          {isPlaying ? 'Pause' : 'Play'}
        </button>

        <input
          type="range"
          min={0}
          max={lastStep}
          step={1}
          value={step}
          onChange={e => {
            setPlaying(false)
            setStep(Number(e.target.value))
          }}
          className={styles.slider}
          aria-label="Replay time step"
        />

        <span className={styles.status} aria-live="polite">
          t = {frame ? frame.time_seconds.toFixed(0) : 0} s
          {' · '}
          <span className={styles.statusFailing}>failing {failingCount}</span>
          {' · '}
          <span className={styles.statusAtRisk}>at risk {atRiskCount}</span>
        </span>
      </div>

      {isError && !frame && (
        <div className={styles.empty}>[ PREDICTION UNAVAILABLE — IS THE BACKEND RUNNING? ]</div>
      )}

      {frame && (
        <div className={styles.graphBox}>
          <ReactFlow
            nodes={nodes}
            edges={edges}
            nodeTypes={nodeTypes}
            fitView
            fitViewOptions={{ padding: 0.15 }}
            proOptions={{ hideAttribution: true }}
            nodesConnectable={false}
            nodesDraggable={false}
            edgesFocusable={false}
            panOnDrag={false}
            zoomOnScroll={false}
            zoomOnPinch={false}
            zoomOnDoubleClick={false}
          />
        </div>
      )}
    </div>
  )
}
