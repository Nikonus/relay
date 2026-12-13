import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import BenchmarksPage from "@/app/(app)/benchmarks/page";
import { SessionContext } from "@/lib/session";
import { setCsrfToken } from "@/lib/api";
import type { Me } from "@/lib/api";

vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: vi.fn() }), usePathname: () => "/benchmarks", useParams: () => ({}) }));

type Handler = (url: string, init: RequestInit) => Response | Promise<Response>;
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const apiError = (status: number, code: string, message: string) => json({ error: { code, message } }, status);
let calls: { url: string; method: string; body?: any }[];

function mockApi(routes: [string, Handler | unknown][]) {
  calls = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit = {}) => {
      const method = init.method ?? "GET";
      calls.push({ url, method, body: init.body ? JSON.parse(init.body as string) : undefined });
      const hit = routes.find(([k]) => (k.includes(" ") ? `${method} ${url}`.startsWith(k) : method === "GET" && url.startsWith(k)));
      if (!hit) return apiError(404, "not_found", "Not found.");
      return typeof hit[1] === "function" ? (hit[1] as Handler)(url, init) : json(hit[1]);
    }),
  );
}
beforeEach(() => setCsrfToken("tok"));
afterEach(() => vi.unstubAllGlobals());

const me = (role: Me["role"]): Me => ({ user: { id: "u", email: "a@b.co" }, workspace_id: "w", workspace: { id: "w", name: "W", is_demo: false }, role });
const as = (role: Me["role"]) => render(<SessionContext.Provider value={me(role)}><BenchmarksPage /></SessionContext.Provider>);

const dataset = { id: "bds_1", name: "smoke", version: 2, prompt_count: 3, created_at: "2026-12-01T00:00:00Z" };
const run = (over: Record<string, unknown> = {}) => ({
  id: "bnr_1", dataset_id: "bds_1", dataset_name: "smoke", dataset_version: 2, aliases: ["fast", "smart"], repetitions: 1, max_tokens: 128,
  capture_outputs: true, cost_ceiling_micros: 1000, planned_requests: 6, completed_requests: 6, spent_micros: 48, status: "completed",
  created_at: "2026-12-01T00:00:00Z", finished_at: "2026-12-01T00:01:00Z",
  environment: { relay_version: "0.1.0", python: "3.12.3", platform: "Linux x86_64", started_at: "x", aliases: [{ alias: "fast", policy_version: 1, routes: [{ provider: "groq", model: "m1" }] }, { alias: "smart", policy_version: null, routes: [{ provider: "mock", model: "m2" }] }] },
  ...over,
});
const agg = (alias: string, over: Record<string, unknown> = {}) => ({ alias, requests: 3, successes: 3, errors: 0, fallbacks: 0, latency_p50_ms: 55, latency_p95_ms: 90, avg_input_tokens: 4, avg_output_tokens: 20, cost_micros: 24, unpriced_requests: 0, rated: 0, avg_rating: null, error_codes: [], ...over });
const result = (id: string, alias: string, over: Record<string, unknown> = {}) => ({ id, alias, prompt_id: "p1", repetition: 1, status: "success", output: `answer from ${alias}`, rating: null, error_code: null, ...over });

const listRoutes = (extra: [string, Handler | unknown][] = []): [string, Handler | unknown][] => [
  ...extra,
  ["/admin/benchmarks/datasets", { data: [dataset] }],
  ["/admin/models", { data: [{ alias: "fast" }, { alias: "smart" }, { alias: "cheap" }] }],
  ["/admin/benchmarks", { data: [run()] }],
];

