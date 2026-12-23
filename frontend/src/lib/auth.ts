import { apiUrl, login, logout } from "./http";

export interface Me {
  sub: string;
  name: string;
  email: string | null;
  roles: string[];
  departments: string[];
}

export { login, logout };

export async function getMe(): Promise<Me | null> {
  const res = await fetch(apiUrl("/auth/me"), { credentials: "include" });
  if (res.status === 401) return null;
  if (!res.ok) throw new Error(`auth/me ${res.status}: ${await res.text()}`);
  return res.json() as Promise<Me>;
}
