// Chat history kept on the server (Cosmos DB) when the Azure backend is used.
// Each signed-in user sees only their own chats. The page keeps working with
// its in-memory list; syncServerConversations() sends whatever changed.
import { apiFetch } from './backend'
import type { Conversation } from './chatHistory'

// What the server last confirmed for each conversation (serialised, without UI flags).
const synced = new Map<string, string>()
// One request at a time per conversation, so an older save never lands after a newer one.
const pending = new Map<string, Promise<unknown>>()

const serialise = (conversation: Conversation) =>
  JSON.stringify(conversation, (key, value) => (key === 'animate' ? undefined : value))

const path = (id: string) => `/api/conversations/${encodeURIComponent(id)}`

// Chains the request onto whatever is already pending for this conversation.
function enqueue(id: string, request: () => Promise<Response>, onFailure: () => void) {
  const previous = pending.get(id) ?? Promise.resolve()
  const next = previous
    .then(request)
    .then((response) => {
      if (!response.ok) onFailure()
    })
    .catch(onFailure)
  pending.set(id, next)
}

export async function loadServerConversations(): Promise<Conversation[]> {
  const response = await apiFetch('/api/conversations')
  if (!response.ok) throw new Error(`Could not load chat history (${response.status}).`)
  const { conversations } = (await response.json()) as { conversations: Conversation[] }
  synced.clear()
  for (const conversation of conversations) synced.set(conversation.id, serialise(conversation))
  return conversations
}

// Compares the page's chats with what the server last confirmed: anything new or
// changed gets a PUT, and anything that's gone gets a DELETE.
export function syncServerConversations(conversations: Conversation[]) {
  const current = new Map(conversations.map((conversation) => [conversation.id, conversation]))

  for (const [id, conversation] of current) {
    const body = serialise(conversation)
    if (synced.get(id) === body) continue
    synced.set(id, body)
    enqueue(
      id,
      () => apiFetch(path(id), { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body }),
      () => synced.delete(id), // retried with the next change
    )
  }

  for (const id of [...synced.keys()]) {
    if (current.has(id)) continue
    synced.delete(id)
    enqueue(id, () => apiFetch(path(id), { method: 'DELETE' }), () => undefined)
  }
}
