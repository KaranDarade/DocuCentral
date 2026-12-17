import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import ForgotPasswordPage from "@/app/(auth)/forgot-password/page";
import ResetPasswordPage from "@/app/(auth)/reset-password/page";

let mockTokenParam: string | null = "valid-reset-token-123456";

vi.mock("next/navigation", () => ({
  useSearchParams: () => ({
    get: (key: string) => (key === "token" ? mockTokenParam : null),
  }),
}));

const apiFetchMock = vi.fn();

vi.mock("@/lib/api-client", () => ({
  apiFetch: (...args: unknown[]) => apiFetchMock(...args),
  ApiError: class ApiError extends Error {
    status: number;
    constructor(message: string, status = 400) {
      super(message);
      this.status = status;
    }
  },
}));

describe("ForgotPasswordPage & ResetPasswordPage", () => {
  beforeEach(() => {
    apiFetchMock.mockReset();
    mockTokenParam = "valid-reset-token-123456";
  });

  it("validates email and shows generic success on forgot-password", async () => {
    const user = userEvent.setup();
    apiFetchMock.mockResolvedValueOnce({
      message:
        "If an account with that email exists, a password reset link has been sent.",
    });

    render(<ForgotPasswordPage />);
    await user.click(screen.getByRole("button", { name: /send reset link/i }));
    expect(await screen.findByText(/email is required/i)).toBeInTheDocument();

    await user.type(screen.getByLabelText(/email/i), "user@example.com");
    await user.click(screen.getByRole("button", { name: /send reset link/i }));

    expect(
      await screen.findByText(/if an account with that email exists/i),
    ).toBeInTheDocument();
  });

  it("hides token input, validates matching passwords, and submits reset", async () => {
    const user = userEvent.setup();
    apiFetchMock.mockResolvedValueOnce({
      message: "Password has been reset. Please log in again.",
    });

    render(<ResetPasswordPage />);
    expect(screen.queryByLabelText(/reset token/i)).not.toBeInTheDocument();

    await user.type(screen.getByLabelText(/^new password$/i), "short");
    await user.type(screen.getByLabelText(/confirm new password/i), "different");
    await user.click(screen.getByRole("button", { name: /reset password/i }));
    expect(
      await screen.findByText(/at least 10 characters/i),
    ).toBeInTheDocument();
    expect(
      await screen.findByText(/passwords do not match/i),
    ).toBeInTheDocument();

    await user.clear(screen.getByLabelText(/^new password$/i));
    await user.clear(screen.getByLabelText(/confirm new password/i));
    await user.type(screen.getByLabelText(/^new password$/i), "ValidPassword123!");
    await user.type(
      screen.getByLabelText(/confirm new password/i),
      "ValidPassword123!",
    );
    await user.click(screen.getByRole("button", { name: /reset password/i }));

    await waitFor(() => {
      expect(apiFetchMock).toHaveBeenCalledWith(
        "/api/v1/auth/password-reset/confirm",
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({
            token: "valid-reset-token-123456",
            new_password: "ValidPassword123!",
          }),
        }),
      );
    });
    expect(
      await screen.findByText(/password has been reset/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /sign in/i })).toHaveAttribute(
      "href",
      "/login",
    );
  });

  it("shows missing token error and link to forgot-password when token absent", () => {
    mockTokenParam = null;
    render(<ResetPasswordPage />);
    expect(
      screen.getByText(/invalid or missing password reset link/i),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /request a new reset link/i }),
    ).toHaveAttribute("href", "/forgot-password");
  });
});
