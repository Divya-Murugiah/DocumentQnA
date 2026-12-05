// Talks to whichever backend is running. GET /api/config says which one:
//   local - no sign-in, chat history in localStorage, documents open on this computer
//   azure - optional Entra ID sign-in (MSAL), chat history in Cosmos DB, documents
//           open from a short-lived Blob Storage link
// The backend owns all of these settings, so the frontend needs only VITE_API_URL.
import { apiUrl } from './config'

export type BackendConfig = {
  platform: 'local' | 'azure'
  auth: { enabled: boolean; tenantId?: string; clientId?: string; scope?: string }
}

export type SignedInUser = { name: string; signOut: () => Promise<void> }

let config: BackendConfig = { platform: 'local', auth: { enabled: false } }
let getToken: (() => Promise<string>) | null = null
let user: SignedInUser | null = null
let initPromise: Promise<void> | null = null

export const isAzure = () => config.platform === 'azure'
export const signedInUser = () => user

// Runs once (React StrictMode calls effects twice). Resolves when the app can
// make API calls; with sign-in on and no session, it redirects to Microsoft sign-in.
export const initBackend = () => (initPromise ??= loadConfigAndSignIn())

async function loadConfigAndSignIn() {
  try {
    const response = await fetch(apiUrl('/api/config'))
    if (response.ok) config = await response.json()
  } catch {
    // Backend not reachable: keep the local defaults. Each request reports the problem.
  }
  if (config.auth.enabled) await signIn(config.auth)
}

async function signIn(auth: BackendConfig['auth']) {
  // Loaded only when sign-in is on, so local mode never downloads MSAL.
  const { PublicClientApplication, InteractionRequiredAuthError } = await import('@azure/msal-browser')
  const scopes = [auth.scope ?? '']
  const msal = new PublicClientApplication({
    auth: {
      clientId: auth.clientId ?? '',
      authority: `https://login.microsoftonline.com/${auth.tenantId}`,
      redirectUri: window.location.origin,
    },
    cache: { cacheLocation: 'sessionStorage' },
  })
  await msal.initialize()

  const redirectResult = await msal.handleRedirectPromise()
  const account = redirectResult?.account ?? msal.getActiveAccount() ?? msal.getAllAccounts()[0]
  if (!account) {
    await msal.loginRedirect({ scopes })
    // The page is navigating to the sign-in screen; never resolve.
    return new Promise<never>(() => {})
  }
  msal.setActiveAccount(account)

  getToken = async () => {
    try {
      return (await msal.acquireTokenSilent({ scopes, account })).accessToken
    } catch (error) {
      if (error instanceof InteractionRequiredAuthError) {
        await msal.acquireTokenRedirect({ scopes, account })
      }
      throw error
    }
  }
  user = {
    name: account.name || account.username,
    signOut: () => msal.logoutRedirect({ account, postLogoutRedirectUri: window.location.origin }),
  }
}

// fetch() for API paths; adds the sign-in token when sign-in is on.
export async function apiFetch(path: string, init: RequestInit = {}) {
  const headers = new Headers(init.headers)
  if (getToken) headers.set('Authorization', `Bearer ${await getToken()}`)
  return fetch(apiUrl(path), { ...init, headers })
}
