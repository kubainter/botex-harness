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

export type CanonicalDomainKey =
  | 'architecture'
  | 'security'
  | 'lessons'
  | 'decisions'
  | 'review'
  | 'modding'
  | 'tasks'
  | 'general'

const CANONICAL_DOMAIN_DEFS: Record<CanonicalDomainKey, ClusterDefinition> = {
  architecture: {
    id: 'domain:architecture',
    label: 'Architecture',
    labelKey: 'memory.graph.clusterNames.architecture',
    color: CLUSTER_PALETTE[0],
  },
  security: {
    id: 'domain:security',
    label: 'Security',
    labelKey: 'memory.graph.clusterNames.security',
    color: CLUSTER_PALETTE[1],
  },
  lessons: {
    id: 'domain:lessons',
    label: 'Lessons',
    labelKey: 'memory.graph.clusterNames.lessons',
    color: CLUSTER_PALETTE[3],
  },
  decisions: {
    id: 'domain:decisions',
    label: 'Decisions',
    labelKey: 'memory.graph.clusterNames.decisions',
    color: CLUSTER_PALETTE[5],
  },
  review: {
    id: 'domain:review',
    label: 'Review',
    labelKey: 'memory.graph.clusterNames.review',
    color: CLUSTER_PALETTE[4],
  },
  modding: {
    id: 'domain:modding',
    label: 'Modding',
    labelKey: 'memory.graph.clusterNames.modding',
    color: CLUSTER_PALETTE[2],
  },
  tasks: {
    id: 'domain:tasks',
    label: 'Tasks',
    labelKey: 'memory.graph.clusterNames.tasks',
    color: CLUSTER_PALETTE[8],
  },
  general: {
    id: 'domain:general',
    label: 'Knowledge',
    labelKey: 'memory.graph.clusterNames.general',
    color: CLUSTER_PALETTE[11],
  },
}

const CR_TOKEN_RE = /\bcr\b/
const HANDOFF_TOKEN_RE = /(?:^|[^\p{L}\p{N}_-])handoff(?![\p{L}\p{N}_-])/u

export function resolveCanonicalDomain(node: GraphNode): CanonicalDomainKey {
  const tStr = ((node.tags || []).join(' ') + ' ' + (node.id || '') + ' ' + (node.title || '')).toLowerCase()
  if (
    tStr.includes('task-receipt') ||
    tStr.includes('auto-handoff') ||
    tStr.includes('task_report') ||
    node.id.startsWith('mem_task_')
  ) {
    return 'tasks'
  }
  if (
    tStr.includes('security') ||
    tStr.includes('codeql') ||
    tStr.includes('cwe') ||
    tStr.includes('taint') ||
    tStr.includes('alert') ||
    tStr.includes('audit')
  ) {
    return 'security'
  }
  if (
    tStr.includes('vps') ||
    tStr.includes('oracle') ||
    tStr.includes('architecture') ||
    tStr.includes('harness') ||
    tStr.includes('infra') ||
    tStr.includes('systemd') ||
    tStr.includes('cloud-edge') ||
    /\bedge\b/.test(tStr) ||
    (tStr.includes('bielik') && !tStr.includes('eval'))
  ) {
    return 'architecture'
  }
  if (
    tStr.includes('lesson') ||
    tStr.includes('meta-harness') ||
    tStr.includes('self-improvement') ||
    tStr.includes('swarm-brainstorm')
  ) {
    return 'lessons'
  }
  if (
    tStr.includes('decision') ||
    tStr.includes('synthesis') ||
    tStr.includes('synteza') ||
    /\badr\b/.test(tStr) ||
    tStr.includes('compiled_truth')
  ) {
    return 'decisions'
  }
  if (
    tStr.includes('review') ||
    tStr.includes('devin') ||
    tStr.includes('trio') ||
    tStr.includes('sprint') ||
    HANDOFF_TOKEN_RE.test(tStr) ||
    CR_TOKEN_RE.test(tStr)
  ) {
    return 'review'
  }
  if (
    tStr.includes('modding') ||
    tStr.includes('skellige') ||
    tStr.includes('witcher') ||
    tStr.includes('wiedźmin') ||
    tStr.includes('mcme') ||
    tStr.includes('pyrkon') ||
    tStr.includes('rpg') ||
    tStr.includes('sandbox')
  ) {
    return 'modding'
  }
  if (tStr.includes('task_') || tStr.includes('receipt')) {
    return 'tasks'
  }
  return 'general'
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
  const definition = CANONICAL_DOMAIN_DEFS[resolveCanonicalDomain(node)]
  assignments.set(node.id, definition.id)
  definitions.set(definition.id, definition)
}

function pickMajorityDomain(members: GraphNode[]): CanonicalDomainKey {
  const votes = new Map<CanonicalDomainKey, number>()
  for (const member of members) {
    const domain = resolveCanonicalDomain(member)
    votes.set(domain, (votes.get(domain) || 0) + 1)
  }
  const substantive = [...votes.entries()].filter(([domain]) => domain !== 'tasks' && domain !== 'general')
  const pool = substantive.length > 0 ? substantive : [...votes.entries()]
  pool.sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
  return pool[0]?.[0] ?? 'general'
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
    if (members.length === 0) continue
    const domain = pickMajorityDomain(members)
    const definition = CANONICAL_DOMAIN_DEFS[domain]
    definitions.set(definition.id, definition)
    for (const member of members) assignments.set(member.id, definition.id)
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
