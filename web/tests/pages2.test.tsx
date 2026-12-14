import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import OverviewPage from "@/app/(app)/page";
import ProvidersPage from "@/app/(app)/providers/page";
import RoutingPage from "@/app/(app)/routing/page";
import PlaygroundPage from "@/app/(app)/playground/page";
import RequestsPage from "@/app/(app)/requests/page";
import RequestDetailPage from "@/app/(app)/requests/[id]/page";
import SettingsPage from "@/app/(app)/settings/page";
import AuditPage from "@/app/(app)/audit/page";
import { SessionContext } from "@/lib/session";
import { setCsrfToken } from "@/lib/api";
import type { Me } from "@/lib/api";

vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: vi.fn() }), usePathname: () => "/", useParams: () => ({ id: "req_1" }) }));
vi.mock("next/link", () => ({ default: ({ href, children }: { href: string; children: React.ReactNode }) => <a href={href}>{children}</a> }));

type Handler = (url: string, init: RequestInit) => Response | Promise<Response>;
const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });
const apiError = (status: number, code: string, message: string, headers: Record<string, string> = {}) => json({ error: { code, message } }, status, headers);

let calls: { url: string; method: string; body?: unknown }[];
function mockApi(routes: Record<string, Handler | unknown>) {
  calls = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit = {}) => {
      const method = init.method ?? "GET";
      calls.push({ url, method, body: init.body ? JSON.parse(init.body as string) : undefined });
      const key = Object.keys(routes).find((k) => (k.includes(" ") ? `${method} ${url}`.startsWith(k) : method === "GET" && url.startsWith(k)));
      if (!key) return apiError(404, "not_found", "Not found.");
      const h = routes[key];
      return typeof h === "function" ? (h as Handler)(url, init) : json(h);
    }),
  );
}
beforeEach(() => setCsrfToken("tok"));
afterEach(() => vi.unstubAllGlobals());

const me = (role: Me["role"]): Me => ({ user: { id: "u1", email: "me@a.co" }, workspace_id: "w", workspace: { id: "w", name: "W", is_demo: false }, role });
const as = (role: Me["role"], ui: React.ReactElement) => render(<SessionContext.Provider value={me(role)}>{ui}</SessionContext.Provider>);

const overview = {
  totals: { requests: 200, successes: 170, errors: 10, rejected: 20, success_rate: 0.85, error_rate: 0.05, fallbacks: 12, fallback_rate: 0.06, unpriced_requests: 7, input_tokens: 1000, output_tokens: 500, cost_micros: 2500 },
  latency_ms: { avg: 80, p50: 60, p95: 200, p99: 400 }, gateway_overhead_ms: { avg: 3, p95: 9 },
  errors_by_code: [{ code: "unavailable", count: 10 }], attempt_failures_by_class: { timeout: 4 },
  providers: [{ id: "prv_1", name: "main", provider: "groq", status: "active", health: "healthy", circuit: "closed" }],
  definitions: { requests: "Gateway requests recorded in the range." },
};

