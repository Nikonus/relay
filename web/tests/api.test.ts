import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, api, describeError, login, logout, setCsrfToken } from "@/lib/api";

function json(body: unknown, init: ResponseInit = {}): Response {
  return new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" }, ...init });
}
const err = (status: number, code: string, extra: Record<string, unknown> = {}, headers: Record<string, string> = {}) =>
  json({ error: { code, message: `msg ${code}`, ...extra }, request_id: "req_1" }, { status, headers });

let fetchMock: ReturnType<typeof vi.fn>;
beforeEach(() => {
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  setCsrfToken(null);
});
afterEach(() => vi.unstubAllGlobals());

describe("api client", () => {
  it("sends GET without a CSRF token and parses JSON", async () => {
    fetchMock.mockResolvedValueOnce(json({ ok: true }));
    expect(await api<{ ok: boolean }>("/admin/me")).toEqual({ ok: true });
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect((init.headers as Record<string, string>)["X-CSRF-Token"]).toBeUndefined();
    expect(init.credentials).toBe("same-origin");
  });

  it("fetches a CSRF token before the first mutation and sends it", async () => {
    fetchMock
      .mockResolvedValueOnce(json({ csrf_token: "tok1" })) // POST /admin/auth/csrf
      .mockResolvedValueOnce(json({ id: "k" }));
    await api("/admin/api-keys", { method: "POST", body: { name: "x" } });
    expect(fetchMock.mock.calls[0][0]).toBe("/admin/auth/csrf");
    const init = fetchMock.mock.calls[1][1] as RequestInit;
    expect((init.headers as Record<string, string>)["X-CSRF-Token"]).toBe("tok1");
    expect(init.body).toBe(JSON.stringify({ name: "x" }));
  });

  it("refreshes the token and retries exactly once on csrf_failed", async () => {
    setCsrfToken("stale");
    fetchMock
      .mockResolvedValueOnce(err(403, "csrf_failed"))
      .mockResolvedValueOnce(json({ csrf_token: "fresh" }))
      .mockResolvedValueOnce(json({ done: 1 }));
    expect(await api("/admin/x", { method: "POST" })).toEqual({ done: 1 });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(((fetchMock.mock.calls[2][1] as RequestInit).headers as Record<string, string>)["X-CSRF-Token"]).toBe("fresh");
  });

  it("does not retry forever when csrf keeps failing", async () => {
    setCsrfToken("stale");
    fetchMock
      .mockResolvedValueOnce(err(403, "csrf_failed"))
      .mockResolvedValueOnce(json({ csrf_token: "fresh" }))
      .mockResolvedValueOnce(err(403, "csrf_failed"));
    await expect(api("/admin/x", { method: "POST" })).rejects.toMatchObject({ code: "csrf_failed" });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("does not retry other 403 errors", async () => {
    setCsrfToken("t");
    fetchMock.mockResolvedValueOnce(err(403, "forbidden"));
    await expect(api("/admin/x", { method: "POST" })).rejects.toMatchObject({ status: 403, code: "forbidden" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("maps error bodies, request ids, retry-after and field details", async () => {
    fetchMock.mockResolvedValueOnce(err(429, "rate_limit_exceeded", { details: [{ field: "x", type: "t" }] }, { "retry-after": "7" }));
    const e = (await api("/admin/x").catch((x: unknown) => x)) as ApiError;
    expect(e).toBeInstanceOf(ApiError);
    expect([e.status, e.code, e.requestId, e.retryAfter]).toEqual([429, "rate_limit_exceeded", "req_1", 7]);
    expect(describeError(e)).toContain("Retry in 7s");
  });

  it("survives non-JSON error bodies", async () => {
    fetchMock.mockResolvedValueOnce(new Response("<html>bad gateway</html>", { status: 502 }));
    const e = (await api("/admin/x").catch((x: unknown) => x)) as ApiError;
    expect([e.status, e.code]).toEqual([502, "unknown_error"]);
    expect(describeError(e)).not.toContain("<html>");
  });

  it("login stores the token without needing one, and logout clears it", async () => {
    fetchMock.mockResolvedValueOnce(json({ csrf_token: "t-login" })).mockResolvedValueOnce(json({ status: "logged_out" }));
    await login("a@b.co", "pw");
    expect(fetchMock).toHaveBeenCalledTimes(1); // no CSRF bootstrap call before login
    await logout();
    expect(((fetchMock.mock.calls[1][1] as RequestInit).headers as Record<string, string>)["X-CSRF-Token"]).toBe("t-login");
    fetchMock.mockResolvedValueOnce(json({ csrf_token: "t2" })).mockResolvedValueOnce(json({}));
    await api("/admin/y", { method: "POST" });
    expect(fetchMock.mock.calls[2][0]).toBe("/admin/auth/csrf"); // token was cleared by logout
  });

  it("describeError never leaks internals for unknown errors", () => {
    expect(describeError(new TypeError("Cannot read x of undefined"))).toBe("Something went wrong. Check your connection and try again.");
  });
});