describe("benchmarks page", () => {
  it("warns about stored prompts and real cost, and lists datasets and runs", async () => {
    mockApi(listRoutes());
    as("viewer");
    expect(await screen.findByText("smoke")).toBeInTheDocument();
    expect(screen.getByText(/stored in plaintext in this workspace/)).toBeInTheDocument();
    expect(screen.getByText(/incur real cost/)).toBeInTheDocument();
    expect(await screen.findByText("6/6")).toBeInTheDocument();
    expect(screen.getByText("completed")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save dataset" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Start benchmark" })).not.toBeInTheDocument();
    expect(screen.getByText(/read-only/)).toBeInTheDocument();
  });

  it("creates a dataset from one prompt per line and ignores blank lines", async () => {
    mockApi([["POST /admin/benchmarks/datasets", () => json({ id: "bds_2" }, 201)], ...listRoutes()]);
    as("admin");
    await screen.findByText("smoke");
    const save = screen.getByRole("button", { name: "Save dataset" });
    expect(save).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Dataset name"), { target: { value: "qa" } });
    fireEvent.change(screen.getByLabelText("Prompts"), { target: { value: "first question\n\n  second question  \n" } });
    expect(screen.getByText(/2 entered/)).toBeInTheDocument();
    fireEvent.click(save);
    await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
    expect(calls.find((c) => c.method === "POST")?.body).toEqual({ name: "qa", prompts: [{ prompt: "first question" }, { prompt: "second question" }] });
  });

  it("requires typing the exact request count before a run can start", async () => {
    mockApi([["POST /admin/benchmarks", () => json(run({ status: "running", completed_requests: 0 }), 201)], ["/admin/benchmarks/bnr_1", { run: run(), aggregates: [], note: "n" }], ...listRoutes()]);
    as("admin");
    await screen.findByText("smoke");
    fireEvent.change(screen.getByLabelText("Dataset"), { target: { value: "bds_1" } });
    fireEvent.click(screen.getByLabelText("fast"));
    fireEvent.click(screen.getByLabelText("smart"));
    fireEvent.change(screen.getByLabelText("Repetitions"), { target: { value: "2" } });
    fireEvent.change(screen.getByLabelText("Cost ceiling (micro-USD)"), { target: { value: "5000" } });
    const start = screen.getByRole("button", { name: "Start benchmark" });
    expect(screen.getByText(/This run will send 12 real requests/)).toBeInTheDocument();
    expect(start).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/Type 12 to confirm/), { target: { value: "6" } });
    expect(start).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/Type 12 to confirm/), { target: { value: "12" } });
    expect(start).toBeEnabled();
    fireEvent.click(screen.getByLabelText(/Capture outputs/));
    fireEvent.click(start);
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.url === "/admin/benchmarks")).toBe(true));
    expect(calls.find((c) => c.method === "POST" && c.url === "/admin/benchmarks")?.body).toEqual({
      dataset_id: "bds_1", aliases: ["fast", "smart"], repetitions: 2, max_tokens: 128, capture_outputs: true, cost_ceiling_micros: 5000, confirm_requests: 12,
    });
  });

  it("needs two aliases and a cost ceiling, and shows server errors", async () => {
    mockApi([["POST /admin/benchmarks", () => apiError(409, "benchmark_running", "A benchmark is already running in this workspace.")], ["/admin/benchmarks/bnr_1", { run: run(), aggregates: [], note: "n" }], ...listRoutes()]);
    as("admin");
    await screen.findByText("smoke");
    fireEvent.change(screen.getByLabelText("Dataset"), { target: { value: "bds_1" } });
    fireEvent.click(screen.getByLabelText("fast"));
    fireEvent.change(screen.getByLabelText(/Type 3 to confirm/), { target: { value: "3" } });
    expect(screen.getByRole("button", { name: "Start benchmark" })).toBeDisabled(); // one alias, no ceiling
    fireEvent.click(screen.getByLabelText("smart"));
    fireEvent.change(screen.getByLabelText(/Type 6 to confirm/), { target: { value: "6" } });
    fireEvent.change(screen.getByLabelText("Cost ceiling (micro-USD)"), { target: { value: "100" } });
    fireEvent.click(screen.getByRole("button", { name: "Start benchmark" }));
    expect(await screen.findByText("A benchmark is already running in this workspace.")).toBeInTheDocument();
  });
});

