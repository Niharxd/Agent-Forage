import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import SettingsPage from "./SettingsPage";
import { ThemeProvider } from "../theme/ThemeContext";

const usage = {
  period_days: 30, user_executions: 4, workspace_executions: 12,
  user_limit: 100, workspace_limit: 1000, user_remaining: 96, workspace_remaining: 988,
  user_active: 1, workspace_active: 2, user_concurrency_limit: 2, workspace_concurrency_limit: 10,
};

function response(body: unknown, ok = true): Response {
  return { ok, status: ok ? 200 : 503, json: async () => body } as Response;
}

function mount() {
  return render(<ThemeProvider><SettingsPage /></ThemeProvider>);
}

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe("SettingsPage usage and provider credentials", () => {
  it("shows usage, active concurrency, and safe credential status", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string) => String(url).endsWith("/usage")
      ? response(usage)
      : response([{ provider: "openai", configured: true, created_at: null, updated_at: null }])));
    mount();
    expect(await screen.findByText("Workspace executions")).toBeInTheDocument();
    expect(screen.getByText("12")).toBeInTheDocument();
    expect(screen.getByText("Credential configured")).toBeInTheDocument();
    expect(screen.queryByText(/sk-[a-z0-9]+/i)).not.toBeInTheDocument();
  });

  it("clears the entered key after replacement and refreshes status", async () => {
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === "PUT") return response({ provider: "openai", configured: true });
      return String(_url).endsWith("/usage")
        ? response(usage)
        : response([{ provider: "openai", configured: true, created_at: null, updated_at: null }]);
    });
    vi.stubGlobal("fetch", fetchMock);
    mount();
    const input = await screen.findByLabelText("Replace credential");
    fireEvent.change(input, { target: { value: "secret-sentinel-123" } });
    fireEvent.click(screen.getByRole("button", { name: "Replace key" }));
    await screen.findByRole("status");
    await waitFor(() => expect(input).toHaveValue(""));
    expect(fetchMock.mock.calls.some(([, init]) => init?.body === JSON.stringify({ credential: "secret-sentinel-123" }))).toBe(true);
    expect(document.body).not.toHaveTextContent("secret-sentinel-123");
  });

  it("shows a quota state and provides a retry path after load failure", async () => {
    const exhausted = { ...usage, user_remaining: 0 };
    vi.stubGlobal("fetch", vi.fn(async (url: string) => String(url).endsWith("/usage")
      ? response(exhausted)
      : response([], false)));
    mount();
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });
});
