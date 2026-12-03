export type CommandItem = {
  name: string
  kind: 'builtin' | 'skill'
  description: string
  invocation?: 'auto' | 'user'
  takesArgument: boolean
  disabled: boolean
}

export type ListedSkill = {
  name: string
  description: string
  enabled: boolean
  invocation: NonNullable<CommandItem['invocation']>
}

export type CommandGroups = { builtin: CommandItem[]; skill: CommandItem[] }

export const SLASH_MENU_ID = 'qa-slash-menu'
export const optionId = (name: string) => 'qa-command-' + name

function builtin(name: string, description: string, takesArgument = false): CommandItem {
  return { name, kind: 'builtin', description, takesArgument, disabled: false }
}

export const BUILTIN_COMMANDS: readonly CommandItem[] = [
  builtin('new', '새 대화를 엽니다'),
  builtin('clear', '새 대화를 엽니다'),
  builtin('compact', '지금 대화를 압축합니다', true),
  builtin('context', '문맥 사용량과 내역을 엽니다'),
  builtin('model', '메인 에이전트 모델 고르기를 엽니다'),
  builtin('rename', '지금 대화의 이름을 바꿉니다', true),
  builtin('help', '명령과 스킬 목록을 엽니다'),
]

export function skillCommands(skills: ListedSkill[]): CommandItem[] {
  return skills.filter(skill => skill.enabled).map(({ name, description, invocation }) => ({
    name, kind: 'skill', description, invocation, takesArgument: true, disabled: false,
  }))
}

export function invocationLabel(invocation: CommandItem['invocation']): string {
  return invocation === 'user' ? '직접 호출' : '자동'
}

export function filterCommands(query: string, items: CommandItem[]): CommandGroups {
  const needle = query.toLowerCase()
  const starts = items.filter(item => item.name.startsWith(needle))
  const contains = items.filter(item =>
    !item.name.startsWith(needle) && (item.name.includes(needle) || item.description.toLowerCase().includes(needle)),
  )
  const matches = [...starts, ...contains]
  return {
    builtin: matches.filter(item => item.kind === 'builtin'),
    skill: matches.filter(item => item.kind === 'skill'),
  }
}

export function leadingCommand(text: string, items: CommandItem[]): { item: CommandItem; rest: string } | null {
  const match = /^\/([a-z][a-z0-9_]*)(?=\s|$)/.exec(text)
  const item = match && items.find(candidate => candidate.name === match[1])
  return item && match ? { item, rest: text.slice(match[0].length).trimStart() } : null
}
