<template>
  <div ref="containerRef" class="absolute inset-0 overflow-hidden" role="img"></div>
</template>
<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Graph from 'graphology'
import Sigma from 'sigma'
import type { Attributes } from 'graphology-types'
import FA2Layout from 'graphology-layout-forceatlas2/worker'
import { inferSettings } from 'graphology-layout-forceatlas2'
import { extremityArrow, layerDashed, layerFill, layerPlain, pathLine, pathLoop, sdfCircle, sdfDiamond } from 'sigma/rendering'
import type { GraphEdge, GraphNode } from '../../../api/types'
/**
 * Deterministic placement hint handed down by the parent so this component
 * stays free of the cluster taxonomy: seeded position (around the cluster
 * centre) plus the node's render colour (its cluster colour).
 */
export interface NodePlacement {
  x: number
  y: number
  color: string
  clusterId?: string
}
const props = defineProps<{
  nodes: GraphNode[]
  edges: GraphEdge[]
  /** Server dataset identity: a change means re-seed + reset camera. Same-key
   * node/edge changes are client-side filtering and must keep positions. */
  datasetKey?: string
  placeNode: (n: GraphNode) => NodePlacement
  /** Nodes outside the selected cluster — rendered invisible. */
  hiddenIds: ReadonlySet<string>
  /** Low-signal nodes kept visible but visually muted (orphans/deprecated). */
  mutedIds: ReadonlySet<string>
  /** Node search matches — everything else dims; empty/absent = inactive. */
  searchMatchIds: ReadonlySet<string> | null
  /** Node focused by click — spotlight + persistent label. */
  focusedId: string | null
}>()
const emit = defineEmits<{
  (e: 'hover-node', payload: { id: string; x: number; y: number } | null): void
  (e: 'focus-node', id: string): void
  (e: 'select-node', id: string): void
  (e: 'blur-stage'): void
  (e: 'camera-updated', ratio: number): void
}>()
const prefersReducedMotion =
  typeof window !== 'undefined' && window.matchMedia('(prefers-reduced-motion: reduce)').matches
