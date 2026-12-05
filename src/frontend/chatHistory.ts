// Chat history kept in the browser's localStorage (no server or database).
// Storage is per browser and per origin (e.g. http://localhost:5173), so a
// different browser, port, or private window starts with an empty history.

export type Citation = {
  filename: string
  documentId: number
  chunkId: number
  pageNumber: number
}

export type AnswerBlock = {
  filename: string
  excerpt: string
  documentId: number
  chunkId: number
  pageNumber: number
  sectionLabel?: string
  highlight?: string | null
}

export type Message = {
  id: number
  // 'notice': small centred status line (uploads, deletions), not a chat bubble.
  role: 'assistant' | 'user' | 'notice'
  text: string
  tone?: 'info' | 'error'
  citations?: Citation[]
  answerBlocks?: AnswerBlock[]
  // True only while a freshly received answer is being typed out; never saved.
  animate?: boolean
}

export type Conversation = {
  id: string
  title: string
  createdAt: number
  updatedAt: number
  messages: Message[]
}

const CONVERSATIONS_KEY = 'document-qna.conversations.v1'
const ACTIVE_KEY = 'document-qna.active-conversation.v1'
const MAX_CONVERSATIONS = 100
export const NEW_CHAT_TITLE = 'New chat'

let lastMessageId = 0

// Unique, increasing ids even when two messages are created in the same millisecond.
export const nextMessageId = () => {
  lastMessageId = Math.max(Date.now(), lastMessageId + 1)
  return lastMessageId
}

export const newConversationId = () =>
  globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`

export const makeTitle = (text: string) => {
  const clean = text.replace(/\s+/g, ' ').trim()
  return clean.length > 48 ? `${clean.slice(0, 47)}…` : clean || NEW_CHAT_TITLE
}

export function loadConversations(): Conversation[] {
  try {
    const raw = localStorage.getItem(CONVERSATIONS_KEY)
    const parsed: unknown = raw ? JSON.parse(raw) : []
    return Array.isArray(parsed)
      ? (parsed as Conversation[]).filter((item) => item && item.id && Array.isArray(item.messages))
      : []
  } catch {
    return []
  }
}

export function saveConversations(conversations: Conversation[]) {
  const toSave = [...conversations]
    .sort((a, b) => b.updatedAt - a.updatedAt)
    .slice(0, MAX_CONVERSATIONS)
  // The typing flag is UI-only: restored chats should appear instantly.
  const withoutTypingFlag = (key: string, value: unknown) => (key === 'animate' ? undefined : value)

  // If storage is full, drop the oldest chats until it fits.
  while (toSave.length) {
    try {
      localStorage.setItem(CONVERSATIONS_KEY, JSON.stringify(toSave, withoutTypingFlag))
      return
    } catch {
      toSave.pop()
    }
  }
  localStorage.removeItem(CONVERSATIONS_KEY)
}

export function loadActiveConversationId(conversations: Conversation[]): string | null {
  try {
    const id = localStorage.getItem(ACTIVE_KEY)
    return id && conversations.some((conversation) => conversation.id === id) ? id : null
  } catch {
    return null
  }
}

export function saveActiveConversationId(id: string | null) {
  try {
    if (id) localStorage.setItem(ACTIVE_KEY, id)
    else localStorage.removeItem(ACTIVE_KEY)
  } catch {
    // Storage unavailable (e.g. disabled cookies); history just won't persist.
  }
}

export const isConversationsStorageEvent = (event: StorageEvent) =>
  event.key === CONVERSATIONS_KEY

export function formatWhen(timestamp: number) {
  const date = new Date(timestamp)
  const now = new Date()
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
  if (timestamp >= startOfToday) {
    return date.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })
  }
  if (timestamp >= startOfToday - 86_400_000) return 'Yesterday'
  return date.toLocaleDateString(undefined, { day: 'numeric', month: 'short' })
}
