/** Fetch wrapper: always send the session cookie; 401 → login. */

const API_BASE = import.meta.env.VITE_API_BASE ?? "/api";

export function apiUrl(path: string): string {
  if (path.startsWith("http")) return path;
  const p = path.startsWith("/") ? path : `/${path}`;
  return `${API_BASE}${p}`;
}

export function login(): void {
  window.location.href = apiUrl("/auth/login");
}

export function logout(): void {
  const form = document.createElement("form");
  form.method = "POST";
  form.action = apiUrl("/auth/logout");
  document.body.appendChild(form);
  form.submit();
}

export async function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers);
  const res = await fetch(apiUrl(path), {
    ...init,
    headers,
    credentials: "include",
  });
  if (res.status === 401) {
    login();
    throw new Error("unauthorized");
  }
  return res;
}