const containerRef = ref<HTMLDivElement | null>(null)
type NodeAttrs = {
  x: number
  y: number
  size: number
  color: string
  label: string
  kind: string
  clusterId: string
  compiledTruth: boolean
  degree: number
  fixed?: boolean
}
type EdgeAttrs = { kind: string; weight: number; baseColor: string; truthColor: string; truthDashSize: number }
type CustomNodeState = { isFocused: boolean; isDimmed: boolean; isMuted: boolean; isSearchMatch: boolean; isHubLabel: boolean }
type CustomEdgeState = { isDimmed: boolean; isTruthEdge: boolean }
type Renderer = Sigma<NodeAttrs, EdgeAttrs, Attributes, CustomNodeState, CustomEdgeState>
const LAYOUT_RUN_MS = 3200
const LAYOUT_ADD_MS = 1400
const CAMERA_ANIM_MS = 300
let graph: Graph<NodeAttrs, EdgeAttrs> | null = null
let renderer: Renderer | null = null
let layout: FA2Layout<NodeAttrs, EdgeAttrs> | null = null
let layoutStopTimer: ReturnType<typeof setTimeout> | null = null
let resizeObserver: ResizeObserver | null = null
// Settled position per node id for the current dataset. Outlives filtering so
// a filter that matches nothing and is widened again restores the old view.
const positionCache = new Map<string, { x: number; y: number }>()
const NO_DATASET = Symbol('no-dataset')
let lastDatasetKey: string | undefined | typeof NO_DATASET = NO_DATASET
// Owed a framing once the current dataset yields a non-empty graph.
let needsFraming = false
// Currently applied visual state (diffed against targets, not rewritten wholesale)
const appliedHiddenNodes = new Set<string>()
const appliedDimmedNodes = new Set<string>()
const appliedMutedNodes = new Set<string>()
const appliedMatchNodes = new Set<string>()
const appliedHubNodes = new Set<string>()
const appliedHiddenEdges = new Set<string>()
const appliedDimmedEdges = new Set<string>()
const appliedLitEdges = new Set<string>()
const appliedTruthEdges = new Set<string>()
let appliedFocusedId: string | null = null
let hoveredId: string | null = null
let truthDashLayer: ReturnType<typeof layerDashed> | null = null
let truthEdgeAnimationFrame: number | null = null
let truthEdgeLastAnimationAt = 0
let truthDashOffset = 0
const TRUTH_DASH_SIZE_PX = 7
const TRUTH_DASH_GAP_PX = 6
const TRUTH_DASH_CYCLE_PX = TRUTH_DASH_SIZE_PX + TRUTH_DASH_GAP_PX
const TRUTH_DASH_FRAME_MS = 50
const TRUTH_DASH_SPEED_PX_PER_MS = 0.012
function truncateLabel(raw: string, maxChars = 26): string {
  const chars = Array.from(raw.trim())
  if (chars.length <= maxChars) return chars.join('')
  return `${chars.slice(0, maxChars).join('').trimEnd()}…`
}
function nodeAttrs(n: GraphNode): NodeAttrs {
  const cached = positionCache.get(n.id)
  const place = props.placeNode(n)
  const deg = n.in_degree + n.out_degree
  const baseRadius = Math.min(10, Math.max(3.5, 3.5 + Math.log1p(deg) * 2.1))
  const compiledTruth = Boolean(n.compiled_truth)
  return {
    x: cached ? cached.x : place.x,
    y: cached ? cached.y : place.y,
    size: compiledTruth ? Math.max(8, baseRadius + 2) : baseRadius,
    color: place.color,
    label: n.title || n.id,
    kind: n.kind,
    clusterId: place.clusterId || '',
    compiledTruth,
    degree: deg,
  }
}
function nodeLabel(attrs: NodeAttrs, full: boolean): string {
  const title = full ? attrs.label : truncateLabel(attrs.label)
  if (!attrs.compiledTruth) return title
  return `★ ${title}${attrs.degree > 0 ? ` (${attrs.degree})` : ''}`
}
function edgeWeight(source: string, target: string): number {
  if (!graph) return 1
  const sc = graph.getNodeAttribute(source, 'clusterId')
  const tc = graph.getNodeAttribute(target, 'clusterId')
  return sc && tc && sc === tc ? 2.2 : 0.10
}
function makeEdgeAttrs(source: string, target: string, kind: string): EdgeAttrs {
  const sourceColor = graph?.hasNode(source) ? graph.getNodeAttribute(source, 'color') : '#64748b'
  const truthIncident =
    !!graph &&
    ((graph.hasNode(source) && graph.getNodeAttribute(source, 'compiledTruth')) ||
      (graph.hasNode(target) && graph.getNodeAttribute(target, 'compiledTruth')))
  return {
    kind,
    weight: edgeWeight(source, target),
    baseColor: sourceColor,
    truthColor: truthIncident ? '#fbbf24' : 'transparent',
    truthDashSize: truthIncident ? TRUTH_DASH_SIZE_PX : 0,
  }
}
function syncEdgeVisualAttrs() {
  if (!graph) return
  graph.forEachEdge((key, attrs, source, target) => {
    graph!.mergeEdgeAttributes(key, makeEdgeAttrs(source, target, attrs.kind))
  })
}
function stopLayout() {
  if (layoutStopTimer) {
    clearTimeout(layoutStopTimer)
    layoutStopTimer = null
  }
  if (layout) {
    layout.kill()
    layout = null
  }
}
function truthEdgeAnimationEnabled() {
  return (
    appliedTruthEdges.size > 0 &&
    !prefersReducedMotion &&
    typeof document !== 'undefined' &&
    !document.hidden
  )
}
function animateTruthEdges(time: number) {
  truthEdgeAnimationFrame = null
  if (!renderer || !truthEdgeAnimationEnabled()) return
  const elapsed = time - truthEdgeLastAnimationAt
  if (elapsed < TRUTH_DASH_FRAME_MS) {
    truthEdgeAnimationFrame = requestAnimationFrame(animateTruthEdges)
    return
  }
  truthEdgeLastAnimationAt = time
  truthDashOffset = (truthDashOffset + elapsed * TRUTH_DASH_SPEED_PX_PER_MS) % TRUTH_DASH_CYCLE_PX
  const uniform = truthDashLayer?.uniforms.find((entry) => entry.name === 'u_dashOffset')
  if (uniform?.type === 'float') uniform.value = truthDashOffset
  renderer.refresh()
  truthEdgeAnimationFrame = requestAnimationFrame(animateTruthEdges)
}
function startTruthEdgeAnimation() {
  if (truthEdgeAnimationFrame !== null || !truthEdgeAnimationEnabled()) return
  truthEdgeLastAnimationAt = performance.now()
  truthEdgeAnimationFrame = requestAnimationFrame(animateTruthEdges)
}
function stopTruthEdgeAnimation() {
  if (truthEdgeAnimationFrame !== null) {
    cancelAnimationFrame(truthEdgeAnimationFrame)
    truthEdgeAnimationFrame = null
  }
}
function handleVisibilityChange() {
  if (typeof document !== 'undefined' && !document.hidden) startTruthEdgeAnimation()
}
function snapshotPositions() {
  if (!graph) return
  graph.forEachNode((id, attrs) => {
    positionCache.set(id, { x: attrs.x, y: attrs.y })
  })
}
function computeGraphBBox() {
  const accumulate = (skipHidden: boolean) => {
    let minX = Infinity,
      maxX = -Infinity,
      minY = Infinity,
      maxY = -Infinity
    graph?.forEachNode((id, a) => {
      if (skipHidden && props.hiddenIds.has(id)) return
      minX = Math.min(minX, a.x - a.size)
      maxX = Math.max(maxX, a.x + a.size)
      minY = Math.min(minY, a.y - a.size)
      maxY = Math.max(maxY, a.y + a.size + 14)
    })
    return { minX, maxX, minY, maxY }
  }
  let bbox = accumulate(true)
  if (!Number.isFinite(bbox.minX) && graph && graph.order > 0) bbox = accumulate(false)
  if (!Number.isFinite(bbox.minX)) return { x: [-400, 400] as [number, number], y: [-300, 300] as [number, number] }
  const PAD = 24
  return {
    x: [bbox.minX - PAD, bbox.maxX + PAD] as [number, number],
    y: [bbox.minY - PAD, bbox.maxY + PAD] as [number, number],
  }
}
// Freeze the world frame on the settled layout so later client-side filtering
// cannot renormalize (move) surviving nodes on screen. A no-op on empty graphs
// so an emptied filter cannot clobber the frame the layout will be restored into.
function freezeFrame(fit: boolean) {
  if (!renderer || !graph || graph.order === 0) return
  snapshotPositions()
  renderer.setCustomBBox(computeGraphBBox())
  renderer.refresh()
  if (fit) renderer.getCamera().reset({ duration: prefersReducedMotion ? 0 : 250 })
  applyVisualState()
}
function relaxOverlaps(targetGraph: Graph<NodeAttrs, EdgeAttrs>, minGap = 14) {
  const entries: Array<{ id: string; x: number; y: number; size: number; fixed: boolean }> = []
  targetGraph.forEachNode((id, a) => {
    entries.push({ id, x: a.x, y: a.y, size: a.size, fixed: Boolean(a.fixed) })
  })
  const n = entries.length
  if (n < 2) return
  let minX = Infinity,
    maxX = -Infinity,
    minY = Infinity,
    maxY = -Infinity,
    maxSize = 0
  for (const entry of entries) {
    minX = Math.min(minX, entry.x)
    maxX = Math.max(maxX, entry.x)
    minY = Math.min(minY, entry.y)
    maxY = Math.max(maxY, entry.y)
    maxSize = Math.max(maxSize, entry.size)
  }
  const diag = Math.hypot(maxX - minX, maxY - minY)
  const effectiveGap = Math.max(minGap, diag * 0.024)
  const cellSize = Math.max(1, effectiveGap + maxSize * 2)
  for (let pass = 0; pass < 12; pass++) {
    const grid = new Map<string, number[]>()
    const cellX = new Array<number>(n)
    const cellY = new Array<number>(n)
    for (let i = 0; i < n; i++) {
      const cx = Math.floor(entries[i].x / cellSize)
      const cy = Math.floor(entries[i].y / cellSize)
      cellX[i] = cx
      cellY[i] = cy
      const key = `${cx},${cy}`
      const bucket = grid.get(key)
      if (bucket) bucket.push(i)
      else grid.set(key, [i])
    }
    let maxDisplacement = 0
    for (let i = 0; i < n; i++) {
      const a = entries[i]
      const cx = cellX[i]
      const cy = cellY[i]
      for (let ox = -1; ox <= 1; ox++) {
        for (let oy = -1; oy <= 1; oy++) {
          const bucket = grid.get(`${cx + ox},${cy + oy}`)
          if (!bucket) continue
          for (const j of bucket) {
            if (j <= i) continue
            const b = entries[j]
            const minDist = effectiveGap + a.size + b.size
            let dx = b.x - a.x
            let dy = b.y - a.y
            const distSq = dx * dx + dy * dy
            if (distSq >= minDist * minDist) continue
            let dist = Math.sqrt(distSq)
            if (dist < 1e-4) {
              const angle = ((i * 131 + j * 17) % 360) * (Math.PI / 180)
              dx = Math.cos(angle)
              dy = Math.sin(angle)
              dist = 1
            }
            const push = (minDist - dist) * 0.5
            const ux = (dx / dist) * push
            const uy = (dy / dist) * push
            if (!a.fixed && !b.fixed) {
              a.x -= ux
              a.y -= uy
              b.x += ux
              b.y += uy
              maxDisplacement = Math.max(maxDisplacement, Math.abs(ux), Math.abs(uy))
            } else if (!a.fixed) {
              a.x -= ux * 2
              a.y -= uy * 2
              maxDisplacement = Math.max(maxDisplacement, Math.abs(ux * 2), Math.abs(uy * 2))
            } else if (!b.fixed) {
              b.x += ux * 2
              b.y += uy * 2
              maxDisplacement = Math.max(maxDisplacement, Math.abs(ux * 2), Math.abs(uy * 2))
            }
          }
        }
      }
    }
    if (maxDisplacement < 0.25) break
  }
  for (const entry of entries) {
    if (!entry.fixed) {
      targetGraph.setNodeAttribute(entry.id, 'x', entry.x)
      targetGraph.setNodeAttribute(entry.id, 'y', entry.y)
    }
  }
}
function percentile(values: number[], ratio: number): number {
  const sorted = [...values].sort((a, b) => a - b)
  const index = (sorted.length - 1) * ratio
  const lower = Math.floor(index)
  const upper = Math.ceil(index)
  if (lower === upper) return sorted[lower]
  return sorted[lower] + (sorted[upper] - sorted[lower]) * (index - lower)
}
function clampOutlierComponents(targetGraph: Graph<NodeAttrs, EdgeAttrs>) {
  const entries: Array<{ id: string; x: number; y: number }> = []
  targetGraph.forEachNode((id, a) => {
    entries.push({ id, x: a.x, y: a.y })
  })
  if (entries.length < 8) return
  const centerX = percentile(entries.map((entry) => entry.x), 0.5)
  const centerY = percentile(entries.map((entry) => entry.y), 0.5)
  const p90Radius = percentile(
    entries.map((entry) => Math.hypot(entry.x - centerX, entry.y - centerY)),
    0.9,
  )
  if (!Number.isFinite(p90Radius) || p90Radius <= 0) return
  const maxRadius = p90Radius * 1.35
  const adjacency = new Map<string, string[]>()
  const addLink = (from: string, to: string) => {
    const list = adjacency.get(from)
    if (list) list.push(to)
    else adjacency.set(from, [to])
  }
  targetGraph.forEachEdge((_key, _attrs, source, target) => {
    if (source === target) return
    addLink(source, target)
    addLink(target, source)
  })
  const indexById = new Map<string, number>()
  entries.forEach((entry, index) => indexById.set(entry.id, index))
  const visited = new Set<string>()
  for (const entry of entries) {
    if (visited.has(entry.id)) continue
    const component: string[] = []
    const stack = [entry.id]
    visited.add(entry.id)
    while (stack.length > 0) {
      const id = stack.pop()!
      component.push(id)
      for (const neighbor of adjacency.get(id) ?? []) {
        if (visited.has(neighbor) || !indexById.has(neighbor)) continue
        visited.add(neighbor)
        stack.push(neighbor)
      }
    }
    if (component.length > 2) continue
    let cx = 0,
      cy = 0
    for (const id of component) {
      const item = entries[indexById.get(id)!]
      cx += item.x
      cy += item.y
    }
    cx /= component.length
    cy /= component.length
    const dx = cx - centerX
    const dy = cy - centerY
    const radius = Math.hypot(dx, dy)
    if (radius <= maxRadius || radius < 1e-6) continue
    const scale = maxRadius / radius
    const targetX = centerX + dx * scale
    const targetY = centerY + dy * scale
    for (const id of component) {
      const item = entries[indexById.get(id)!]
      targetGraph.setNodeAttribute(id, 'x', targetX + (item.x - cx))
      targetGraph.setNodeAttribute(id, 'y', targetY + (item.y - cy))
    }
  }
}

