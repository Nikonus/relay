import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { BarChart } from "@/components/bar-chart";
import { DataState, EmptyState, Forbidden, RequireRole, SecretReveal, statusTone } from "@/components/ui";
import { ApiError } from "@/lib/api";
import { SessionContext, hasRole } from "@/lib/session";
import type { Me } from "@/lib/api";
import type { ApiState } from "@/lib/use-api";

const ready = <T,>(data: T): ApiState<T> => ({ status: "ready", data });

describe("DataState", () => {
  it("shows a table-shaped skeleton while loading", () => {
    render(<DataState state={{ status: "loading" }} columns={["Name", "Status"]}>{() => <p>data</p>}</DataState>);
    expect(screen.getByLabelText("Loading table")).toHaveAttribute("aria-busy", "true");
    expect(screen.getByText("Name")).toBeInTheDocument();
    expect(screen.queryByText("data")).not.toBeInTheDocument();
  });
  it("shows stat skeletons for stats pages", () => {
    render(<DataState state={{ status: "loading" }} skeleton="stats">{() => null}</DataState>);
    expect(screen.getByLabelText("Loading metrics")).toBeInTheDocument();
  });
  it("renders the empty state instead of children when empty", () => {
    render(
      <DataState state={ready<string[]>([])} isEmpty={(d) => d.length === 0} empty={<EmptyState title="Nothing here" />}>
        {() => <p>rows</p>}
      </DataState>,
    );
    expect(screen.getByText("Nothing here")).toBeInTheDocument();
    expect(screen.queryByText("rows")).not.toBeInTheDocument();
  });
  it("renders children with data when ready", () => {
    render(<DataState state={ready({ n: 3 })}>{(d) => <p>count {d.n}</p>}</DataState>);
    expect(screen.getByText("count 3")).toBeInTheDocument();
  });
  it("shows an error with request id and a working retry", () => {
    const retry = vi.fn();
    render(<DataState state={{ status: "error", error: new ApiError(500, "x", "Server broke", "req_42") }} onRetry={retry}>{() => null}</DataState>);
    expect(screen.getByRole("alert")).toHaveTextContent("Server broke");
    expect(screen.getByText("Request ID: req_42")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(retry).toHaveBeenCalledOnce();
  });
  it("shows the permission-denied state for 403", () => {
    render(<DataState state={{ status: "error", error: new ApiError(403, "forbidden", "no") }}>{() => null}</DataState>);
    expect(screen.getByText("Permission required")).toBeInTheDocument();
  });
  it("never leaks raw errors", () => {
    render(<DataState state={{ status: "error", error: new TypeError("secret stack detail") }}>{() => null}</DataState>);
    expect(screen.queryByText(/secret stack detail/)).not.toBeInTheDocument();
  });
});

describe("SecretReveal", () => {
  it("shows the key with a warning and removes it when dismissed", () => {
    const onDismiss = vi.fn();
    const { rerender } = render(<SecretReveal secret="rl_abcd1234_secretsecret" onDismiss={onDismiss} />);
    expect(screen.getByTestId("secret")).toHaveTextContent("rl_abcd1234_secretsecret");
    expect(screen.getByText(/will not be shown again/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "I have stored it" }));
    expect(onDismiss).toHaveBeenCalledOnce();
    rerender(<div />);
    expect(screen.queryByText(/rl_abcd1234/)).not.toBeInTheDocument();
  });
});

const me = (role: Me["role"]): Me => ({ user: { id: "u", email: "a@b.co" }, workspace_id: "w", workspace: { id: "w", name: "W", is_demo: false }, role });

describe("role gating", () => {
  it("ranks roles", () => {
    expect(hasRole("viewer", "admin")).toBe(false);
    expect(hasRole("admin", "admin")).toBe(true);
    expect(hasRole("owner", "admin")).toBe(true);
  });
  it("hides gated controls from viewers and shows the fallback", () => {
    render(
      <SessionContext.Provider value={me("viewer")}>
        <RequireRole minimum="admin" fallback={<p>read only</p>}><button>Create</button></RequireRole>
      </SessionContext.Provider>,
    );
    expect(screen.queryByRole("button", { name: "Create" })).not.toBeInTheDocument();
    expect(screen.getByText("read only")).toBeInTheDocument();
  });
  it("shows gated controls to admins", () => {
    render(<SessionContext.Provider value={me("admin")}><RequireRole minimum="admin"><button>Create</button></RequireRole></SessionContext.Provider>);
    expect(screen.getByRole("button", { name: "Create" })).toBeInTheDocument();
  });
  it("renders a permission message", () => {
    render(<Forbidden what="the audit log" />);
    expect(screen.getByRole("alert")).toHaveTextContent("the audit log");
  });
});

describe("statusTone", () => {
  it("maps statuses to semantic tones only", () => {
    expect(statusTone("success")).toBe("success");
    expect(statusTone("revoked")).toBe("danger");
    expect(statusTone("rejected")).toBe("warning");
    expect(statusTone("whatever")).toBe("neutral");
  });
});

describe("BarChart", () => {
  it("states unit and range and labels the plot", () => {
    render(<BarChart title="Requests" unit="Requests per bucket" range="last 7 days" bars={[{ label: "12-01", segments: [{ key: "success", label: "success", value: 8 }, { key: "error", label: "error", value: 2 }, { key: "rejected", label: "rejected", value: 0 }] }]} />);
    expect(screen.getByRole("img")).toHaveAttribute("aria-label", expect.stringContaining("last 7 days"));
    expect(screen.getByText(/Requests per bucket, last 7 days/)).toBeInTheDocument();
    expect(screen.getByText("12-01")).toBeInTheDocument();
  });
  it("renders a message instead of an empty frame when there is no data", () => {
    render(<BarChart title="Requests" unit="u" range="last 24 hours" bars={[]} />);
    expect(screen.getByText(/No requests in this range \(last 24 hours\)/)).toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });
});
