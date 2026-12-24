export type FieldIssue = { field: string; type: string };

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
    public requestId?: string,
    public retryAfter?: number,
    public details?: FieldIssue[],
  ) {
    super(message);
    this.name = "ApiError";
  }
}

let csrfToken: string | null = null;

export function setCsrfToken(token: string | null): void {
  csrfToken = token;
}

async function toError(res: Response): Promise<ApiError> {
  let body: { error?: { code?: string; message?: string; details?: FieldIssue[] }; request_id?: string } | null = null;
  try {
    body = await res.json();
  } catch {
    body = null;
  }
  const retry = Number(res.headers.get("retry-after"));
  return new ApiError(
    res.status,
    body?.error?.code ?? "unknown_error",
    body?.error?.message ?? `Request failed (${res.status})`,
    body?.request_id,
    Number.isFinite(retry) && retry > 0 ? retry : undefined,
    body?.error?.details,
  );
}

/** Replace the CSRF token for the current session (the previous one stops working). */
export async function refreshCsrf(): Promise<void> {
  const res = await fetch("/admin/auth/csrf", {
    method: "POST",
    credentials: "same-origin",
    headers: { Accept: "application/json" },
  });
  if (!res.ok) throw await toError(res);
  csrfToken = ((await res.json()) as { csrf_token: string }).csrf_token;
}

type Options = { method?: string; body?: unknown; csrf?: boolean };

export async function api<T>(path: string, options: Options = {}): Promise<T> {
  const method = options.method ?? "GET";
  const unsafe = method !== "GET" && method !== "HEAD";
  const needsCsrf = unsafe && options.csrf !== false;

  async function attempt(): Promise<Response> {
    const headers: Record<string, string> = { Accept: "application/json" };
    if (options.body !== undefined) headers["Content-Type"] = "application/json";
    if (needsCsrf) {
      if (!csrfToken) await refreshCsrf();
      if (csrfToken) headers["X-CSRF-Token"] = csrfToken;
    }
    return fetch(path, {
      method,
      headers,
      credentials: "same-origin",
      body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
    });
  }

  let res = await attempt();
  if (needsCsrf && res.status === 403) {
    const peek = (await res.clone().json().catch(() => null)) as { error?: { code?: string } } | null;
    if (peek?.error?.code === "csrf_failed") {
      await refreshCsrf(); // another tab may have rotated the token; retry exactly once
      res = await attempt();
    }
  }
  if (!res.ok) throw await toError(res);
  return (res.status === 204 ? undefined : await res.json()) as T;
}

export type Me = {
  user: { id: string; email: string };
  workspace_id: string;
  workspace: { id: string; name: string; is_demo: boolean };
  role: "owner" | "admin" | "viewer";
};

export async function login(email: string, password: string): Promise<{ csrf_token: string }> {
  const data = await api<{ csrf_token: string }>("/admin/auth/login", {
    method: "POST",
    body: { email, password },
    csrf: false,
  });
  csrfToken = data.csrf_token;
  return data;
}

export async function loginWithGoogle(credential: string): Promise<{ csrf_token: string }> {
  const data = await api<{ csrf_token: string }>("/admin/auth/google", {
    method: "POST",
    body: { credential },
    csrf: false,
  });
  csrfToken = data.csrf_token;
  return data;
}

export async function register(
  email: string,
  password: string,
  workspace_name: string,
): Promise<{ csrf_token: string }> {
  const data = await api<{ csrf_token: string }>("/admin/auth/register", {
    method: "POST",
    body: { email, password, workspace_name },
    csrf: false,
  });
  csrfToken = data.csrf_token;
  return data;
}

export async function logout(): Promise<void> {
  try {
    await api("/admin/auth/logout", { method: "POST" });
  } finally {
    csrfToken = null;
  }
}

/** Human-readable message for any thrown value; never exposes internals. */
export function describeError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 429 && error.retryAfter) return `${error.message} Retry in ${error.retryAfter}s.`;
    if (error.details?.length) return `${error.message} Check: ${error.details.map((d) => d.field || "request").join(", ")}.`;
    return error.message;
  }
  return "Something went wrong. Check your connection and try again.";
}
