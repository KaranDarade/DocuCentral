import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import SettingsPage from "@/app/(dashboard)/settings/page";
import { useOrgStore } from "@/lib/stores/org-store";

const replaceMock = vi.fn();

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: replaceMock }),
}));

describe("SettingsPage", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    replaceMock.mockReset();
    useOrgStore.getState().setActiveOrgId(null);
  });

  it("displays error and does not redirect when logout-all fails with 500", async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            error: { code: "internal_error", message: "Revocation failed." },
          }),
          { status: 500, headers: { "Content-Type": "application/json" } },
        ),
      ),
    );

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc}>
        <SettingsPage />
      </QueryClientProvider>,
    );

    await user.click(
      screen.getByRole("button", { name: /sign out all sessions/i }),
    );
    expect(await screen.findByText(/revocation failed/i)).toBeInTheDocument();
    expect(replaceMock).not.toHaveBeenCalled();
  });
});
