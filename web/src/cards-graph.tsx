import { useMemo, type ReactNode } from 'react'
import { Network, Star, Unlink } from 'lucide-react'

type Thread = { thread_id: number; subject: string; favorite: boolean }
type GraphNode<T> = { thread: T; parent?: number }
const PREFIXES = new Set(['re', 'fw', 'fwd', '회신', '전달', '답장'])
// Bound work on unusually long subjects. Normal subjects rarely have this many distinct words.
const MAX_TERMS = 24
const COLUMNS = 2

function titleTerms(title: string) {
  const words = title.normalize('NFKC').toLowerCase().match(/[\p{L}\p{N}]+/gu) ?? []
  const first = words.findIndex(word => !PREFIXES.has(word))
  if (first < 0) return []
  return [...new Set(words.slice(first).filter(word => /\p{L}/u.test(word)))]
    .slice(0, MAX_TERMS).sort()
}

function groupThreads<T extends Thread>(threads: readonly T[]) {
  const lastByPair = new Map<string, number>()
  const rootByIndex: number[] = []
  const groups = new Map<number, GraphNode<T>[]>()

  for (const [index, thread] of threads.entries()) {
    const terms = titleTerms(thread.subject)
    let closest = -1
    for (let first = 0; first < terms.length - 1; first++) {
      for (let second = first + 1; second < terms.length; second++) {
        const pair = `${terms[first]} ${terms[second]}`
        closest = Math.max(closest, lastByPair.get(pair) ?? -1)
        lastByPair.set(pair, index)
      }
    }
    const root = closest < 0 ? index : rootByIndex[closest]
    rootByIndex.push(root)
    const node = { thread, parent: threads[closest]?.thread_id }
    const group = groups.get(root)
    if (group) group.push(node)
    else groups.set(root, [node])
  }
  return [...groups.values()]
}

function GraphMap<T extends Thread>({ group, selected, renderNode }: {
  group: GraphNode<T>[]; selected: number | null; renderNode: (thread: T) => ReactNode
}) {
  const positions = new Map(group.map(({ thread }, index) => [thread.thread_id, index]))
  const links = group.flatMap(({ thread, parent }, to) => {
    const from = parent === undefined ? undefined : positions.get(parent)
    return from === undefined ? [] : [{ from, to, thread }]
  })
  const x = (index: number) => index % COLUMNS + .5
  const y = (index: number) => Math.floor(index / COLUMNS) + .5
  return <div className="cards-graph-map">
    <svg className="cards-graph-links" viewBox={`0 0 ${COLUMNS} ${Math.ceil(group.length / COLUMNS)}`}
      preserveAspectRatio="none" aria-hidden="true">
      {links.map(({ from, to, thread }) => {
        // Keep vertical segments in the gap between the two columns.
        const lane = 1 + ((to % 5) - 2) * .02
        const points = `${x(from)},${y(from)} ${lane},${y(from)} ${lane},${y(to)} ${x(to)},${y(to)}`
        return <polyline key={thread.thread_id} points={points} fill="none"
          data-active={selected === group[from].thread.thread_id || selected === thread.thread_id}
          vectorEffect="non-scaling-stroke" />
      })}
    </svg>
    <ul className="sr-only" aria-label="스레드 연결 관계">
      {links.map(({ from, thread }) => <li key={thread.thread_id}>{group[from].thread.subject} ↔ {thread.subject}</li>)}
    </ul>
    <div className="cards-graph-nodes">{group.map(({ thread }) => renderNode(thread))}</div>
  </div>
}

export function CardsGraph<T extends Thread>({ threads, selected, renderNode }: {
  threads: readonly T[]; selected: number | null; renderNode: (thread: T) => ReactNode
}) {
  const groups = useMemo(() => groupThreads(threads), [threads])
  const linked = groups.filter(group => group.length > 1)
  const isolated = groups.filter(group => group.length === 1).map(([node]) => node.thread)
  const pinned = isolated.filter(thread => thread.favorite)
  const unpinned = isolated.filter(thread => !thread.favorite)
  return <>
    <p className="cards-view-explanation">불러온 스레드의 제목에서 공통 낱말이 두 개 이상인 항목을 연결합니다.</p>
    {pinned.length > 0 && <section aria-label="연결 없는 즐겨찾기" className="cards-favorite-section cards-graph-section">
      <h3><Star aria-hidden="true" />연결 없는 즐겨찾기</h3>
      <div className="cards-grid">{pinned.map(renderNode)}</div>
    </section>}
    {linked.length > 0 && <section aria-label="연결된 스레드" className="cards-graph-section">
      <h3><Network aria-hidden="true" />연결된 스레드</h3>
      {linked.map(group => <GraphMap key={group[0].thread.thread_id} group={group} selected={selected} renderNode={renderNode} />)}
    </section>}
    {unpinned.length > 0 && <section aria-label="연결 없는 스레드" className="cards-graph-section">
      <h3><Unlink aria-hidden="true" />연결 없는 스레드</h3>
      <div className="cards-grid">{unpinned.map(renderNode)}</div>
    </section>}
  </>
}