describe("run detail", () => {
  const detail = (over: Record<string, unknown> = {}, aggs = [agg("fast", { rated: 2, avg_rating: 4.5 }), agg("smart", { errors: 1, successes: 2, error_codes: ["unavailable"], unpriced_requests: 2 })]) => ({
    run: run(over), aggregates: aggs, note: "Latency, error rate and cost describe behaviour on this dataset only.",
  });
  const detailRoutes = (d: unknown, results: unknown[] = [result("r1", "fast"), result("r2", "smart")]): [string, Handler | unknown][] => [
    ["/admin/benchmarks/bnr_1/results", { data: results }],
    ["/admin/benchmarks/bnr_1", d],
    ["/admin/benchmarks/datasets/bds_1", { id: "bds_1", name: "smoke", version: 2, prompts: [{ id: "p1", prompt: "What is a gateway?" }] }],
    ...listRoutes(),
  ];
  async function open() {
    fireEvent.click(await screen.findByRole("button", { name: "Open" }));
  }

  it("shows the comparison with measured values, the honesty note and the environment", async () => {
    mockApi(detailRoutes(detail()));
    as("viewer");
    await open();
    expect(await screen.findByText(/describe behaviour on this dataset only/)).toBeInTheDocument();
    expect(screen.getAllByText("55 ms")).toHaveLength(2); // one p50 per alias
    expect(screen.getByText("4.5 (2 rated)")).toBeInTheDocument();
    expect(screen.getByText("not rated")).toBeInTheDocument();
    expect(screen.getByText(/\(\+2 unpriced\)/)).toBeInTheDocument();
    expect(screen.getByText("unavailable")).toBeInTheDocument();
    expect(screen.getByText(/6 of 6 requests/)).toBeInTheDocument();
    expect(screen.getByText(/Python 3\.12\.3/)).toBeInTheDocument();
  });

  it("rates outputs blind by default and reveals aliases when blind mode is off", async () => {
    mockApi([["PUT /admin/benchmarks/bnr_1/results/", () => json({ rating: 4 })], ...detailRoutes(detail())]);
    as("admin");
    await open();
    expect(await screen.findByText("Response A")).toBeInTheDocument();
    expect(screen.getByText("Response B")).toBeInTheDocument();
    expect(screen.queryByText(/fast \(repetition 1\)/)).not.toBeInTheDocument();
    fireEvent.click(screen.getAllByRole("button", { name: "4" })[0]);
    await waitFor(() => expect(calls.some((c) => c.method === "PUT")).toBe(true));
    expect(calls.find((c) => c.method === "PUT")?.body).toEqual({ rating: 4 });
    fireEvent.click(screen.getByLabelText(/Blind mode/));
    expect(screen.getByText(/fast \(repetition 1\)/)).toBeInTheDocument();
    expect(screen.getByText("What is a gateway?", { exact: false })).toBeInTheDocument();
  });

  it("hides rating controls from viewers", async () => {
    mockApi(detailRoutes(detail()));
    as("viewer");
    await open();
    await screen.findByText("Response A");
    expect(screen.queryByRole("group", { name: "Rating" })).not.toBeInTheDocument();
  });

  it("explains that quality cannot be rated when outputs were not captured", async () => {
    mockApi(detailRoutes(detail({ capture_outputs: false }), []));
    as("admin");
    await open();
    expect(await screen.findByText(/Outputs were not captured for this run/)).toBeInTheDocument();
    expect(screen.queryByText("Rate outputs")).not.toBeInTheDocument();
  });

  it("lets an admin cancel a running benchmark and shows progress and the stop reason", async () => {
    mockApi([["POST /admin/benchmarks/bnr_1/cancel", () => json({ status: "cancelled" })], ...detailRoutes(detail({ status: "running", completed_requests: 2 }))]);
    as("admin");
    await open();
    expect(await screen.findByText(/2 of 6 requests \(updating\)/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel run" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/cancel"))).toBe(true));
  });

  it("labels stopped and interrupted runs plainly and offers deletion", async () => {
    mockApi([["DELETE /admin/benchmarks/bnr_1", () => json({ status: "deleted" })], ...detailRoutes(detail({ status: "stopped_cost" }))]);
    as("admin");
    await open();
    expect((await screen.findAllByText("stopped at cost ceiling")).length).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole("button", { name: "Delete run" }));
    await waitFor(() => expect(calls.some((c) => c.method === "DELETE" && c.url === "/admin/benchmarks/bnr_1")).toBe(true));
  });
});
