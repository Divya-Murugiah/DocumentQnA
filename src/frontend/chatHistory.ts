// With the local backend, chat history lives in the browser's localStorage - no server
// or database involved. (The Azure backend keeps it in Cosmos DB; see serverHistory.ts.)
// It's tied to the browser and the origin (like http://localhost:5173), so if you
// switch browsers, change the port or open a private window, you start fresh.

// Numbers from the local backend, strings from the Azure backend.
export type DocumentId = number | string

export type Citation = {
  filename: string
  documentId: DocumentId
  chunkId: number | string
  pageNumber: number
}

export type AnswerBlock = {
  filename: string
  excerpt: string
  documentId: DocumentId
  chunkId: number | string
  pageNumber: number
  sectionLabel?: string
  highlight?: string | null
}

export type Message = {
  id: number
  // 'notice' is the small centred status line for uploads and deletions, not a chat bubble.
  role: 'assistant' | 'user' | 'notice'
  text: string
  tone?: 'info' | 'error'
  citations?: Citation[]
  answerBlocks?: AnswerBlock[]
  // Only true while a new answer is being typed out. We never save this.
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

// Ids that are unique and always go up, even if two messages land in the same millisecond.
export const nextMessageId = () => {
  lastMessageId = Math.max(Date.now(), lastMessageId + 1)
  return lastMessageId
}

export const newConversationId = () =>
  globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`

// A chat is named after its first question, cut down to fit the sidebar.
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
  // The typing flag is just for the UI. Chats loaded from storage should show up instantly.
  const withoutTypingFlag = (key: string, value: unknown) => (key === 'animate' ? undefined : value)

  // If storage is full, keep dropping the oldest chats until everything fits.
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
    // Storage isn't available (cookies turned off, maybe). History just won't be saved.
  }
}

export const isConversationsStorageEvent = (event: StorageEvent) =>
  event.key === CONVERSATIONS_KEY

// The time under each chat in the sidebar: "14:05" for today, "Yesterday", or "3 Dec".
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
