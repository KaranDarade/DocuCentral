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
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/auth/logout-all")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                error: { code: "internal_error", message: "Revocation failed." },
              }),
              { status: 500, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        if (url.includes("/api/v1/auth/sessions")) {
          return Promise.resolve(
            new Response(JSON.stringify([]), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          );
        }
        return Promise.resolve(
          new Response(
            JSON.stringify({
              user: {
                id: "u1",
                email: "priya@acme.com",
                full_name: "Priya Sharma",
                is_active: true,
                created_at: "2026-11-30T00:00:00Z",
              },
              active_organization_id: null,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }),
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

    const currentPw = screen.getByLabelText("Current Password") as HTMLInputElement;
    const newPw = screen.getByLabelText("New Password") as HTMLInputElement;
    await user.type(currentPw, "OldSecret123!");
    await user.type(newPw, "NewSecret123!");
    const toggles = screen.getAllByRole("button", { name: /show password/i });
    expect(toggles).toHaveLength(2);
    await user.click(toggles[0]);
    await user.click(toggles[1]);
    expect(currentPw.type).toBe("text");
    expect(currentPw.value).toBe("OldSecret123!");
    expect(newPw.type).toBe("text");
    expect(newPw.value).toBe("NewSecret123!");
  });
});
