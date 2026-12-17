import { expect, test } from "@playwright/test";

test.describe("Complete password reset journey", () => {
  test("user requests reset, retrieves email via dev outbox proxy, resets password, and signs in with new password", async ({
    page,
  }) => {
    const email = `e2e-pwreset-${Date.now()}@acme.com`;
    const oldPassword = "OldPassword123!";
    const newPassword = "NewStrongPassword123!";

    // 1. Register unique user
    await page.goto("/register");
    await page.getByLabel(/full name/i).fill("PW Reset E2E User");
    await page.getByLabel(/work email/i).fill(email);
    await page.getByLabel(/^password$/i).fill(oldPassword);
    await page.getByRole("button", { name: /create account/i }).click();
    await expect(page).toHaveURL(/\/overview/, { timeout: 20_000 });

    // 2. Sign out and navigate via "Forgot password?" link
    await page.getByRole("button", { name: /sign out/i }).click();
    await expect(page).toHaveURL(/\/login/, { timeout: 20_000 });
    await page.getByRole("link", { name: /forgot password\?/i }).click();
    await expect(page).toHaveURL(/\/forgot-password/);

    // 3. Submit registered email and verify generic anti-enumeration response
    await page.getByLabel(/email/i).fill(email);
    await page.getByRole("button", { name: /send reset link/i }).click();
    await expect(
      page.getByText(
        "If an account with that email exists, a password reset link has been sent.",
      ),
    ).toBeVisible();

    // 4. Open /dev/outbox (via Next.js proxy) and locate the reset email without logging the token
    await page.goto("/dev/outbox");
    const inboxButton = page
      .locator("button")
      .filter({ hasText: email })
      .filter({ hasText: /reset your docucentral password/i })
      .first();
    await expect(inboxButton).toBeVisible();
    await inboxButton.click();

    await expect(page.getByText(`To ${email}`)).toBeVisible();
    const actionLink = page.getByRole("link", { name: /open action link/i });
    await expect(actionLink).toBeVisible();
    const rawHref = await actionLink.getAttribute("href");
    expect(rawHref).toBeTruthy();

    // Navigate using pathname + search so baseURL host stays consistent without printing the token
    const parsedReset = new URL(rawHref!, "http://127.0.0.1");
    expect(parsedReset.pathname).toBe("/reset-password");
    expect(parsedReset.searchParams.get("token")).toBeTruthy();

    await page.goto(`${parsedReset.pathname}${parsedReset.search}`);

    // 5. Verify no-referrer meta, hidden token (no visible editable input), and password fields
    await expect(page.locator('meta[name="referrer"]')).toHaveAttribute(
      "content",
      "no-referrer",
    );
    await expect(page.getByLabel(/reset token/i)).toHaveCount(0);

    const newPwInput = page.getByLabel(/^new password$/i);
    const confirmPwInput = page.getByLabel(/confirm new password/i);
    await expect(newPwInput).toBeVisible();
    await expect(confirmPwInput).toBeVisible();

    // 6. Verify mismatched password confirmation is rejected client-side
    await newPwInput.fill(newPassword);
    await confirmPwInput.fill("MismatchPassword123!");
    await page.getByRole("button", { name: /reset password/i }).click();
    await expect(page.getByText("Passwords do not match.")).toBeVisible();

    // 7. Submit matching new passwords and verify completion + sign-in link
    await confirmPwInput.fill(newPassword);
    await page.getByRole("button", { name: /reset password/i }).click();
    await expect(
      page.getByText("Password has been reset. Please log in again."),
    ).toBeVisible();

    const signInLink = page.getByRole("link", {
      name: /sign in with your new password/i,
    });
    await expect(signInLink).toBeVisible();
    await signInLink.click();
    await expect(page).toHaveURL(/\/login/);

    // 8. Verify old password is rejected and new password signs in
    await page.getByLabel(/work email/i).fill(email);
    await page.getByLabel(/^password$/i).fill(oldPassword);
    await page.getByRole("button", { name: /^sign in$/i }).click();
    await expect(page.getByText(/invalid email or password/i)).toBeVisible();

    await page.getByLabel(/^password$/i).fill(newPassword);
    await page.getByRole("button", { name: /^sign in$/i }).click();
    await expect(page).toHaveURL(/\/overview/, { timeout: 20_000 });

    // 9. Verify password-changed notification captured in dev outbox without exposing passwords/tokens
    await page.goto("/dev/outbox");
    const changedItem = page
      .locator("button")
      .filter({ hasText: email })
      .filter({ hasText: /your docucentral password was changed/i })
      .first();
    await expect(changedItem).toBeVisible();
    await changedItem.click();
    await page.getByRole("button", { name: /plain text/i }).click();
    await expect(page.locator("pre")).not.toContainText(newPassword);
    await expect(page.locator("pre")).not.toContainText(oldPassword);
  });

  test("handles missing and invalid reset tokens with recovery links to forgot-password", async ({
    page,
  }) => {
    // 1. Missing token
    await page.goto("/reset-password");
    await expect(
      page.getByText(/invalid or missing password reset link/i),
    ).toBeVisible();
    await expect(
      page.getByRole("link", { name: /request a new reset link/i }),
    ).toHaveAttribute("href", "/forgot-password");

    // 2. Malformed / invalid / expired token
    await page.goto("/reset-password?token=invalid-expired-token-000000");
    await page.getByLabel(/^new password$/i).fill("AnotherValidPass123!");
    await page.getByLabel(/confirm new password/i).fill("AnotherValidPass123!");
    await page.getByRole("button", { name: /reset password/i }).click();

    await expect(
      page.getByText(/invalid or expired password reset token/i),
    ).toBeVisible();
    await expect(
      page.getByRole("link", { name: /request a new reset link/i }),
    ).toHaveAttribute("href", "/forgot-password");
  });
});
