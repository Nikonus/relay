import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import LoginPage from "@/app/login/page";
import KeysPage from "@/app/(app)/keys/page";
import { SessionContext } from "@/lib/session";
import { setCsrfToken } from "@/lib/api";
import type { Me } from "@/lib/api";

const replace = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace }), usePathname: () => "/", useParams: () => ({}) }));
vi.mock("next/link", () => ({ default: ({ href, children }: { href: string; children: React.ReactNode }) => <a href={href}>{children}</a> }));

const json = (body: unknown, init: ResponseInit = {}) => new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" }, ...init });
let fetchMock: ReturnType<typeof vi.fn>;
beforeEach(() => {
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  replace.mockClear();
  setCsrfToken("tok");
});
afterEach(() => vi.unstubAllGlobals());

describe("login page", () => {
  it("signs in and navigates to the overview", async () => {
    fetchMock.mockResolvedValueOnce(json({ csrf_token: "t" }));
    render(<LoginPage />);
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "a@b.co" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "pw" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await waitFor(() => expect(replace).toHaveBeenCalledWith("/"));
    const body = JSON.parse((fetchMock.mock.calls[0][1] as RequestInit).body as string);
    expect(body).toEqual({ email: "a@b.co", password: "pw" });
  });
  it("shows one generic message for bad credentials and stays on the page", async () => {
    fetchMock.mockResolvedValueOnce(json({ error: { code: "invalid_credentials", message: "Invalid email or password." } }, { status: 401 }));
    render(<LoginPage />);
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "a@b.co" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "bad" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Invalid email or password.");
    expect(replace).not.toHaveBeenCalled();
  });
  it("tells the user to wait when rate limited", async () => {
    fetchMock.mockResolvedValueOnce(json({ error: { code: "login_rate_limited", message: "Too many login attempts. Try again later." } }, { status: 429, headers: { "retry-after": "30" } }));
    render(<LoginPage />);
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "a@b.co" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "x" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Retry in 30s");
  });
});

const me = (role: Me["role"]): Me => ({ user: { id: "u", email: "a@b.co" }, workspace_id: "w", workspace: { id: "w", name: "W", is_demo: false }, role });
const key = { id: "key_1", name: "ci", prefix: "abcd1234", scopes: ["chat:completions"], status: "active", created_at: "2026-12-01T00:00:00Z", expires_at: null, last_used_at: null, allowed_aliases: null, max_concurrency: null, rate_limit: null, token_limits: { max_input_tokens: null, max_output_tokens: null }, budget: null };

describe("API keys page", () => {
  it("lists keys with only the prefix, and shows the secret once after creation", async () => {
    fetchMock
      .mockResolvedValueOnce(json({ data: [key] }))
      .mockResolvedValueOnce(json({ ...key, id: "key_2", name: "new", prefix: "ffff0000", plaintext: "rl_ffff0000_" + "a".repeat(48) }, { status: 201 }))
      .mockResolvedValueOnce(json({ data: [key] }));
    render(<SessionContext.Provider value={me("admin")}><KeysPage /></SessionContext.Provider>);
    expect(await screen.findByText("rl_abcd1234_…")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "new" } });
    fireEvent.click(screen.getByRole("button", { name: "Create key" }));
    expect(await screen.findByTestId("secret")).toHaveTextContent("rl_ffff0000_");
    fireEvent.click(screen.getByRole("button", { name: "I have stored it" }));
    await waitFor(() => expect(screen.queryByTestId("secret")).not.toBeInTheDocument());
    const created = JSON.parse((fetchMock.mock.calls[1][1] as RequestInit).body as string);
    expect(created).toEqual({ name: "new", scopes: ["chat:completions", "models:read"] });
  });
  it("hides create and revoke controls from viewers", async () => {
    fetchMock.mockResolvedValueOnce(json({ data: [key] }));
    render(<SessionContext.Provider value={me("viewer")}><KeysPage /></SessionContext.Provider>);
    expect(await screen.findByText("rl_abcd1234_…")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Create key" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Revoke" })).not.toBeInTheDocument();
    expect(screen.getByText(/read-only/)).toBeInTheDocument();
  });
  it("requires a second click to revoke", async () => {
    fetchMock.mockResolvedValueOnce(json({ data: [key] })).mockResolvedValueOnce(json({ id: "key_1", status: "revoked" })).mockResolvedValueOnce(json({ data: [{ ...key, status: "revoked" }] }));
    render(<SessionContext.Provider value={me("admin")}><KeysPage /></SessionContext.Provider>);
    fireEvent.click(await screen.findByRole("button", { name: "Revoke" }));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Confirm revoke" }));
    await waitFor(() => expect(fetchMock.mock.calls[1][0]).toBe("/admin/api-keys/key_1/revoke"));
  });
  it("shows an empty state and an error state", async () => {
    fetchMock.mockResolvedValueOnce(json({ data: [] }));
    const { unmount } = render(<SessionContext.Provider value={me("admin")}><KeysPage /></SessionContext.Provider>);
    expect(await screen.findByText("No API keys yet")).toBeInTheDocument();
    unmount();
    fetchMock.mockResolvedValueOnce(json({ error: { code: "service_unavailable", message: "The service is temporarily unavailable." } }, { status: 503 }));
    render(<SessionContext.Provider value={me("admin")}><KeysPage /></SessionContext.Provider>);
    expect(await screen.findByText("Could not load this data")).toBeInTheDocument();
  });
});