describe("overview", () => {
  it("shows reliability, latency and an honestly labelled cost estimate", async () => {
    mockApi({ "/admin/overview": overview, "/admin/usage": { data: [{ bucket: "2026-12-01T00:00:00Z", requests: 10, successes: 8, errors: 1, rejected: 1 }] } });
    as("viewer", <OverviewPage />);
    expect(await screen.findByText("85.0%")).toBeInTheDocument();
    expect(screen.getByText("Estimated cost")).toBeInTheDocument();
    expect(screen.getByText(/Estimate\. 7 requests have no catalog price/)).toBeInTheDocument();
    expect(screen.getByText("$0.002500")).toBeInTheDocument();
    expect(screen.getByText("main")).toBeInTheDocument();
    expect(screen.getByText("healthy")).toBeInTheDocument();
    expect(screen.getByText("unavailable")).toBeInTheDocument();
    expect(await screen.findByRole("img", { name: /Requests over time/ })).toBeInTheDocument();
    expect(screen.getByText("Metric definitions")).toBeInTheDocument();
  });
  it("shows a loading skeleton first and an error state with retry", async () => {
    mockApi({ "/admin/overview": () => apiError(503, "service_unavailable", "The service is temporarily unavailable."), "/admin/usage": { data: [] } });
    as("viewer", <OverviewPage />);
    expect(screen.getAllByLabelText("Loading metrics").length).toBeGreaterThan(0);
    expect(await screen.findByText("Could not load this data")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });
  it("shows empty provider and chart states instead of blank panels", async () => {
    const empty = { ...overview, totals: { ...overview.totals, requests: 0, success_rate: null, error_rate: null, fallback_rate: null }, providers: [], errors_by_code: [], attempt_failures_by_class: {} };
    mockApi({ "/admin/overview": empty, "/admin/usage": { data: [] } });
    as("viewer", <OverviewPage />);
    expect(await screen.findByText(/No providers configured/)).toBeInTheDocument();
    expect(screen.getByText("No failures in this range.")).toBeInTheDocument();
    expect(await screen.findByText(/No requests in this range/)).toBeInTheDocument();
  });
});

const provider = { id: "prv_1", name: "main", provider: "groq", status: "active", secret_ref: "RELAY_PROVIDER_SECRET_GROQ", secret_configured: false, allowed_models: ["m1"], created_at: "2026-12-01T00:00:00Z", health: "unavailable", reason: "secret_not_provisioned" };

describe("providers", () => {
  it("adds a provider with an API key and reports configured credential state", async () => {
    mockApi({ "/admin/providers": { data: [provider] }, "POST /admin/providers": () => json({ id: "prv_2" }, 201) });
    as("admin", <ProvidersPage />);
    expect(await screen.findByText("Missing")).toBeInTheDocument();
    expect(screen.getByText("secret not provisioned")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "second" } });
    fireEvent.change(screen.getByLabelText("Allowed models"), { target: { value: "m1, m2" } });
    fireEvent.change(screen.getByLabelText("Provider API key"), { target: { value: "sk-test-provider" } });
    fireEvent.click(screen.getByRole("button", { name: "Add provider" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.url === "/admin/providers")).toBe(true));
    expect(calls.find((c) => c.method === "POST" && c.url === "/admin/providers")?.body).toEqual({ name: "second", provider: "groq", api_key: "sk-test-provider", allowed_models: ["m1", "m2"] });
  });
  it("tests provider health and rotates a stored API key", async () => {
    mockApi({
      "/admin/providers": { data: [provider] },
      "POST /admin/providers/prv_1/test": () => json({ health: "healthy" }),
      "PUT /admin/providers/prv_1/credential": () => json({ id: "prv_1" }),
    });
    as("admin", <ProvidersPage />);
    await screen.findByText("main");
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    expect(await screen.findByText("Last test: healthy")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Replacement API key for main"), { target: { value: "sk-new-secret" } });
    fireEvent.click(screen.getByRole("button", { name: "Replace key" }));
    await waitFor(() => expect(calls.some((c) => c.method === "PUT" && c.url === "/admin/providers/prv_1/credential")).toBe(true));
    expect(calls.find((c) => c.method === "PUT" && c.url === "/admin/providers/prv_1/credential")?.body).toEqual({ api_key: "sk-new-secret" });
  });
  it("hides the secret field for the mock provider and shows the server error", async () => {
    mockApi({ "/admin/providers": { data: [] }, "POST /admin/providers": () => apiError(409, "name_conflict", "A resource with that name already exists.") });
    as("admin", <ProvidersPage />);
    await screen.findByText("No providers configured");
    fireEvent.change(screen.getByLabelText("Provider"), { target: { value: "mock" } });
    expect(screen.queryByLabelText("Provider API key")).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "m" } });
    fireEvent.change(screen.getByLabelText("Allowed models"), { target: { value: "x" } });
    fireEvent.click(screen.getByRole("button", { name: "Add provider" }));
    expect(await screen.findByText("A resource with that name already exists.")).toBeInTheDocument();
  });
  it("is read-only for viewers", async () => {
    mockApi({ "/admin/providers": { data: [provider] } });
    as("viewer", <ProvidersPage />);
    await screen.findByText("main");
    expect(screen.queryByRole("button", { name: "Add provider" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Disable" })).not.toBeInTheDocument();
  });
});

describe("routing", () => {
  const policy = { id: "rtp_1", alias: "prod", version: 2, is_active: true, routes: [{ provider_config_id: "prv_1", model: "m1" }], max_attempts: 3, max_retries_per_target: 1, total_deadline_s: 30, per_attempt_timeout_s: 10, fallback_on_auth_failure: false, created_by: "u", created_at: "2026-12-01T00:00:00Z" };
  it("builds an ordered route from the workspace's active providers and saves a new version", async () => {
    mockApi({ "/admin/providers": { data: [{ ...provider, secret_configured: true, health: "healthy" }] }, "/admin/routing-policies": { data: [policy] }, "PUT /admin/routing-policies/prod": () => json(policy) });
    as("admin", <RoutingPage />);
    await screen.findByText("prod");
    fireEvent.change(screen.getByLabelText("Alias"), { target: { value: "prod" } });
    fireEvent.change(screen.getByLabelText("Route 1 provider"), { target: { value: "prv_1" } });
    fireEvent.change(screen.getByLabelText("Route 1 model"), { target: { value: "m1" } });
    fireEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(calls.some((c) => c.method === "PUT")).toBe(true));
    expect(calls.find((c) => c.method === "PUT")?.body).toMatchObject({ routes: [{ provider_config_id: "prv_1", model: "m1" }], max_attempts: 3, fallback_on_auth_failure: false });
  });
  it("keeps save disabled until every route is complete", async () => {
    mockApi({ "/admin/providers": { data: [{ ...provider, health: "healthy" }] }, "/admin/routing-policies": { data: [] } });
    as("admin", <RoutingPage />);
    await screen.findByText("No routing policies");
    fireEvent.change(screen.getByLabelText("Alias"), { target: { value: "x" } });
    expect(screen.getByRole("button", { name: "Save new version" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Add fallback route" }));
    expect(screen.getByLabelText("Route 2 provider")).toBeInTheDocument();
  });
  it("asks for a provider first when none is active", async () => {
    mockApi({ "/admin/providers": { data: [] }, "/admin/routing-policies": { data: [] } });
    as("admin", <RoutingPage />);
    expect(await screen.findByText(/Add an active provider first/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save new version" })).not.toBeInTheDocument();
  });
  it("loads version history on demand", async () => {
    mockApi({ "/admin/providers": { data: [] }, "/admin/routing-policies/prod/versions": { data: [policy, { ...policy, id: "rtp_0", version: 1, is_active: false }] }, "/admin/routing-policies": { data: [policy] } });
    as("viewer", <RoutingPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Versions" }));
    expect(await screen.findByText("superseded")).toBeInTheDocument();
  });
});

const run = { request_id: "req_9", output: "Hello there", finish_reason: "stop", provider: "groq", provider_model: "m1", usage: { input_tokens: 4, output_tokens: 2, total_tokens: 6 }, duration_ms: 120, gateway_overhead_ms: 4, estimated_cost_micros: 8, cost_source: "estimate", routing_policy_version: 1, fallback_used: true, trace: [{ provider: "groq", model: "m1", retry_index: 0, status: "error", error_class: "unavailable", latency_ms: 20, backoff_s: 0 }, { provider: "groq", model: "m2", retry_index: 0, status: "success", error_class: null, latency_ms: 90, backoff_s: 0 }] };

describe("playground", () => {
  it("runs a request and shows output, cost estimate and the attempt trace", async () => {
    mockApi({ "/admin/models": { data: [{ alias: "prod", policy_version: 1 }] }, "POST /admin/playground/run": () => json(run) });
    as("admin", <PlaygroundPage />);
    await screen.findByRole("option", { name: /prod \(policy v1\)/ });
    fireEvent.click(screen.getByRole("button", { name: "Run request" }));
    expect(await screen.findByText("Hello there")).toBeInTheDocument();
    expect(screen.getByText("$0.000008")).toBeInTheDocument();
    expect(screen.getByText(/served by a fallback route/)).toBeInTheDocument();
    expect(within(screen.getByRole("table")).getAllByRole("row")).toHaveLength(3);
    expect(screen.getByRole("link", { name: "req_9" })).toHaveAttribute("href", "/requests/req_9");
    expect(calls.find((c) => c.method === "POST")?.body).toMatchObject({ model: "prod", max_tokens: 256 });
  });
  it("shows a rate-limited message with the wait time", async () => {
    mockApi({ "/admin/models": { data: [{ alias: "prod", policy_version: 1 }] }, "POST /admin/playground/run": () => apiError(429, "rate_limit_exceeded", "Rate limit exceeded.", { "retry-after": "12" }) });
    as("admin", <PlaygroundPage />);
    await screen.findByRole("option", { name: /prod/ });
    fireEvent.click(screen.getByRole("button", { name: "Run request" }));
    expect(await screen.findByText(/Try again in 12 seconds/)).toBeInTheDocument();
  });
  it("shows a safe error and an empty-models state", async () => {
    mockApi({ "/admin/models": { data: [{ alias: "prod", policy_version: null }] }, "POST /admin/playground/run": () => apiError(502, "provider_error", "The upstream provider returned an error.") });
    as("admin", <PlaygroundPage />);
    await screen.findByRole("option", { name: /prod \(built-in demo\)/ });
    fireEvent.click(screen.getByRole("button", { name: "Run request" }));
    expect(await screen.findByText("The upstream provider returned an error.")).toBeInTheDocument();
  });
  it("explains when there are no aliases, and is read-only for viewers", async () => {
    mockApi({ "/admin/models": { data: [] } });
    as("admin", <PlaygroundPage />);
    expect(await screen.findByText("No model aliases yet")).toBeInTheDocument();
    const { unmount } = as("viewer", <PlaygroundPage />);
    expect((await screen.findAllByText(/read-only/)).length).toBeGreaterThan(0);
    unmount();
  });
});

const reqRow = (i: number, over: Record<string, unknown> = {}) => ({ request_id: `req_${i}`, created_at: "2026-12-01T10:00:00Z", key_id: "key_1", alias: "prod", status: "success", provider: "groq", model: "m1", error_code: null, input_tokens: 4, output_tokens: 2, cost_micros: 8, cost_source: "estimate", fallback_used: false, latency_ms: 50, routing_policy_version: 1, ...over });

describe("requests", () => {
  it("lists redacted metadata, filters by status and loads more", async () => {
    mockApi({ "/admin/requests": (url: string) => json(url.includes("cursor=c1") ? { data: [reqRow(3)], next_cursor: null } : url.includes("status=error") ? { data: [], next_cursor: null } : { data: [reqRow(1, { fallback_used: true }), reqRow(2, { status: "error", error_code: "unavailable", cost_source: "unpriced" })], next_cursor: "c1" }) });
    as("viewer", <RequestsPage />);
    expect(await screen.findByText("req_1")).toBeInTheDocument();
    expect(screen.getByText("fallback")).toBeInTheDocument();
    expect(screen.getByText("unpriced")).toBeInTheDocument();
    expect(screen.getByRole("table").textContent).not.toMatch(/prompt|completion|content/i);
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("req_3")).toBeInTheDocument();
    expect(screen.getByText(/End of results\. Showing 3/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Status"), { target: { value: "error" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
    expect(await screen.findByText("No requests match")).toBeInTheDocument();
    expect(calls.some((c) => c.url.includes("status=error"))).toBe(true);
  });
  it("shows an error state when the list fails", async () => {
    mockApi({ "/admin/requests": () => apiError(503, "service_unavailable", "The service is temporarily unavailable.") });
    as("viewer", <RequestsPage />);
    expect(await screen.findByText("Could not load this data")).toBeInTheDocument();
  });
});

describe("request detail", () => {
  const detail = { ...reqRow(1), attempts: [{ provider: "prv_1", model: "m1", retry_index: 0, status: "success", error_class: null, latency_ms: 40, backoff_s: 0 }], pricing_entry_id: "prc_1", usage_source: "estimated" };
  it("shows attempts, split timing and labels estimated usage", async () => {
    mockApi({ "/admin/requests/req_1": detail });
    as("viewer", <RequestDetailPage />);
    expect(await screen.findByText(/the provider did not report usage for this stream/)).toBeInTheDocument();
    expect(screen.getByText(/gateway overhead 10 ms/)).toBeInTheDocument();
    expect(screen.getByText("Attempts")).toBeInTheDocument();
  });
  it("shows not found for another workspace's or missing request", async () => {
    mockApi({ "/admin/requests/req_1": () => apiError(404, "request_not_found", "Request not found.") });
    as("viewer", <RequestDetailPage />);
    expect(await screen.findByText("Request not found")).toBeInTheDocument();
  });
});

describe("settings and audit", () => {
  const members = { data: [{ user_id: "u1", email: "me@a.co", role: "owner", created_at: "2026-12-01T00:00:00Z" }, { user_id: "u2", email: "v@a.co", role: "viewer", created_at: "2026-12-02T00:00:00Z" }] };
  it("lets owners change roles and requires confirmation to remove", async () => {
    mockApi({ "/admin/members": members, "PUT /admin/members/u2/role": () => json({}), "DELETE /admin/members/u2": () => json({}) });
    as("owner", <SettingsPage />);
    const select = await screen.findByLabelText("Role for v@a.co");
    fireEvent.change(select, { target: { value: "admin" } });
    await waitFor(() => expect(calls.find((c) => c.method === "PUT")?.body).toEqual({ role: "admin" }));
    fireEvent.click(screen.getAllByRole("button", { name: "Remove" })[1]);
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Confirm remove" }));
    await waitFor(() => expect(calls.some((c) => c.method === "DELETE" && c.url === "/admin/members/u2")).toBe(true));
  });
  it("surfaces the last-owner rule from the server", async () => {
    mockApi({ "/admin/members": members, "PUT /admin/members/u1/role": () => apiError(409, "last_owner", "A workspace must keep at least one owner.") });
    as("owner", <SettingsPage />);
    fireEvent.change(await screen.findByLabelText("Role for me@a.co"), { target: { value: "admin" } });
    expect(await screen.findByText("A workspace must keep at least one owner.")).toBeInTheDocument();
  });
  it("shows admins the list without change controls, and viewers a permission message", async () => {
    mockApi({ "/admin/members": members });
    const { unmount } = as("admin", <SettingsPage />);
    await screen.findByText("v@a.co");
    expect(screen.queryByLabelText("Role for v@a.co")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove" })).not.toBeInTheDocument();
    unmount();
    as("viewer", <SettingsPage />);
    expect(await screen.findByText("Permission required")).toBeInTheDocument();
  });
  it("shows the audit log to admins only", async () => {
    mockApi({ "/admin/audit": { data: [{ id: "a1", actor_id: "u1", action: "api_key.create", target: "key_1", outcome: "success", correlation_id: "req_1", created_at: "2026-12-01T00:00:00Z" }] } });
    const { unmount } = as("admin", <AuditPage />);
    expect(await screen.findByText("api_key.create")).toBeInTheDocument();
    unmount();
    as("viewer", <AuditPage />);
    expect(await screen.findByText("Permission required")).toBeInTheDocument();
  });
});
