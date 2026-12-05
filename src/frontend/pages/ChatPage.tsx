import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react'
import {
  NEW_CHAT_TITLE,
  formatWhen,
  isConversationsStorageEvent,
  loadActiveConversationId,
  loadConversations,
  makeTitle,
  newConversationId,
  nextMessageId,
  saveActiveConversationId,
  saveConversations,
  type AnswerBlock,
  type Citation,
  type Conversation,
  type DocumentId,
  type Message,
} from '../chatHistory'
import { getSmallTalkReply, stripLeadingSmallTalk } from '../smallTalk'
import { API_UNREACHABLE } from '../config'
import { apiFetch, isAzure, signedInUser } from '../backend'
import { loadServerConversations, syncServerConversations } from '../serverHistory'
import './ChatPage.css'

const WORD_DELAY_MS = 25
// If you change this, change the .toast animation length in ChatPage.css too.
const TOAST_DURATION_MS = 3200
const GREETING = 'Hey there! How are you doing today? I am your document assistant. Upload a document and ask me a question.'
const NO_MESSAGES: Message[] = []

// The backend saves uploads under a cleaned-up name ("My Policy.pdf" becomes
// "My_Policy.pdf"), so we check both. This copies what sanitize_filename does in app.py.
const isSameUploadedFile = (uploadedName: string, storedName: string) => {
  if (!uploadedName) return false
  const sanitized = uploadedName.replace(/[^A-Za-z0-9._-]/g, '_').replace(/^\.+|\.+$/g, '')
  return uploadedName === storedName || sanitized === storedName
}

const prefersReducedMotion = () =>
  typeof window !== 'undefined' &&
  window.matchMedia?.('(prefers-reduced-motion: reduce)').matches

// Shows the text one word at a time. Screen readers get the whole thing straight away.
// Pass animate=false (for messages loaded from history, say) and it just appears.
function TypedText({
  text,
  animate = true,
  onProgress,
  onDone,
}: {
  text: string
  animate?: boolean
  onProgress?: () => void
  onDone?: () => void
}) {
  const tokens = useMemo(() => text.split(/(\s+)/).filter(Boolean), [text])
  const [shown, setShown] = useState(0)
  const callbacks = useRef({ onProgress, onDone })

  useEffect(() => {
    callbacks.current = { onProgress, onDone }
  })

  useEffect(() => {
    if (!animate) return

    if (prefersReducedMotion()) {
      const timer = window.setTimeout(() => {
        setShown(tokens.length)
        callbacks.current.onDone?.()
      }, 0)
      return () => window.clearTimeout(timer)
    }

    let count = 0
    const timer = window.setInterval(() => {
      // Every step shows one more word and the space after it.
      count = Math.min(count + 2, tokens.length)
      setShown(count)
      if (count >= tokens.length) {
        window.clearInterval(timer)
        callbacks.current.onDone?.()
      }
    }, WORD_DELAY_MS)
    return () => window.clearInterval(timer)
  }, [tokens, animate])

  useEffect(() => {
    if (shown) callbacks.current.onProgress?.()
  }, [shown])

  const visible = animate ? shown : tokens.length

  // Only render the text once, otherwise copying an answer would copy it twice.
  return <>{tokens.slice(0, visible).join('')}</>
}

// Builds "found in 1 document", "found in 2 sections of 1 document", "found in 2 documents" etc.
// We count files, not answer blocks, since a few blocks can come from the same file.
function describeSources(blocks: AnswerBlock[]) {
  const documentCount = new Set(blocks.map((block) => block.filename)).size
  const documents = `${documentCount} ${documentCount === 1 ? 'document' : 'documents'}`
  if (blocks.length === documentCount) return `Relevant information found in ${documents}.`
  return `Relevant information found in ${blocks.length} sections ${documentCount === 1 ? 'of' : 'across'} ${documents}.`
}