function runLayout(durationMs: number, onlyNewNodes: boolean) {
  if (!graph || graph.order === 0) return
  stopLayout()
  if (onlyNewNodes) {
    graph.forEachNode((id, a) => {
      a.fixed = positionCache.has(id) ? true : undefined
    })
  }
  layout = new FA2Layout(graph, {
    settings: {
      ...inferSettings(graph),
      linLogMode: true,
      barnesHutOptimize: true,
      scalingRatio: 80,
      adjustSizes: true,
      gravity: 0.012,
      strongGravityMode: false,
      edgeWeightInfluence: 0.75,
      slowDown: 1.5,
    },
  })
  layout.start()
  layoutStopTimer = setTimeout(() => {
    layoutStopTimer = null
    stopLayout()
    if (graph && graph.order > 0) {
      clampOutlierComponents(graph)
      relaxOverlaps(graph)
    }
    if (onlyNewNodes) {
      graph?.forEachNode((_id, a) => {
        a.fixed = undefined
      })
      if (needsFraming) {
        freezeFrame(true)
        needsFraming = false
      } else {
        snapshotPositions()
      }
    } else if (graph && graph.order > 0) {
      freezeFrame(needsFraming)
      needsFraming = false
    }
    applyVisualState()
  }, durationMs)
}
// Full reseed for a new dataset key, incremental diff for same-key updates.
function syncGraph() {
  if (!graph) return
  const datasetChanged = props.datasetKey !== lastDatasetKey
  lastDatasetKey = props.datasetKey
  if (datasetChanged) {
    stopLayout()
    positionCache.clear()
    appliedHiddenNodes.clear()
    appliedDimmedNodes.clear()
    appliedMutedNodes.clear()
    appliedMatchNodes.clear()
    appliedHubNodes.clear()
    appliedHiddenEdges.clear()
    appliedDimmedEdges.clear()
    appliedLitEdges.clear()
    appliedTruthEdges.clear()
    appliedFocusedId = null
    hoveredId = null
    graph.clear()
    renderer?.setCustomBBox(null)
    for (const n of props.nodes) graph.addNode(n.id, nodeAttrs(n))
    for (const e of props.edges) {
      if (graph.hasNode(e.source) && graph.hasNode(e.target) && !graph.hasEdge(e.source, e.target)) {
        graph.addEdge(e.source, e.target, makeEdgeAttrs(e.source, e.target, e.kind))
      }
    }
    syncEdgeVisualAttrs()
    // Owed a fit-to-content once the first non-empty layout settles under this
    // key; an empty build keeps the debt so the first nodes still get framed.
    needsFraming = true
    if (graph.order > 0) {
      runLayout(LAYOUT_RUN_MS, false)
    }
    applyVisualState()
    return
  }
  // Same dataset: drop/add/merge so positions and the frozen frame survive.
  // Bank positions before killing the FA2 worker so kept nodes stay pinned in later incremental passes.
  if (layout?.isRunning()) {
    snapshotPositions()
    stopLayout()
  }
  const keep = new Set(props.nodes.map((n) => n.id))
  const dropped: string[] = []
  graph.forEachNode((id, a) => {
    if (!keep.has(id)) {
      positionCache.set(id, { x: a.x, y: a.y })
      dropped.push(id)
    }
  })
  for (const id of dropped) graph.dropNode(id)
  let addedNew = false
  for (const n of props.nodes) {
    if (!graph.hasNode(n.id)) {
      graph.addNode(n.id, nodeAttrs(n))
      if (!positionCache.has(n.id)) addedNew = true
    } else {
      graph.mergeNodeAttributes(n.id, nodeAttrs(n))
    }
  }
  const want = new Set(props.edges.map((e) => `${e.source}>>${e.target}`))
  const droppedEdges: string[] = []
  graph.forEachEdge((key, _a, s, t) => {
    if (!want.has(`${s}>>${t}`)) droppedEdges.push(key)
  })
  for (const key of droppedEdges) graph.dropEdge(key)
  for (const e of props.edges) {
    if (graph.hasNode(e.source) && graph.hasNode(e.target) && !graph.hasEdge(e.source, e.target)) {
      graph.addEdge(e.source, e.target, makeEdgeAttrs(e.source, e.target, e.kind))
    }
  }
  syncEdgeVisualAttrs()
  // Genuinely new nodes get a short pinned layout pass; cached nodes return to
  // their settled positions without disturbing the frame. A pending first
  // framing waits for the settle rather than fitting mid-layout.
  if (dropped.length > 0 && !addedNew && !layout?.isRunning() && graph.order > 0) {
    freezeFrame(true)
    needsFraming = false
  } else if (addedNew && !layout?.isRunning() && graph.order > 0) {
    runLayout(LAYOUT_ADD_MS, true)
  } else if (needsFraming && graph.order > 0 && !layout?.isRunning()) {
    freezeFrame(true)
    needsFraming = false
  } else {
    applyVisualState()
  }
}
function diffApply(
  applied: Set<string>,
  next: Set<string>,
  apply: (ids: string[], value: boolean) => void,
  exists: (id: string) => boolean,
) {
  const added: string[] = []
  const removed: string[] = []
  for (const id of next) if (!applied.has(id)) added.push(id)
  for (const id of applied) if (!next.has(id)) removed.push(id)
  applied.clear()
  for (const id of next) applied.add(id)
  const live = (ids: string[]) => ids.filter(exists)
  if (added.length) apply(live(added), true)
  if (removed.length) apply(live(removed), false)
}
function applyVisualState() {
  if (!renderer || !graph) return
  const hidden = new Set<string>()
  for (const id of props.hiddenIds) if (graph.hasNode(id)) hidden.add(id)
  const muted = new Set<string>()
  for (const id of props.mutedIds) if (graph.hasNode(id) && !hidden.has(id)) muted.add(id)
  const matches = props.searchMatchIds
  const searchActive = !!matches && matches.size > 0
  const alive = (id: string | null) => !!id && graph!.hasNode(id) && !hidden.has(id)
  const root = (alive(hoveredId) ? hoveredId : null) ?? (alive(props.focusedId) ? props.focusedId : null)
  const spotlight = root ? new Set<string>([root, ...graph.neighbors(root)]) : null
  const dimmed = new Set<string>()
  const matchSet = new Set<string>()
  const hubSet = new Set<string>()
  const hubLimit = typeof window !== 'undefined' && window.innerWidth < 640 ? 6 : 10
  const hubCandidates: Array<{
    id: string
    degree: number
    x: number
    y: number
    clusterId: string
    compiledTruth: boolean
  }> = []
  let minHubX = Infinity,
    maxHubX = -Infinity,
    minHubY = Infinity,
    maxHubY = -Infinity
  graph.forEachNode((id, attrs) => {
    if (hidden.has(id)) return
    if (searchActive && matches.has(id)) matchSet.add(id)
    if ((searchActive && !matches.has(id)) || (spotlight !== null && !spotlight.has(id))) dimmed.add(id)
    hubCandidates.push({
      id,
      degree: attrs.degree,
      x: attrs.x,
      y: attrs.y,
      clusterId: attrs.clusterId,
      compiledTruth: attrs.compiledTruth,
    })
    minHubX = Math.min(minHubX, attrs.x)
    maxHubX = Math.max(maxHubX, attrs.x)
    minHubY = Math.min(minHubY, attrs.y)
    maxHubY = Math.max(maxHubY, attrs.y)
  })
  const hubDiag = Number.isFinite(minHubX) ? Math.hypot(maxHubX - minHubX, maxHubY - minHubY) : 0
  const minHubDistance = Math.max(hubDiag * 0.16, 1e-6)
  hubCandidates.sort((a, b) => {
    if (a.compiledTruth !== b.compiledTruth) return a.compiledTruth ? -1 : 1
    return b.degree - a.degree || a.id.localeCompare(b.id)
  })
  const chosenHubs: typeof hubCandidates = []
  const claimedHubClusters = new Set<string>()
  for (const candidate of hubCandidates) {
    if (chosenHubs.length >= hubLimit) break
    if (!candidate.compiledTruth && claimedHubClusters.has(candidate.clusterId)) continue
    const tooClose = chosenHubs.some(
      (chosen) => Math.hypot(candidate.x - chosen.x, candidate.y - chosen.y) < minHubDistance,
    )
    if (tooClose) continue
    chosenHubs.push(candidate)
    hubSet.add(candidate.id)
    if (!candidate.compiledTruth) claimedHubClusters.add(candidate.clusterId)
  }
  const hiddenE = new Set<string>()
  const dimmedE = new Set<string>()
  const litE = new Set<string>()
  const truthE = new Set<string>()
  graph.forEachEdge((key, _a, s, t) => {
    if (hidden.has(s) || hidden.has(t)) {
      hiddenE.add(key)
      return
    }
    const touchesRoot = spotlight !== null && (s === root || t === root)
    const lit = spotlight ? touchesRoot : searchActive ? matchSet.has(s) || matchSet.has(t) : true
    if (!lit) dimmedE.add(key)
    if (touchesRoot) litE.add(key)
    if (graph!.getNodeAttribute(s, 'compiledTruth') || graph!.getNodeAttribute(t, 'compiledTruth')) truthE.add(key)
  })
  diffApply(
    appliedHiddenNodes,
    hidden,
    (ids, v) => renderer!.setNodesState(ids, { isHidden: v }),
    (id) => graph!.hasNode(id),
  )
  diffApply(
    appliedDimmedNodes,
    dimmed,
    (ids, v) => renderer!.setNodesState(ids, { isDimmed: v }),
    (id) => graph!.hasNode(id),
  )
  diffApply(
    appliedMutedNodes,
    muted,
    (ids, v) => renderer!.setNodesState(ids, { isMuted: v }),
    (id) => graph!.hasNode(id),
  )
  diffApply(
    appliedMatchNodes,
    matchSet,
    (ids, v) => renderer!.setNodesState(ids, { isSearchMatch: v }),
    (id) => graph!.hasNode(id),
  )
  diffApply(
    appliedHubNodes,
    hubSet,
    (ids, v) => renderer!.setNodesState(ids, { isHubLabel: v }),
    (id) => graph!.hasNode(id),
  )
  diffApply(
    appliedHiddenEdges,
    hiddenE,
    (ids, v) => renderer!.setEdgesState(ids, { isHidden: v }),
    (id) => graph!.hasEdge(id),
  )
  diffApply(
    appliedDimmedEdges,
    dimmedE,
    (ids, v) => renderer!.setEdgesState(ids, { isDimmed: v }),
    (id) => graph!.hasEdge(id),
  )
  diffApply(
    appliedLitEdges,
    litE,
    (ids, v) => renderer!.setEdgesState(ids, { isHighlighted: v }),
    (id) => graph!.hasEdge(id),
  )
  diffApply(
    appliedTruthEdges,
    truthE,
    (ids, v) => renderer!.setEdgesState(ids, { isTruthEdge: v }),
    (id) => graph!.hasEdge(id),
  )
  if (appliedFocusedId !== props.focusedId) {
    if (appliedFocusedId && graph.hasNode(appliedFocusedId)) {
      renderer.setNodeState(appliedFocusedId, { isFocused: false })
    }
    if (props.focusedId && graph.hasNode(props.focusedId)) {
      renderer.setNodeState(props.focusedId, { isFocused: true })
    }
    appliedFocusedId = props.focusedId
  }
  if (appliedTruthEdges.size > 0) startTruthEdgeAnimation()
  else stopTruthEdgeAnimation()
}
function initRenderer() {
  const el = containerRef.value
  if (!el) return
  graph = new Graph<NodeAttrs, EdgeAttrs>({ multi: false, type: 'directed' })
  truthDashLayer = layerDashed({
    dashColor: { attribute: 'truthColor', default: 'transparent' },
    dashSize: { attribute: 'truthDashSize', default: 0, mode: 'pixels' },
    gapSize: { value: TRUTH_DASH_GAP_PX, mode: 'pixels' },
    dashOffset: { value: 0, mode: 'pixels' },
    cap: 'round',
    solidExtremities: true,
  })
  renderer = new Sigma<NodeAttrs, EdgeAttrs, Attributes, CustomNodeState, CustomEdgeState>(graph, el, {
    customNodeState: { isFocused: false, isDimmed: false, isMuted: false, isSearchMatch: false, isHubLabel: false },
    customEdgeState: { isDimmed: false, isTruthEdge: false },
    primitives: {
      depthLayers: ['edges', 'topEdges', 'nodes', 'topNodes'],
      nodes: {
        shapes: [sdfCircle(), sdfDiamond()],
        variables: {},
        layers: [layerFill()],
        label: {},
        backdrop: {},
        labelAttachments: {},
      },
      edges: {
        paths: [pathLine(), pathLoop()],
        extremities: [extremityArrow({ lengthRatio: 5, widthRatio: 4 })],
        variables: {},
        layers: [layerPlain(), truthDashLayer],
        defaultHead: 'arrow',
        defaultTail: 'none',
        label: {},
      },
    },
    styles: {
      nodes: [
        {
          x: { attribute: 'x' },
          y: { attribute: 'y' },
          size: { attribute: 'size', defaultValue: 5 },
          color: { attribute: 'color', defaultValue: '#64748b' },
          opacity: { attribute: 'opacity', defaultValue: 1 },
          label: (attrs, state) => nodeLabel(attrs, state.isHovered || state.isFocused || state.isSearchMatch),
          labelSize: 12,
          labelColor: '#e2e8f0',
          cursor: 'pointer',
        },
        {
          whenState: 'isHubLabel',
          then: {
            labelVisibility: 'visible',
            backdropVisibility: 'visible',
            backdropColor: 'rgba(15, 23, 42, 0.82)',
            backdropArea: 'label',
            backdropPadding: 5,
            backdropBorderColor: 'rgba(148, 163, 184, 0.28)',
            backdropBorderWidth: 1,
            backdropCornerRadius: 6,
            backdropShadowColor: 'rgba(2, 6, 23, 0.72)',
            backdropShadowBlur: 8,
            labelDepth: 'topNodes',
          },
        },
        {
          whenState: 'isSearchMatch',
          then: {
            labelVisibility: 'visible',
            backdropVisibility: 'visible',
            backdropColor: 'rgba(15, 23, 42, 0.88)',
            backdropArea: 'node',
            backdropPadding: 6,
            backdropBorderColor: 'rgba(56, 189, 248, 0.45)',
            backdropBorderWidth: 1,
            backdropCornerRadius: 6,
            backdropShadowColor: 'rgba(2, 6, 23, 0.8)',
            backdropShadowBlur: 10,
            depth: 'topNodes',
            labelDepth: 'topNodes',
          },
        },
        {
          whenState: ['isHovered', 'isFocused', 'isDragged'],
          then: {
            labelVisibility: 'visible',
            backdropVisibility: 'visible',
            backdropColor: 'rgba(15, 23, 42, 0.88)',
            backdropArea: 'node',
            backdropPadding: 5,
            backdropBorderColor: 'rgba(56, 189, 248, 0.45)',
            backdropBorderWidth: 1,
            backdropCornerRadius: 6,
            backdropShadowColor: 'rgba(2, 6, 23, 0.8)',
            backdropShadowBlur: 10,
            depth: 'topNodes',
            labelDepth: 'topNodes',
          },
        },
        {
          whenData: { compiledTruth: true },
          then: {
            shape: 'diamond',
            depth: 'topNodes',
            labelDepth: 'topNodes',
            backdropVisibility: 'visible',
            backdropArea: 'node',
            backdropColor: 'rgba(251, 191, 36, 0.14)',
            backdropBorderColor: 'rgba(251, 191, 36, 0.85)',
            backdropBorderWidth: 1.5,
            backdropShadowColor: 'rgba(251, 191, 36, 0.45)',
            backdropShadowBlur: 10,
          },
        },
        {
          whenState: 'isMuted',
          then: { opacity: 0.45 },
        },
        {
          whenState: 'isDimmed',
          then: { opacity: 0.12, labelVisibility: 'hidden' },
        },
        {
          whenState: 'isHidden',
          then: { visibility: 'hidden', labelVisibility: 'hidden', backdropVisibility: 'hidden' },
        },
        {
          when: (_attrs, state, graphState, currentGraph) =>
            currentGraph.order > 250 &&
            (graphState.isPanning || graphState.isZooming) &&
            !state.isHovered &&
            !state.isFocused,
          then: { labelVisibility: 'hidden', backdropVisibility: 'hidden' },
        },
      ],
      edges: [
        {
          size: { attribute: 'size', defaultValue: 0.8 },
          color: { attribute: 'baseColor', defaultValue: '#38bdf8' },
          opacity: { attribute: 'opacity', defaultValue: 0.14 },
        },
        {
          whenState: 'isTruthEdge',
          then: { color: 'transparent', size: 1.6, depth: 'topEdges', opacity: 0.62 },
        },
        {
          whenState: 'isHighlighted',
          then: { depth: 'topEdges', opacity: 0.95 },
        },
        {
          whenState: 'isDimmed',
          then: { opacity: 0.04 },
        },
        {
          whenState: 'isHidden',
          then: { visibility: 'hidden', labelVisibility: 'hidden' },
        },
      ],
    },
    settings: {
      itemSizesReference: 'screen',
      autoRescale: false,
      enableNodeDrag: true,
      enableEdgeEvents: false,
      renderEdgeLabels: false,
      labelRenderedSizeThreshold: 8,
      labelDensity: 0.05,
      // For a 12 px-radius planet, ratio 4 still leaves a 12 px visual diameter;
      // padding makes the effective hit circle >=24 CSS px at fit-all zoom.
      // Zooming farther in than 0.12 adds no useful precision, while graphs
      // larger than ~400 nodes are meant to be explored above the label threshold.
      nodePickingPadding: 12,
      minCameraRatio: 0.12,
      maxCameraRatio: 4,
      stagePadding: 20,
    },
  })
  renderer.on('enterNode', ({ node }) => {
    hoveredId = node
    applyVisualState()
    const a = graph?.getNodeAttributes(node)
    if (a && renderer) {
      const pos = renderer.graphToViewport({ x: a.x, y: a.y })
      emit('hover-node', { id: node, x: pos.x, y: pos.y })
    }
  })
  renderer.on('leaveNode', () => {
    hoveredId = null
    applyVisualState()
    emit('hover-node', null)
  })
  renderer.on('clickNode', ({ node }) => {
    emit('focus-node', node)
  })
  renderer.on('clickStage', () => {
    emit('blur-stage')
  })
  renderer.on('doubleClickNode', ({ node, event }) => {
    event.preventSigmaDefault()
    emit('select-node', node)
  })
  renderer.on('nodeDragStart', () => {
    if (layout?.isRunning()) stopLayout()
  })
  renderer.on('nodeDragEnd', ({ node }) => {
    const a = graph?.getNodeAttributes(node)
    if (a) positionCache.set(node, { x: a.x, y: a.y })
    applyVisualState()
  })
  renderer.getCamera().on('updated', (state) => {
    emit('camera-updated', state.ratio)
  })
  resizeObserver = new ResizeObserver(() => {
    renderer?.resize()
    applyVisualState()
  })
  resizeObserver.observe(el)
}
onMounted(() => {
  if (typeof document !== 'undefined') document.addEventListener('visibilitychange', handleVisibilityChange)
  initRenderer()
  syncGraph()
})
onBeforeUnmount(() => {
  if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', handleVisibilityChange)
  stopTruthEdgeAnimation()
  stopLayout()
  resizeObserver?.disconnect()
  resizeObserver = null
  renderer?.kill()
  renderer = null
  truthDashLayer = null
  graph = null
})
watch(
  () => [props.nodes, props.edges, props.datasetKey],
  () => syncGraph(),
)
watch(
  () => [props.hiddenIds, props.mutedIds, props.searchMatchIds, props.focusedId],
  () => applyVisualState(),
)
function zoomBy(factor: number) {
  if (!renderer) return
  const duration = prefersReducedMotion ? 0 : 120
  if (factor >= 1) {
    renderer.getCamera().zoomIn({ factor, duration })
  } else {
    renderer.getCamera().zoomOut({ factor: 1 / factor, duration })
  }
}
function fitAll() {
  if (!renderer) return
  renderer.getCamera().reset({ duration: prefersReducedMotion ? 0 : CAMERA_ANIM_MS })
}
function hasNode(id: string): boolean {
  return !!graph?.hasNode(id)
}
function nodeViewportPos(id: string): { x: number; y: number } | null {
  if (!renderer || !graph || !graph.hasNode(id)) return null
  const a = graph.getNodeAttributes(id)
  return renderer.graphToViewport({ x: a.x, y: a.y })
}
// Center on one node at ratio <= 1 (old: k = max(1.0, transform.k)).
function focusNode(id: string) {
  if (!renderer || !graph || !graph.hasNode(id)) return
  const a = graph.getNodeAttributes(id)
  const framed = renderer.graphToFramedGraph({ x: a.x, y: a.y })
  const ratio = Math.min(renderer.getCamera().getState().ratio, 1)
  renderer.getCamera().animate({ x: framed.x, y: framed.y, ratio }, { duration: prefersReducedMotion ? 0 : CAMERA_ANIM_MS })
}
// Frame the bounding box of a node set (cluster chip click).
function focusNodes(ids: string[]) {
  if (!renderer || !graph || ids.length === 0) return
  let minX = Infinity,
    maxX = -Infinity,
    minY = Infinity,
    maxY = -Infinity
  for (const id of ids) {
    if (!graph.hasNode(id)) continue
    const a = graph.getNodeAttributes(id)
    minX = Math.min(minX, a.x)
    maxX = Math.max(maxX, a.x)
    minY = Math.min(minY, a.y)
    maxY = Math.max(maxY, a.y)
  }
  if (!Number.isFinite(minX)) return
  const p1 = renderer.graphToFramedGraph({ x: minX, y: minY })
  const p2 = renderer.graphToFramedGraph({ x: maxX, y: maxY })
  const spanX = Math.abs(p2.x - p1.x)
  const spanY = Math.abs(p2.y - p1.y)
  const ratio = Math.min(1, Math.max(spanX, spanY) * 1.35 + 0.08)
  renderer.getCamera().animate(
    { x: (p1.x + p2.x) / 2, y: (p1.y + p2.y) / 2, ratio },
    { duration: prefersReducedMotion ? 0 : CAMERA_ANIM_MS },
  )
}
defineExpose({ zoomBy, fitAll, focusNode, focusNodes, hasNode, nodeViewportPos })
</script>
