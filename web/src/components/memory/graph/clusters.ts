import Graph from 'graphology'
import louvain from 'graphology-communities-louvain'
import type { GraphEdge, GraphNode } from '../../../api/types'

export interface ClusterDefinition {
  id: string
  label: string
  color: string
  labelKey?: string
}

export interface ClusterMeta extends ClusterDefinition {
  count: number
}

export interface PartitionResult {
  assignments: Map<string, string>
  definitions: Map<string, ClusterDefinition>
  clusters: ClusterMeta[]
}

export interface PartitionOptions {
  useLouvain?: boolean
  previous?: Pick<PartitionResult, 'assignments' | 'definitions'> | null
}

// Every entry is at least 6.9:1 against the graph background (#0f172a).
export const CLUSTER_PALETTE = [
  '#7dd3fc',
  '#6ee7b7',
  '#fde047',
  '#f9a8d4',
  '#c4b5fd',
  '#fda4af',
  '#67e8f9',
  '#bef264',
  '#fdba74',
  '#f0abfc',
  '#a5b4fc',
  '#94a3b8',
] as const

const FALLBACK_DEFS: Record<string, ClusterDefinition> = {
  architecture: {
    id: 'kw:architecture',
    label: 'Architecture',
    labelKey: 'memory.graph.clusterNames.architecture',
    color: CLUSTER_PALETTE[0],
  },
  security: {
    id: 'kw:security',
    label: 'Security',
    labelKey: 'memory.graph.clusterNames.security',
    color: CLUSTER_PALETTE[1],
  },
  review: {
    id: 'kw:review',
    label: 'Review',
    labelKey: 'memory.graph.clusterNames.review',
    color: CLUSTER_PALETTE[4],
  },
  modding: {
    id: 'kw:modding',
    label: 'Modding',
    labelKey: 'memory.graph.clusterNames.modding',
    color: CLUSTER_PALETTE[2],
  },
  tasks: {
    id: 'kw:tasks',
    label: 'Tasks',
    labelKey: 'memory.graph.clusterNames.tasks',
    color: CLUSTER_PALETTE[8],
  },
  general: {
    id: 'kw:general',
    label: 'Knowledge',
    labelKey: 'memory.graph.clusterNames.general',
    color: CLUSTER_PALETTE[11],
  },
}

const CR_TOKEN_RE = /\bcr\b/
const HANDOFF_TOKEN_RE = /(?:^|[^\p{L}\p{N}_-])handoff(?![\p{L}\p{N}_-])/u

function fallbackClusterKey(node: GraphNode): string {
  const tStr = ((node.tags || []).join(' ') + ' ' + (node.id || '') + ' ' + (node.title || '')).toLowerCase()
  if (
    tStr.includes('vps') ||
    tStr.includes('oracle') ||
    tStr.includes('architecture') ||
    tStr.includes('harness') ||
    tStr.includes('infra') ||
    tStr.includes('systemd') ||
    (tStr.includes('bielik') && !tStr.includes('eval'))
  ) {
    return 'architecture'
  }
  if (
    tStr.includes('security') ||
    tStr.includes('codeql') ||
    tStr.includes('cwe') ||
    tStr.includes('taint') ||
    tStr.includes('alert')
  ) {
    return 'security'
  }
  // CR is a real review abbreviation. Handoff is topical only as a standalone
  // token; in `auto-handoff` it is receipt metadata, not a subject.
  if (
    tStr.includes('review') ||
    tStr.includes('devin') ||
    HANDOFF_TOKEN_RE.test(tStr) ||
    tStr.includes('sprint') ||
    CR_TOKEN_RE.test(tStr)
  ) {
    return 'review'
  }
  if (
    tStr.includes('modding') ||
    tStr.includes('skellige') ||
    tStr.includes('witcher') ||
    tStr.includes('wiedźmin') ||
    tStr.includes('rpg') ||
    tStr.includes('sandbox')
  ) {
    return 'modding'
  }
  if (
    node.id.startsWith('mem_task_') ||
    tStr.includes('task_') ||
    tStr.includes('receipt') ||
    tStr.includes('audit')
  ) {
    return 'tasks'
  }
  return 'general'
}

function hashString(input: string): number {
  let h = 2166136261
  for (let i = 0; i < input.length; i++) {
    h ^= input.charCodeAt(i)
    h = Math.imul(h, 16777619)
  }
  return h >>> 0
}

function clusterColor(id: string): string {
  return CLUSTER_PALETTE[hashString(id) % CLUSTER_PALETTE.length]
}

const LABEL_STOP_WORDS = new Set([
  'a',
  'an',
  'and',
  'are',
  'as',
  'at',
  'by',
  'czy',
  'dla',
  'do',
  'for',
  'from',
  'i',
  'in',
  'is',
  'jak',
  'memory',
  'mem',
  'na',
  'nie',
  'note',
  'notes',
  'o',
  'of',
  'on',
  'or',
  'oraz',
  'po',
  'receipt',
  'report',
  'raport',
  'się',
  'sie',
  'task',
  'the',
  'to',
  'w',
  'we',
  'with',
  'z',
])

function isIdLikeToken(token: string): boolean {
  return token.length >= 6 && /^[a-f0-9]+$/i.test(token) && /\d/.test(token) && /[a-f]/i.test(token)
}