// Types out the answer blocks one after another. Each block's citation shows up when it's done.
function AnswerMessage({
  blocks,
  animate,
  onProgress,
  onDone,
  onOpenDocument,
}: {
  blocks: AnswerBlock[]
  animate: boolean
  onProgress: () => void
  onDone: () => void
  onOpenDocument: (documentId: DocumentId, filename: string) => void
}) {
  const [typedBlocks, setTypedBlocks] = useState(0)
  const activeBlock = animate ? typedBlocks : blocks.length

  return (
    <div className="answer-document-list">
      <div className="answer-source-count">{describeSources(blocks)}</div>
      {blocks.slice(0, activeBlock + 1).map((block, index) => (
        <div
          className="answer-document-block"
          key={`${block.documentId}-${block.chunkId}`}
        >
          {index > 0 && <div className="answer-divider" />}
          <div className="answer-document-name">{block.filename}</div>
          {block.sectionLabel && (
            <div className="answer-section-label">{block.sectionLabel}</div>
          )}
          {block.highlight && (
            <div className="answer-highlight">
              Answer: <strong>{block.highlight}</strong>
            </div>
          )}
          <div className="answer-document-text">
            <TypedText
              text={block.excerpt}
              animate={animate}
              onProgress={onProgress}
              onDone={() => {
                setTypedBlocks((current) => Math.max(current, index + 1))
                if (index + 1 === blocks.length) onDone()
              }}
            />
          </div>
          <div className="citations" aria-label="Answer source">
            <button
              className="citation-chip"
              type="button"
              title={`Open ${block.filename} in its default app (page ${block.pageNumber || 1})`}
              onClick={() => onOpenDocument(block.documentId, block.filename)}
            >
              <span className="citation-file">{block.filename}</span>
              <span className="citation-page">- Page {block.pageNumber || 1}</span>
            </button>
          </div>
        </div>
      ))}
    </div>
  )
}

