// Where the FastAPI backend lives. Set VITE_API_URL in the .env at the project root
// (there's an example in .env.example). If it's not set, we use the local dev server.
export const API_BASE_URL = (import.meta.env.VITE_API_URL || 'http://localhost:8000').replace(/\/+$/, '')

export const apiUrl = (path: string) => `${API_BASE_URL}${path}`

export const API_UNREACHABLE = `Make sure the FastAPI server is running at ${API_BASE_URL}.`