function meaningfulToken(text: string): string {
  const tokens = text.match(/[\p{L}\p{N}]+/gu) || []
  for (const token of tokens) {
    const lower = token.toLowerCase()
    if (token.length < 2 || LABEL_STOP_WORDS.has(lower) || !/\p{L}/u.test(token) || isIdLikeToken(token)) continue
    const trimmed = token.length > 18 ? `${token.slice(0, 17)}…` : token
    return trimmed.charAt(0).toUpperCase() + trimmed.slice(1)
  }
  return ''
}

function degreeSorted<T extends { id: string }>(members: T[], degrees: Map<string, number>): T[] {
  return [...members].sort((a, b) => {
    const byDegree = (degrees.get(b.id) || 0) - (degrees.get(a.id) || 0)
    if (byDegree !== 0) return byDegree
    return a.id.localeCompare(b.id)
  })
}

function finalizePartition(
  assignments: Map<string, string>,
  definitions: Map<string, ClusterDefinition>,
): PartitionResult {
  const counts = new Map<string, number>()
  for (const clusterId of assignments.values()) {
    counts.set(clusterId, (counts.get(clusterId) || 0) + 1)
  }
  const clusters = [...definitions.values()]
    .map((definition) => ({ ...definition, count: counts.get(definition.id) || 0 }))
    .filter((cluster) => cluster.count > 0)
    .sort((a, b) => b.count - a.count || a.label.localeCompare(b.label))
  return { assignments, definitions, clusters }
}

function assignFallback(
  node: GraphNode,
  assignments: Map<string, string>,
  definitions: Map<string, ClusterDefinition>,
) {
  const definition = FALLBACK_DEFS[fallbackClusterKey(node)]
  assignments.set(node.id, definition.id)
  definitions.set(definition.id, definition)
}

function computeRawPartition(
  nodes: GraphNode[],
  edges: GraphEdge[],
  useLouvain: boolean,
): Pick<PartitionResult, 'assignments' | 'definitions'> {
  const assignments = new Map<string, string>()
  const definitions = new Map<string, ClusterDefinition>()
  if (!useLouvain) {
    for (const node of nodes) assignFallback(node, assignments, definitions)
    return { assignments, definitions }
  }

  const graph = new Graph({ multi: false, type: 'directed' })
  for (const node of nodes) graph.addNode(node.id)
  for (const edge of edges) {
    if (graph.hasNode(edge.source) && graph.hasNode(edge.target) && !graph.hasEdge(edge.source, edge.target)) {
      graph.addEdge(edge.source, edge.target)
    }
  }

  const degrees = new Map<string, number>()
  graph.forEachNode((id) => degrees.set(id, graph.degree(id)))
  const communities = louvain(graph, { getEdgeWeight: null, randomWalk: false })
  const groups = new Map<number, GraphNode[]>()
  for (const node of nodes) {
    if ((degrees.get(node.id) || 0) === 0) continue
    const community = communities[node.id]
    if (typeof community !== 'number') continue
    const members = groups.get(community)
    if (members) {
      members.push(node)
    } else {
      groups.set(community, [node])
    }
  }

  for (const members of groups.values()) {
    const representative = degreeSorted(members, degrees)[0]
    if (!representative) continue
    const id = `community:${representative.id}`
    const label = meaningfulToken(representative.title) || meaningfulToken(representative.id) || representative.id
    definitions.set(id, { id, label, color: clusterColor(id) })
    for (const member of members) assignments.set(member.id, id)
  }

  for (const node of nodes) {
    if (!assignments.has(node.id)) assignFallback(node, assignments, definitions)
  }
  return { assignments, definitions }
}

function stabilizePartition(
  raw: Pick<PartitionResult, 'assignments' | 'definitions'>,
  previous: Pick<PartitionResult, 'assignments' | 'definitions'>,
): PartitionResult {
  const membersByRawCluster = new Map<string, string[]>()
  for (const [nodeId, clusterId] of raw.assignments) {
    const members = membersByRawCluster.get(clusterId)
    if (members) {
      members.push(nodeId)
    } else {
      membersByRawCluster.set(clusterId, [nodeId])
    }
  }

  const definitions = new Map(previous.definitions)
  const rawToFinal = new Map<string, string>()
  for (const [rawClusterId, members] of membersByRawCluster) {
    const votes = new Map<string, number>()
    for (const nodeId of members) {
      const previousClusterId = previous.assignments.get(nodeId)
      if (previousClusterId) votes.set(previousClusterId, (votes.get(previousClusterId) || 0) + 1)
    }
    let finalClusterId = rawClusterId
    if (votes.size > 0) {
      finalClusterId = [...votes.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))[0][0]
    }
    const rawDefinition = raw.definitions.get(rawClusterId)
    if (!definitions.has(finalClusterId) && rawDefinition) {
      definitions.set(finalClusterId, { ...rawDefinition, id: finalClusterId })
    }
    rawToFinal.set(rawClusterId, finalClusterId)
  }

  const assignments = new Map<string, string>()
  for (const [nodeId, rawClusterId] of raw.assignments) {
    const previousClusterId = previous.assignments.get(nodeId)
    assignments.set(nodeId, previousClusterId || rawToFinal.get(rawClusterId) || rawClusterId)
  }
  return finalizePartition(assignments, definitions)
}

export function computePartition(
  nodes: GraphNode[],
  edges: GraphEdge[],
  options: PartitionOptions = {},
): PartitionResult {
  const raw = computeRawPartition(nodes, edges, options.useLouvain ?? true)
  if (!options.previous) return finalizePartition(raw.assignments, raw.definitions)
  return stabilizePartition(raw, options.previous)
}
