import { useEffect, useState } from 'react'
import { initBackend } from './frontend/backend'
import ChatPage from './frontend/pages/ChatPage'

// Asks the backend which mode it runs in (and signs in with Entra ID when the
// Azure backend requires it) before showing the chat.
function App() {
  const [ready, setReady] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    initBackend()
      .then(() => setReady(true))
      .catch((reason: unknown) => setError(reason instanceof Error ? reason.message : String(reason)))
  }, [])

  if (error) return <p className="app-status" role="alert">Could not sign in: {error}</p>
  if (!ready) return <p className="app-status">Loading…</p>
  return <ChatPage />
}

export default App
