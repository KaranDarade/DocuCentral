import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import AuthLayout from "@/app/(auth)/layout";
import ForgotPasswordPage from "@/app/(auth)/forgot-password/page";
import LoginPage from "@/app/(auth)/login/page";
import RegisterPage from "@/app/(auth)/register/page";
import ResetPasswordPage from "@/app/(auth)/reset-password/page";

const replaceMock = vi.fn();

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: replaceMock }),
  useSearchParams: () => new URLSearchParams("token=test-reset-token-123456"),
}));

describe("Auth forms", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    replaceMock.mockReset();
    window.history.pushState({}, "", "/");
  });

  it("distinguishes required empty fields vs invalid email format and supports Login password toggle", async () => {
    const user = userEvent.setup();
    render(<LoginPage />);

    await user.click(screen.getByRole("button", { name: /sign in/i }));
    expect(await screen.findByText("Email is required.")).toBeInTheDocument();
    expect(await screen.findByText(/password is required/i)).toBeInTheDocument();

    const emailInput = screen.getByLabelText(/work email/i);
    await user.type(emailInput, "not-an-email");
    await user.click(screen.getByRole("button", { name: /sign in/i }));
    expect(
      await screen.findByText(/enter a valid email address/i),
    ).toBeInTheDocument();

    const pwInput = screen.getByLabelText("Password") as HTMLInputElement;
    expect(pwInput.type).toBe("password");
    await user.type(pwInput, "MySecret123!");
    const toggleBtn = screen.getAllByRole("button", { name: /show password/i })[0];
    expect(toggleBtn).toHaveAttribute("aria-pressed", "false");
    await user.click(toggleBtn);
    expect(pwInput.type).toBe("text");
    expect(pwInput.value).toBe("MySecret123!");
    expect(
      screen.getByRole("button", { name: /hide password/i }),
    ).toHaveAttribute("aria-pressed", "true");
  });

  it("displays server error when login fails", async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            error: {
              code: "authentication_failed",
              message: "Invalid email or password.",
            },
          }),
          { status: 401, headers: { "Content-Type": "application/json" } },
        ),
      ),
    );

    render(<LoginPage />);
    await user.type(screen.getByLabelText(/work email/i), "test@example.com");
    await user.type(screen.getByLabelText("Password"), "wrongpass");
    await user.click(screen.getByRole("button", { name: /sign in/i }));

    expect(
      await screen.findByText(/invalid email or password/i),
    ).toBeInTheDocument();
  });

  it("enforces required Full Name and 10-char password without Confirm Password on registration", async () => {
    const user = userEvent.setup();
    render(<RegisterPage />);

    expect(screen.queryByLabelText(/confirm password/i)).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /create account/i }));
    expect(
      await screen.findByText("Full name is required."),
    ).toBeInTheDocument();
    expect(await screen.findByText("Email is required.")).toBeInTheDocument();

    await user.type(screen.getByLabelText(/full name/i), "Priya Sharma");
    await user.type(screen.getByLabelText(/work email/i), "priya@example.com");
    const pwInput = screen.getByLabelText("Password") as HTMLInputElement;
    await user.type(pwInput, "short");
    await user.click(screen.getByRole("button", { name: /create account/i }));

    await waitFor(() => {
      expect(
        screen.getByText(/password must be at least 10 characters/i),
      ).toBeInTheDocument();
    });

    await user.click(screen.getByRole("button", { name: /show password/i }));
    expect(pwInput.type).toBe("text");
    expect(pwInput.value).toBe("short");
  });

  it("supports password visibility toggle on Reset Password form", async () => {
    const user = userEvent.setup();
    render(<ResetPasswordPage />);
    const newPw = screen.getByLabelText("New Password") as HTMLInputElement;
    expect(newPw.type).toBe("password");
    await user.type(newPw, "StrongResetPass123!");
    const toggleBtn = screen.getAllByRole("button", { name: /show password/i })[0];
    toggleBtn.focus();
    await user.keyboard("{Enter}");
    expect(newPw.type).toBe("text");
    expect(newPw.value).toBe("StrongResetPass123!");
    expect(
      screen.getByRole("button", { name: /hide password/i }),
    ).toHaveAttribute("aria-pressed", "true");
  });

  it("validates Forgot Password email field and preserves generic enumeration-safe message", async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            message:
              "If an account exists for that email, reset instructions were generated.",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      ),
    );
    render(<ForgotPasswordPage />);
    await user.click(screen.getByRole("button", { name: /send reset link/i }));
    expect(await screen.findByText("Email is required.")).toBeInTheDocument();

    const emailField = screen.getByLabelText("Email");
    await user.type(emailField, "bad-email");
    await user.click(screen.getByRole("button", { name: /send reset link/i }));
    expect(
      await screen.findByText(/enter a valid email address/i),
    ).toBeInTheDocument();

    await user.clear(emailField);
    await user.type(emailField, "unknown@example.com");
    await user.click(screen.getByRole("button", { name: /send reset link/i }));
    expect(
      await screen.findByText(/if an account exists for that email/i),
    ).toBeInTheDocument();
  });

  it("renders the glass-document DocuCentral logo mark in AuthLayout", () => {
    render(
      <AuthLayout>
        <div>Auth Child</div>
      </AuthLayout>,
    );

    expect(screen.getByTestId("docucentral-logo-mark")).toBeInTheDocument();
    expect(screen.getByText("DocuCentral")).toBeInTheDocument();
    expect(screen.getByText("Auth Child")).toBeInTheDocument();
  });

  it("shows the 2s branded loading overlay after successful login, prevents duplicate submits, and navigates", async () => {
    vi.useFakeTimers();
    window.history.pushState({}, "", "/login?next=%2Freviews");

    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          user: { id: "u1", email: "user@example.com" },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    render(<LoginPage />);

    fireEvent.change(screen.getByLabelText("Work Email"), {
      target: { value: "user@example.com" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "StrongPassword123!" },
    });

    const submitBtn = screen.getByRole("button", { name: /sign in/i });
    await act(async () => {
      fireEvent.click(submitBtn);
      fireEvent.click(submitBtn);
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);

    const overlay = screen.getByTestId("login-loading-overlay");
    expect(overlay).toBeInTheDocument();
    expect(overlay).toHaveAttribute("role", "status");
    expect(overlay).toHaveAttribute("aria-live", "polite");
    expect(screen.getByText("Preparing your workspace...")).toBeInTheDocument();
    expect(screen.getByTestId("docucentral-logo-mark")).toBeInTheDocument();
    expect(overlay.querySelector(".motion-reduce\\:animate-none")).not.toBeNull();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    expect(replaceMock).not.toHaveBeenCalled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(600);
    });
    expect(replaceMock).toHaveBeenCalledWith("/reviews");
  });

  it("never shows the branded loading overlay when login fails", async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            error: {
              code: "invalid_credentials",
              message: "Invalid email or password",
            },
          }),
          { status: 401, headers: { "Content-Type": "application/json" } },
        ),
      ),
    );

    render(<LoginPage />);

    await user.type(screen.getByLabelText("Work Email"), "user@example.com");
    await user.type(screen.getByLabelText("Password"), "WrongPassword123!");
    await user.click(screen.getByRole("button", { name: /sign in/i }));

    expect(
      await screen.findByText("Invalid email or password"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("login-loading-overlay")).not.toBeInTheDocument();
    expect(replaceMock).not.toHaveBeenCalled();
  });
});
