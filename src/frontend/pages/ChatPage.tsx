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
  type Message,
} from '../chatHistory'
import { getSmallTalkReply, stripLeadingSmallTalk } from '../smallTalk'
import { API_UNREACHABLE, apiUrl } from '../config'
import './ChatPage.css'

const WORD_DELAY_MS = 25
// Keep in sync with the .toast animation length in ChatPage.css.
const TOAST_DURATION_MS = 3200
const GREETING = 'Hey there! How are you doing today? I am your document assistant. Upload a document and ask me a question.'
const NO_MESSAGES: Message[] = []

// The backend stores uploads under a sanitised name ("My Policy.pdf" ->
// "My_Policy.pdf"), so compare both forms. Mirrors sanitize_filename in app.py.
const isSameUploadedFile = (uploadedName: string, storedName: string) => {
  if (!uploadedName) return false
  const sanitized = uploadedName.replace(/[^A-Za-z0-9._-]/g, '_').replace(/^\.+|\.+$/g, '')
  return uploadedName === storedName || sanitized === storedName
}

const prefersReducedMotion = () =>
  typeof window !== 'undefined' &&
  window.matchMedia?.('(prefers-reduced-motion: reduce)').matches

// Reveals text one word at a time. Screen readers get the full text at once.
// With animate=false (e.g. messages restored from history) the text shows instantly.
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
      // Each step reveals one word plus the whitespace that follows it.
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

  // Render the text once only, so copying an answer doesn't duplicate it.
  return <>{tokens.slice(0, visible).join('')}</>

}

// "found in 1 document" / "found in 2 sections of 1 document" / "found in 2 documents".
// Count distinct files, not answer blocks (several blocks can share one file).
function describeSources(blocks: AnswerBlock[]) {
  const documentCount = new Set(blocks.map((block) => block.filename)).size
  const documents = `${documentCount} ${documentCount === 1 ? 'document' : 'documents'}`
  if (blocks.length === documentCount) return `Relevant information found in ${documents}.`
  return `Relevant information found in ${blocks.length} sections ${documentCount === 1 ? 'of' : 'across'} ${documents}.`
}