function ChatPage() {
  // With the Azure backend, chats come from the server (per signed-in user) once they've loaded.
  const [conversations, setConversations] = useState<Conversation[]>(() =>
    isAzure() ? [] : loadConversations(),
  )
  const [historyLoaded, setHistoryLoaded] = useState(() => !isAzure())
  const [activeId, setActiveId] = useState<string | null>(() =>
    isAzure() ? null : loadActiveConversationId(loadConversations()),
  )
  const [question, setQuestion] = useState('')
  const [fileName, setFileName] = useState('')
  const [isUploading, setIsUploading] = useState(false)
  const [indexProgress, setIndexProgress] = useState(0)
  const [indexStatus, setIndexStatus] = useState('')
  const [documentsOpen, setDocumentsOpen] = useState(false)
  const [toasts, setToasts] = useState<Array<{ id: number; text: string; tone: 'info' | 'error' }>>([])
  const [documents, setDocuments] = useState<Array<{
    id: DocumentId
    filename: string
    size_bytes: number
    uploaded_at: string
  }>>([])

  const account = signedInUser()
  const messagesRef = useRef<HTMLDivElement>(null)
  const documentsPanelRef = useRef<HTMLElement>(null)
  const documentsButtonRef = useRef<HTMLButtonElement>(null)

  const activeConversation = conversations.find((conversation) => conversation.id === activeId)
  const messages = activeConversation?.messages ?? NO_MESSAGES
  const sortedConversations = useMemo(
    () => [...conversations].sort((a, b) => b.updatedAt - a.updatedAt),
    [conversations],
  )

  // --- Chat history (localStorage locally, the server with Azure) ---

  // Save after every change. With Azure we wait until the user's saved chats have
  // loaded, so syncing starts from what the server already has.
  useEffect(() => {
    if (!isAzure()) {
      saveConversations(conversations)
    } else if (historyLoaded) {
      syncServerConversations(conversations)
    }
  }, [conversations, historyLoaded])

  useEffect(() => {
    saveActiveConversationId(activeId)
  }, [activeId])

  // If you have the app open in a few tabs, keep them in sync so they don't overwrite each other's chats.
  useEffect(() => {
    if (isAzure()) return // history is on the server; nothing to sync between tabs here
    const handleStorage = (event: StorageEvent) => {
      if (isConversationsStorageEvent(event)) setConversations(loadConversations())
    }
    window.addEventListener('storage', handleStorage)
    return () => window.removeEventListener('storage', handleStorage)
  }, [])

  // Gives back the id of the current conversation, or starts a new one. The
  // conversation isn't actually created until addMessage gets its first message.
  const ensureConversation = () => {
    if (activeId) return activeId
    const id = newConversationId()
    setActiveId(id)
    return id
  }

  // Messages go into the conversation they belong to, so if you switch chats
  // while waiting, the answer still ends up in the right one.
  const addMessage = (
    conversationId: string,
    message: Omit<Message, 'id'>,
    { setsTitle = true }: { setsTitle?: boolean } = {},
  ) => {
    const fullMessage: Message = { id: nextMessageId(), ...message }
    const namesChat = setsTitle && message.role === 'user'
    setConversations((current) => {
      const now = Date.now()
      const existing = current.find((conversation) => conversation.id === conversationId)
      if (!existing) {
        return [
          {
            id: conversationId,
            title: namesChat ? makeTitle(message.text) : NEW_CHAT_TITLE,
            createdAt: now,
            updatedAt: now,
            messages: [fullMessage],
          },
          ...current,
        ]
      }
      return current.map((conversation) =>
        conversation.id === conversationId
          ? {
              ...conversation,
              title:
                conversation.title === NEW_CHAT_TITLE && namesChat
                  ? makeTitle(message.text)
                  : conversation.title,
              updatedAt: now,
              messages: [...conversation.messages, fullMessage],
            }
          : conversation,
      )
    })
  }

  const addAssistantText = (conversationId: string, text: string) =>
    addMessage(conversationId, { role: 'assistant', text, animate: true })

  // A little popup that fades in, hangs around for a moment, then fades out (see .toast in the CSS).
  const showToast = (text: string, tone: 'info' | 'error') => {
    const id = nextMessageId()
    setToasts((current) => [...current, { id, text, tone }])
    window.setTimeout(() => {
      setToasts((current) => current.filter((toast) => toast.id !== id))
    }, TOAST_DURATION_MS)
  }

  // With the Azure backend, load this user's chats. Any chat started before they arrive is kept.
  useEffect(() => {
    if (!isAzure()) return
    let cancelled = false
    loadServerConversations()
      .then((saved) => {
        if (cancelled) return
        setConversations((current) => [
          ...saved,
          ...current.filter((conversation) => !saved.some((item) => item.id === conversation.id)),
        ])
        setActiveId((current) => current ?? loadActiveConversationId(saved))
      })
      .catch(() => {
        if (!cancelled) showToast('Could not load your chat history.', 'error')
      })
      .finally(() => {
        if (!cancelled) setHistoryLoaded(true)
      })
    return () => {
      cancelled = true
    }
  }, [])

  // For things like uploads and deletions we show a popup, and also drop a small
  // centred line into the chat so there's a record of it in the history.
  const addNotice = (conversationId: string, text: string, tone: 'info' | 'error' = 'info') => {
    addMessage(conversationId, { role: 'notice', text, tone })
    showToast(text, tone)
  }

  // Once an answer has finished typing, switch its animation off so it doesn't
  // type itself out again when you come back to this chat.
  const markTyped = (conversationId: string, messageId: number) => {
    setConversations((current) =>
      current.map((conversation) =>
        conversation.id === conversationId
          ? {
              ...conversation,
              messages: conversation.messages.map((message) =>
                message.id === messageId ? { ...message, animate: false } : message,
              ),
            }
          : conversation,
      ),
    )
  }

  // The local backend opens the file in the computer's default app; the Azure backend
  // returns a short-lived link that opens in a new tab. If it fails (say the document
  // was deleted after this answer was saved), the error shows up in the chat.
  const openDocument = async (documentId: DocumentId, filename: string) => {
    let errorText = ''
    // Open the tab now, while the click still counts as a user action. A tab opened
    // after the request finishes would be blocked as a pop-up.
    const tab = isAzure() ? window.open('', '_blank') : null
    try {
      const params = new URLSearchParams({ filename })
      const response = await apiFetch(
        `/api/documents/${encodeURIComponent(String(documentId))}/open?${params.toString()}`,
        { method: 'POST' },
      )
      const result = await response.json().catch(() => ({}))
      if (!response.ok) {
        errorText = result.error ?? `Could not open ${filename}.`
      } else if (result.url) {
        if (tab) tab.location.href = result.url
        else window.open(result.url, '_blank', 'noopener')
      }
    } catch {
      errorText = `Could not connect to the document API. ${API_UNREACHABLE}`
    }
    if (errorText) {
      tab?.close()
      addNotice(ensureConversation(), errorText, 'error')
    }
  }

  // The "just uploaded" chip should only show in the chat where the file was uploaded.
  const openConversation = (id: string | null) => {
    if (id !== activeId) setFileName('')
    setActiveId(id)
  }

  const startNewChat = () => {
    openConversation(null)
    setQuestion('')
  }

  const deleteConversation = (conversation: Conversation) => {
    if (!window.confirm(`Delete the chat "${conversation.title}"? This cannot be undone.`)) return
    setConversations((current) => current.filter((item) => item.id !== conversation.id))
    if (conversation.id === activeId) setActiveId(null)
  }

  // --- Documents panel ---

  // Close the documents panel when you click outside it or press Escape. We ignore
  // clicks on the toggle button, since that has its own handler for opening and closing.
  useEffect(() => {
    if (!documentsOpen) return

    const handlePointerDown = (event: PointerEvent) => {
      const target = event.target as Node
      if (documentsPanelRef.current?.contains(target)) return
      if (documentsButtonRef.current?.contains(target)) return
      setDocumentsOpen(false)
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setDocumentsOpen(false)
    }

    document.addEventListener('pointerdown', handlePointerDown)
    document.addEventListener('keydown', handleKeyDown)
    return () => {
      document.removeEventListener('pointerdown', handlePointerDown)
      document.removeEventListener('keydown', handleKeyDown)
    }
  }, [documentsOpen])

  // --- Scrolling ---

  // Keep the latest message in view: scroll to the bottom when something new comes
  // in, and follow the typing - unless the user has scrolled up to read something.
  const scrollToBottom = useCallback((force: boolean) => {
    const element = messagesRef.current
    if (!element) return
    const distanceFromBottom = element.scrollHeight - element.scrollTop - element.clientHeight
    if (force || distanceFromBottom < 120) {
      element.scrollTop = element.scrollHeight
    }
  }, [])

  const followTyping = useCallback(() => scrollToBottom(false), [scrollToBottom])

  useEffect(() => {
    scrollToBottom(true)
  }, [messages.length, activeId, scrollToBottom])

  // --- Documents API ---

  const loadDocuments = async () => {
    try {
      const response = await apiFetch('/api/documents')
      const result = await response.json()
      if (response.ok) setDocuments(result.documents)
    } catch {
      setDocuments([])
    }
  }

  useEffect(() => {
    void loadDocuments()
  }, [])

  // Uploads the file, then polls the indexing job every half second to drive the
  // progress bar, until the backend says it's complete or failed.
  const uploadFile = async (file: File) => {
    const conversationId = ensureConversation()
    setIsUploading(true)
    setIndexProgress(5)
    setIndexStatus('Starting upload...')

    const formData = new FormData()
    formData.append('file', file)

    try {
      const response = await apiFetch('/api/documents/upload', {
        method: 'POST',
        body: formData,
      })
      const result = await response.json()

      if (!response.ok) {
        addNotice(conversationId, `${file.name} could not be uploaded. ${result.error ?? ''}`.trim(), 'error')
        return
      }

      setFileName(file.name)
      setIndexProgress(10)

      if (!result.job_id) {
        setIndexStatus(result.message)
        return
      }

      const statusUrl = `/api/documents/status/${result.job_id}`

      while (true) {
        const statusResponse = await apiFetch(statusUrl)
        const status = await statusResponse.json()

        setIndexProgress(status.progress ?? 0)
        setIndexStatus(status.message ?? '')

        if (status.status === 'complete') {
          await loadDocuments()
          addNotice(
            conversationId,
            status.message?.includes('already')
              ? `${file.name} is already uploaded and indexed`
              : `${file.name} uploaded and indexed`,
          )
          // Leave the full progress bar up for a moment so people actually see it finish.
          await new Promise((resolve) => window.setTimeout(resolve, 900))
          break
        }

        if (status.status === 'error') {
          addNotice(conversationId, `${file.name} could not be indexed. ${status.message ?? ''}`.trim(), 'error')
          break
        }

        await new Promise((resolve) => window.setTimeout(resolve, 500))
      }
    } catch {
      addNotice(
        conversationId,
        `${file.name} could not be uploaded. ${API_UNREACHABLE}`,
        'error',
      )
    } finally {
      setIsUploading(false)
    }
  }

  const sendMessage = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()

    const text = question.trim()
    if (!text) return

    const isStartOfConversation = !messages.some((message) => message.role === 'user')
    const smallTalkReply = getSmallTalkReply(text, isStartOfConversation)

    const conversationId = ensureConversation()
    // Don't name the chat after a greeting. Wait for the first real question.
    addMessage(conversationId, { role: 'user', text }, { setsTitle: !smallTalkReply })
    setQuestion('')
    setFileName('') // hide the "just uploaded" chip once the conversation moves on

    if (smallTalkReply) {
      addAssistantText(conversationId, smallTalkReply)
      return
    }

    try {
      // conversation_id lets the Azure backend read earlier turns for follow-up questions.
      const params = new URLSearchParams({
        q: stripLeadingSmallTalk(text),
        conversation_id: conversationId,
      })
      const response = await apiFetch(`/api/documents/search?${params.toString()}`)
      const result = await response.json()

      if (!response.ok) {
        addAssistantText(conversationId, result.error)
        return
      }

      if (!result.results?.length) {
        addAssistantText(
          conversationId,
          result.message ??
            "I couldn't find an answer to that in your documents. Could you give a bit more detail or rephrase your question?",
        )
        return
      }

      // Turn the top 3 results into answer blocks (one per section, each with its own
      // citation). The joined plain text goes in the message's `text`, which is what
      // the Azure backend reads when it handles a follow-up question.
      const seenAnswers = new Set<string>()
      const citations: Citation[] = []
      const answerBlocks: AnswerBlock[] = []
      const answer = result.results
        .slice(0, 3)
        .map((match: {
          filename: string
          excerpt: string
          document_id: DocumentId
          chunk_id: number | string
          page_number: number
          section_number: string | null
          section_title: string | null
          part_title: string | null
          highlight: string | null
        }) => {
          // Keep the line breaks - each line is its own paragraph or numbered subsection.
          const cleanExcerpt = match.excerpt
            .replace(/\[|\]/g, '')
            .replace(/[^\S\n]+/g, ' ')
            .trim()
          // looks like "POL-009 | Travel expenses › 2. Mandatory policy requirements"
          const sectionLabel = [
            match.part_title,
            match.section_title
              ? `${match.section_number ? `${match.section_number}. ` : ''}${match.section_title}`
              : null,
          ].filter(Boolean).join(' › ') || undefined
          const answerLine = `From ${match.filename}: ${cleanExcerpt}`
          if (seenAnswers.has(answerLine)) return ''
          seenAnswers.add(answerLine)
          citations.push({
            filename: match.filename,
            documentId: match.document_id,
            chunkId: match.chunk_id,
            pageNumber: match.page_number,
          })
          answerBlocks.push({
            filename: match.filename,
            excerpt: cleanExcerpt,
            documentId: match.document_id,
            chunkId: match.chunk_id,
            pageNumber: match.page_number,
            sectionLabel,
            highlight: match.highlight,
          })
          return answerLine
        })
        .filter(Boolean)
        .join('\n\n')

      addMessage(conversationId, {
        role: 'assistant',
        text: answer,
        citations,
        answerBlocks,
        animate: true,
      })
    } catch {
      addAssistantText(
        conversationId,
        `Could not search the documents. ${API_UNREACHABLE}`,
      )
    }
  }

  return (
    <main className="app-shell">
      <header className="app-header">
        <div className="brand-mark" aria-hidden="true">DQ</div>
        <div className="header-title">
          <h1>Document QnA</h1>
          <p>Ask questions from your documents</p>
        </div>
        <button
          className="documents-button"
          type="button"
          ref={documentsButtonRef}
          aria-expanded={documentsOpen}
          onClick={() => setDocumentsOpen((current) => !current)}
        >
          Documents
        </button>
        {/* Sign-in only exists on the Azure backend with AUTH_ENABLED=true (see backend.ts).
            Otherwise there's no account to log in to, so we say so instead of
            showing a Login button that wouldn't do anything. */}
        {account ? (
          <div className="account">
            <span className="account-name" title={`Signed in as ${account.name}`}>
              {account.name}
            </span>
            <button
              className="login-button"
              type="button"
              onClick={() => void account.signOut()}
            >
              Sign out
            </button>
          </div>
        ) : (
          <span
            className="mode-badge"
            title={
              isAzure()
                ? 'Sign-in is turned off on this server (AUTH_ENABLED=false).'
                : 'Sign-in is only available in Azure mode (PLATFORM=azure). Locally there are no accounts, and everything stays on this computer.'
            }
          >
            {isAzure() ? 'Sign-in off' : 'Local mode · sign-in only in Azure mode'}
          </span>
        )}
      </header>

      <div className="app-body">
        <nav className="history-panel" aria-label="Chat history">
          <button className="new-chat-button" type="button" onClick={startNewChat}>
            + New chat
          </button>
          <div className="history-heading">Recent chats</div>
          {sortedConversations.length ? (
            <ul className="history-list">
              {sortedConversations.map((conversation) => (
                <li
                  className={`history-item${conversation.id === activeId ? ' active' : ''}`}
                  key={conversation.id}
                >
                  <button
                    className="history-open"
                    type="button"
                    aria-current={conversation.id === activeId ? 'page' : undefined}
                    title={conversation.title}
                    onClick={() => openConversation(conversation.id)}
                  >
                    <span className="history-title">{conversation.title}</span>
                    <span className="history-meta">{formatWhen(conversation.updatedAt)}</span>
                  </button>
                  <button
                    className="history-delete"
                    type="button"
                    aria-label={`Delete chat ${conversation.title}`}
                    title="Delete chat"
                    onClick={() => deleteConversation(conversation)}
                  >
                    ×
                  </button>
                </li>
              ))}
            </ul>
          ) : (
            <p className="history-empty">Your chats will appear here.</p>
          )}
          <p className="history-note">
            {isAzure() ? 'Saved to your account.' : 'Saved in this browser only.'}
          </p>
        </nav>

        <section className="chat-panel" aria-label="Document chat">
          <div className="toast-stack" aria-live="polite">
            {toasts.map((toast) => (
              <div
                className={`toast${toast.tone === 'error' ? ' toast-error' : ''}`}
                key={toast.id}
                role={toast.tone === 'error' ? 'alert' : 'status'}
              >
                {toast.text}
              </div>
            ))}
          </div>
          {documentsOpen && (
            <aside className="documents-panel" aria-label="Uploaded documents" ref={documentsPanelRef}>
              <div className="documents-heading">
                <strong>Uploaded documents</strong>
                <button
                  type="button"
                  aria-label="Close document list"
                  onClick={() => setDocumentsOpen(false)}
                >
                  x
                </button>
              </div>

              {documents.length ? (
                <div className="document-list">
                  {documents.map((document) => (
                    <div className="document-row" key={document.id}>
                      <div className="document-details">
                        <span className="document-name">{document.filename}</span>
                        <span className="document-meta">
                          {(document.size_bytes / 1024).toFixed(1)} KB
                        </span>
                      </div>
                      <button
                        className="delete-document"
                        type="button"
                        aria-label={`Delete ${document.filename}`}
                        onClick={async () => {
                          let errorText = ''
                          try {
                            const response = await apiFetch(
                              `/api/documents/${encodeURIComponent(String(document.id))}`,
                              { method: 'DELETE' },
                            )
                            if (!response.ok) {
                              const result = await response.json().catch(() => ({}))
                              errorText = response.status === 404
                                ? `${document.filename} was not found. The document list has been refreshed, please try again.`
                                : result.error ?? `Could not delete ${document.filename}.`
                            }
                          } catch {
                            errorText = `Could not connect to the document API. ${API_UNREACHABLE}`
                          }
                          await loadDocuments()
                          if (!errorText && isSameUploadedFile(fileName, document.filename)) {
                            setFileName('')
                          }
                          addNotice(
                            ensureConversation(),
                            errorText || `${document.filename} deleted`,
                            errorText ? 'error' : 'info',
                          )
                        }}
                      >
                        Delete
                      </button>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="empty-documents">No documents uploaded yet.</p>
              )}
            </aside>
          )}
          <div className="messages" aria-live="polite" ref={messagesRef}>
            {!messages.length && (
              <div className="message assistant">
                <TypedText key={activeId ?? 'new-chat'} text={GREETING} onProgress={followTyping} />
              </div>
            )}
            {messages.map((message) => message.role === 'notice' ? (
              <div
                className={`notice${message.tone === 'error' ? ' notice-error' : ''}`}
                key={message.id}
                role={message.tone === 'error' ? 'alert' : 'status'}
              >
                <span>{message.text}</span>
              </div>
            ) : (
              <div
                className={`message ${message.role}`}
                key={message.id}
              >
                {message.answerBlocks?.length ? (
                  <AnswerMessage
                    blocks={message.answerBlocks}
                    animate={Boolean(message.animate)}
                    onProgress={followTyping}
                    onDone={() => activeId && markTyped(activeId, message.id)}
                    onOpenDocument={(documentId, filename) => void openDocument(documentId, filename)}
                  />
                ) : message.role === 'assistant' ? (
                  <div>
                    <TypedText
                      text={message.text}
                      animate={Boolean(message.animate)}
                      onProgress={followTyping}
                      onDone={() => activeId && markTyped(activeId, message.id)}
                    />
                  </div>
                ) : (
                  <div>{message.text}</div>
                )}
                {!message.answerBlocks?.length && message.citations?.length ? (
                  <div className="citations" aria-label="Answer sources">
                    {message.citations.map((citation) => (
                      <button
                        className="citation-chip"
                        type="button"
                        key={`${citation.documentId}-${citation.chunkId}`}
                        title={`Open ${citation.filename} in its default app (page ${citation.pageNumber || 1})`}
                        onClick={() => void openDocument(citation.documentId, citation.filename)}
                      >
                        <span className="citation-file">{citation.filename}</span>
                        <span className="citation-page">- Page {citation.pageNumber || 1}</span>
                      </button>
                    ))}
                  </div>
                ) : null}
              </div>
            ))}
          </div>

          <form className="composer" onSubmit={sendMessage}>
            {isUploading && (
              <div className="index-progress" role="status" aria-live="polite">
                <div className="progress-heading">
                  <span>{indexStatus}</span>
                  <strong>{indexProgress}%</strong>
                </div>
                <div
                  className="progress-track"
                  role="progressbar"
                  aria-valuemin={0}
                  aria-valuemax={100}
                  aria-valuenow={indexProgress}
                >
                  <div
                    className="progress-fill"
                    style={{ width: `${indexProgress}%` }}
                  />
                </div>
              </div>
            )}
            {fileName && (
              <div className="file-chip">
                <span>{fileName}</span>
                <button
                  type="button"
                  aria-label="Remove attached file"
                  onClick={() => setFileName('')}
                >
                  x
                </button>
              </div>
            )}

            <div className="composer-row">
              <label className="attach-button" title="Attach document">
                <input
                  type="file"
                  accept=".pdf,.docx,.txt,.md"
                  onChange={(event) => {
                    const file = event.target.files?.[0]
                    if (file) void uploadFile(file)
                    event.target.value = ''
                  }}
                />
                {isUploading ? 'Uploading...' : 'Attach file'}
              </label>

              <input
                className="question-input"
                type="text"
                value={question}
                onChange={(event) => setQuestion(event.target.value)}
                placeholder="Ask a question about your document..."
                aria-label="Question"
              />

              <button className="send-button" type="submit">
                Send
              </button>
            </div>
          </form>
        </section>
      </div>
    </main>
  )
}

export default ChatPage