// Types each answer block in turn; a block's citation appears once it finishes.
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
  onOpenDocument: (documentId: number, filename: string) => void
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
  const [conversations, setConversations] = useState<Conversation[]>(loadConversations)
  const [activeId, setActiveId] = useState<string | null>(() =>
    loadActiveConversationId(loadConversations()),
  )
  const [question, setQuestion] = useState('')
  const [fileName, setFileName] = useState('')
  const [isUploading, setIsUploading] = useState(false)
  const [indexProgress, setIndexProgress] = useState(0)
  const [indexStatus, setIndexStatus] = useState('')
  const [isLoggedIn, setIsLoggedIn] = useState(false)
  const [documentsOpen, setDocumentsOpen] = useState(false)
  const [toasts, setToasts] = useState<Array<{ id: number; text: string; tone: 'info' | 'error' }>>([])
  const [documents, setDocuments] = useState<Array<{
    id: number
    filename: string
    size_bytes: number
    uploaded_at: string
  }>>([])

  const messagesRef = useRef<HTMLDivElement>(null)
  const documentsPanelRef = useRef<HTMLElement>(null)
  const documentsButtonRef = useRef<HTMLButtonElement>(null)

  const activeConversation = conversations.find((conversation) => conversation.id === activeId)
  const messages = activeConversation?.messages ?? NO_MESSAGES
  const sortedConversations = useMemo(
    () => [...conversations].sort((a, b) => b.updatedAt - a.updatedAt),
    [conversations],
  )

  // ---- Chat history (browser localStorage) ----------------------------------

  useEffect(() => {
    saveConversations(conversations)
  }, [conversations])

  useEffect(() => {
    saveActiveConversationId(activeId)
  }, [activeId])

  // Keep several open tabs in sync instead of overwriting each other's chats.
  useEffect(() => {
    const handleStorage = (event: StorageEvent) => {
      if (isConversationsStorageEvent(event)) setConversations(loadConversations())
    }
    window.addEventListener('storage', handleStorage)
    return () => window.removeEventListener('storage', handleStorage)
  }, [])

  // Returns the open conversation's id, or starts a new one. The conversation
  // itself is created by addMessage when its first message arrives.
  const ensureConversation = () => {
    if (activeId) return activeId
    const id = newConversationId()
    setActiveId(id)
    return id
  }

  // Messages are added to the conversation they belong to, so an answer that
  // arrives after switching chats still lands in the right place.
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

  // Popup that fades in, stays briefly, and fades out (see .toast in the CSS).
  const showToast = (text: string, tone: 'info' | 'error') => {
    const id = nextMessageId()
    setToasts((current) => [...current, { id, text, tone }])
    window.setTimeout(() => {
      setToasts((current) => current.filter((toast) => toast.id !== id))
    }, TOAST_DURATION_MS)
  }

  // System events (uploads, deletions): a fading popup now, plus a small centred
  // line in the chat so the event stays in the history.
  const addNotice = (conversationId: string, text: string, tone: 'info' | 'error' = 'info') => {
    addMessage(conversationId, { role: 'notice', text, tone })
    showToast(text, tone)
  }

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

  // Ask the local backend to open the file in the system's default app. Errors,
  // e.g. a document deleted since this answer was saved, appear in the chat.
  const openDocument = async (documentId: number, filename: string) => {
    let errorText = ''
    try {
      const params = new URLSearchParams({ filename })
      const response = await fetch(
        apiUrl(`/api/documents/${documentId}/open?${params.toString()}`),
        { method: 'POST' },
      )
      if (!response.ok) {
        const result = await response.json().catch(() => ({}))
        errorText = result.error ?? `Could not open ${filename}.`
      }
    } catch {
      errorText = `Could not connect to the document API. ${API_UNREACHABLE}`
    }
    if (errorText) addNotice(ensureConversation(), errorText, 'error')
  }

  // The "just uploaded" chip belongs to the chat it was uploaded in.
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

  // ---- Documents panel ------------------------------------------------------

  // Close the documents panel on a click outside it or on Escape. The toggle
  // button is excluded so its own click handler can open/close the panel.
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

  // ---- Scrolling ------------------------------------------------------------

  // Follow the conversation: jump to the bottom for new messages, and keep up
  // with typing unless the user has scrolled up to read something.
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

  // ---- Documents API --------------------------------------------------------

  const loadDocuments = async () => {
    try {
      const response = await fetch(apiUrl('/api/documents'))
      const result = await response.json()
      if (response.ok) setDocuments(result.documents)
    } catch {
      setDocuments([])
    }
  }

  useEffect(() => {
    void loadDocuments()
  }, [])

  const uploadFile = async (file: File) => {
    const conversationId = ensureConversation()
    setIsUploading(true)
    setIndexProgress(5)
    setIndexStatus('Starting upload...')

    const formData = new FormData()
    formData.append('file', file)

    try {
      const response = await fetch(apiUrl('/api/documents/upload'), {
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

      const statusUrl = apiUrl(`/api/documents/status/${result.job_id}`)

      while (true) {
        const statusResponse = await fetch(statusUrl)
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
    // Greetings don't name the chat; its first real question does.
    addMessage(conversationId, { role: 'user', text }, { setsTitle: !smallTalkReply })
    setQuestion('')
    setFileName('') // the "just uploaded" chip goes once the conversation moves on

    if (smallTalkReply) {
      addAssistantText(conversationId, smallTalkReply)
      return
    }

    try {
      const params = new URLSearchParams({ q: stripLeadingSmallTalk(text) })
      const response = await fetch(
        apiUrl(`/api/documents/search?${params.toString()}`),
      )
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

      const seenAnswers = new Set<string>()
      const citations: Citation[] = []
      const answerBlocks: AnswerBlock[] = []
      const answer = result.results
        .slice(0, 3)
        .map((match: {
          filename: string
          excerpt: string
          document_id: number
          chunk_id: number
          page_number: number
          section_number: string | null
          section_title: string | null
          part_title: string | null
          highlight: string | null
        }) => {
          // Keep line breaks: each line is a paragraph or numbered subsection.
          const cleanExcerpt = match.excerpt
            .replace(/\[|\]/g, '')
            .replace(/[^\S\n]+/g, ' ')
            .trim()
          // e.g. "POL-009 | Travel expenses › 2. Mandatory policy requirements"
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
        <button
          className="login-button"
          type="button"
          onClick={() => setIsLoggedIn((current) => !current)}
        >
          {isLoggedIn ? 'Logout' : 'Login'}
        </button>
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
          <p className="history-note">Saved in this browser only.</p>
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
                            const response = await fetch(
                              apiUrl(`/api/documents/${document.id}`),
                              { method: 'DELETE' },
                            )
                            if (!response.ok) {
                              const result = await response.json().catch(() => ({}))
                              errorText = response.status === 404
                                ? `${document.filename} was not found. The document list has been refreshed — please try again.`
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
