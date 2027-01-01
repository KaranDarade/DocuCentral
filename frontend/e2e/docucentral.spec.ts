import http from "node:http";
import path from "node:path";
import { expect, test } from "@playwright/test";

function rawHttpGet(
  urlStr: string,
  reqPath: string,
  headers: Record<string, string> = {},
): Promise<{ status: number; body: string }> {
  const parsed = new URL(urlStr);
  return new Promise((resolve, reject) => {
    const req = http.request(
      {
        hostname: parsed.hostname,
        port: Number(parsed.port || (parsed.protocol === "https:" ? 443 : 80)),
        path: reqPath,
        method: "GET",
        headers,
      },
      (res) => {
        let body = "";
        res.setEncoding("utf8");
        res.on("data", (chunk) => {
          body += chunk;
        });
        res.on("end", () => {
          resolve({ status: res.statusCode ?? 0, body });
        });
      },
    );
    req.on("error", reject);
    req.end();
  });
}

test("full enterprise document lifecycle through browser UI", async ({
  context,
  page,
}) => {
  test.setTimeout(90_000);
  const email = `e2e-${Date.now()}@acme.com`;

  // 1. Register account
  await page.goto("/register");
  await page.getByLabel(/full name/i).fill("Priya E2E");
  await page.getByLabel(/work email/i).fill(email);
  await page.getByLabel(/^password$/i).fill("StrongPassword123!");
  await page.getByRole("button", { name: /create account/i }).click();

  // 2. Create organization from overview prompt
  await expect(page).toHaveURL(/\/overview/);
  await page.getByLabel("Organization name").fill("E2E Enterprise Org");
  await page.getByRole("button", { name: /create organization/i }).click();
  await expect(page.getByLabel("Active Organization")).toContainText(
    "E2E Enterprise Org",
  );

  // 3. Configure workflow automation rule for validation.failed
  await page.getByRole("link", { name: /^workflows$/i }).click();
  await expect(page).toHaveURL(/\/workflows/);
  await page.getByLabel("Rule Name").fill("Finance Mismatch Alert");
  await page.getByLabel("Notification Title").fill("Invoice Math Review Alert");
  await page.getByRole("button", { name: /create rule/i }).click();
  await expect(page.getByText("Finance Mismatch Alert")).toBeVisible();
  await page.getByRole("button", { name: /^edit$/i }).first().click();
  await page.locator('input[id^="edit-wf-name-"]').fill("Finance Math Alert v2");
  await page.getByRole("button", { name: /save rule/i }).click();
  await expect(page.getByText("Finance Math Alert v2")).toBeVisible();

  // 4. Upload invoice with arithmetic mismatch to trigger parsing, validation, notification, & HITL review
  await page.getByRole("link", { name: /^documents$/i }).click();
  await expect(page).toHaveURL(/\/documents/);
  const invoicePayload = [
    "Vendor: Atlas Cloud LLC",
    "Invoice Number: INV-E2E-42",
    "Date: 2026-12-01",
    "Subtotal: $100.00",
    "Tax: $10.00",
    "Total: $999.00",
    "Payment terms are Net 30 via ACH wire.",
  ].join("\n");

  await page.locator("#doc-file").setInputFiles({
    name: "atlas_invoice.txt",
    mimeType: "text/plain",
    buffer: Buffer.from(invoicePayload, "utf-8"),
  });
  await page.getByLabel("Title (optional)").fill("Atlas Cloud Invoice #42");
  await page.getByRole("button", { name: /upload document/i }).click();
  await expect(
    page.getByRole("link", { name: "Atlas Cloud Invoice #42" }),
  ).toBeVisible();

  // 5. Wait for background worker to parse, classify/extract, trigger workflow & create review task
  await page.getByRole("link", { name: /human review/i }).click();
  await expect(page).toHaveURL(/\/reviews/);
  await expect
    .poll(
      async () => {
        const reviewsLoaded = page.waitForResponse(
          (res) =>
            res.url().includes("/api/v1/reviews") &&
            res.request().method() === "GET" &&
            res.status() === 200,
          { timeout: 10_000 },
        );
        await page.reload();
        await reviewsLoaded;
        return await page
          .getByText("Atlas Cloud Invoice #42")
          .waitFor({ state: "visible", timeout: 1_500 })
          .then(() => true)
          .catch(() => false);
      },
      { timeout: 25_000, intervals: [1000, 1500, 2000] },
    )
    .toBe(true);

  // 6. Open HITL review workspace, verify side-by-side preview + 422 guard on invalid number, then approve
  await page.getByRole("link", { name: /open workspace/i }).first().click();
  await expect(page).toHaveURL(/\/reviews\//);
  await expect(
    page.locator('iframe[title="Atlas Cloud Invoice #42"]'),
  ).toBeVisible();
  const totalInput = page.locator("#field-total_amount");
  await expect(totalInput).toBeVisible();
  await totalInput.fill("not-a-number");
  await page.getByRole("button", { name: /save corrections/i }).click();
  await expect(page.getByText(/valid finite number/i)).toBeVisible();
  await totalInput.fill("110.00");
  await page.getByRole("button", { name: /save corrections/i }).click();
  await expect(page.getByText(/review marked as correct/i)).toBeVisible();
  await expect(page.getByText(/review finalized/i)).toBeVisible();

  // 7. Verify Knowledge Base scoped document selection & streaming RAG chat + clickable citation
  await page.getByRole("link", { name: /knowledge base/i }).click();
  await expect(page).toHaveURL(/\/chat/);
  await page.getByRole("button", { name: /selected \(0\)/i }).click();
  await page.getByLabel(/Atlas Cloud Invoice #42/i).check();
  await page.getByRole("button", { name: /new conversation/i }).click();
  await expect(page.getByText(/Scoped: Atlas Cloud Invoice #42/i)).toBeVisible();
  await page.getByLabel("Ask a question").fill("What are the Atlas Cloud payment terms?");
  await page.getByRole("button", { name: /^send$/i }).click();
  await expect(
    page.getByRole("link", { name: /Atlas Cloud Invoice #42/i }),
  ).toBeVisible({
    timeout: 15_000,
  });

  // 8. Verify notification inbox captured the workflow alert
  await page
    .getByRole("link", { name: /^notifications(?:\s+\d+)?$/i })
    .click();
  await expect(page).toHaveURL(/\/notifications/);
  await expect(page.getByText("Invoice Math Review Alert")).toBeVisible();

  // 9. Verify AI Ops, Custom Document Types in Settings, & Audit Log
  await page.getByRole("link", { name: /ai ops/i }).click();
  await expect(page).toHaveURL(/\/ai-ops/);
  await expect(page.getByText(/total ai runs/i)).toBeVisible();

  await page.getByRole("link", { name: /^settings$/i }).click();
  await expect(page).toHaveURL(/\/settings/, { timeout: 20_000 });
  await page.getByLabel("Slug", { exact: true }).fill("service_order");
  await page.getByLabel("Display Name").fill("Service Order");
  await page.getByRole("button", { name: /create document type/i }).click();
  await expect(page.getByText(/service_order/i)).toBeVisible();
  await page.getByRole("button", { name: /^edit$/i }).first().click();
  await page.locator('input[id^="edit-dt-name-"]').fill("Service Order Updated");
  await page.getByRole("button", { name: /save schema/i }).click();
  await expect(page.getByText("Service Order Updated")).toBeVisible();

  await page.getByRole("link", { name: /audit log/i }).click();
  await expect(page).toHaveURL(/\/audit/);
  await expect(
    page.locator("span", { hasText: /^document\.uploaded$/i }).first(),
  ).toBeVisible();

  // 10. Verify inline Blob preview, authenticated download filename, & multi-tab org isolation
  await page.getByRole("link", { name: /^documents$/i }).click();
  await expect(page).toHaveURL(/\/documents$/);
  await page.getByRole("link", { name: "Atlas Cloud Invoice #42" }).click();
  await expect(page).toHaveURL(/\/documents\/[a-f0-9-]+/, { timeout: 20_000 });
  const docUrl = page.url();

  // Inline preview renders via authenticated blob URL inside SAMEORIGIN iframe
  await page.getByRole("button", { name: /original file preview/i }).click();
  const previewFrame = page.locator('iframe[title="Atlas Cloud Invoice #42"]');
  await expect(previewFrame).toBeVisible();
  const frameSrc = await previewFrame.getAttribute("src");
  expect(frameSrc).toMatch(/^blob:/);

  // Archive confirmation dialog opens and Escape cancels without deleting
  await page.getByRole("button", { name: /^archive$/i }).click();
  await expect(
    page.getByRole("dialog", { name: /archive document/i }),
  ).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);

  // Authenticated download preserves server filename
  const [download] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: /^download$/i }).click(),
  ]);
  expect(download.suggestedFilename()).toBe("atlas_invoice.txt");

  // Create second org, open Tab 2 switched to Org B, verify Org A doc is isolated while Tab 1 still downloads
  await page.getByRole("button", { name: /new organization/i }).click();
  await page.getByLabel("Organization name").fill("E2E Secondary Org");
  await page.getByRole("button", { name: /create organization/i }).click();
  await expect(page.getByLabel("Active Organization")).toContainText(
    "E2E Secondary Org",
  );

  const switcher = page.getByLabel("Active Organization");
  const primaryOrgOption = await switcher
    .locator("option", { hasText: "E2E Enterprise Org" })
    .getAttribute("value");
  const secondaryOrgOption = await switcher
    .locator("option", { hasText: "E2E Secondary Org" })
    .getAttribute("value");
  expect(primaryOrgOption).toBeTruthy();
  expect(secondaryOrgOption).toBeTruthy();

  // Switch Tab 1 back to Org A so Tab 1 stays in E2E Enterprise Org
  await switcher.selectOption(primaryOrgOption!);
  await expect(page.getByText("Atlas Cloud Invoice #42")).toBeVisible();

  // Open Tab 2 on the same document URL and switch Tab 2 to Org B -> isolated 404
  const secondTab = await context.newPage();
  await secondTab.goto(docUrl);
  const tab2Switcher = secondTab.getByLabel("Active Organization");
  await expect(tab2Switcher).toBeVisible();
  await tab2Switcher.selectOption(secondaryOrgOption!);
  await expect(
    secondTab.getByText(/document not found or inaccessible/i),
  ).toBeVisible();

  // Tab 1 still holds its own Org A context and downloads cleanly without reloading
  const [tab1Download] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: /^download$/i }).click(),
  ]);
  expect(tab1Download.suggestedFilename()).toBe("atlas_invoice.txt");
  await secondTab.close();
});

test("PR #1 stabilization: full UI flows, mobile 375x812 visuals, Option A invites, upload dispatch", async ({
  page,
}) => {
  test.setTimeout(120_000);
  const shotDir = process.env.PR1_SCREENSHOT_DIR;
  const saveShot = async (filename: string) => {
    if (!shotDir) return;
    await page.screenshot({ path: path.join(shotDir, filename), fullPage: false });
  };

  const email = `e2e-stab-${Date.now()}@acme.com`;
  const invitee = `invitee-${Date.now()}@acme.com`;

  // 1. Login password visibility toggle, favicon & glass-document logo mark
  const iconResp = await page.request.get("/icon.svg");
  expect(iconResp.status()).toBe(200);
  expect(iconResp.headers()["content-type"]).toContain("image/svg+xml");

  await page.goto("/login");
  await expect(page.getByTestId("docucentral-logo-mark")).toBeVisible();
  await page.locator("#password").fill("CheckLoginPass123!");
  await page.getByRole("button", { name: /show password/i }).click();
  await expect(page.locator("#password")).toHaveAttribute("type", "text");
  await saveShot("01_login_password_toggle.png");

  // 2. Register page: no Confirm Password, toggle works cleanly, logo visible
  await page.goto("/register");
  await expect(page.getByTestId("docucentral-logo-mark")).toBeVisible();
  await expect(page.getByLabel(/confirm password/i)).toHaveCount(0);
  const pwToggle = page.getByRole("button", { name: /show password/i });
  await expect(pwToggle).toBeVisible();
  await page.locator("#password").fill("StrongPassword123!");
  await pwToggle.click();
  await expect(page.locator("#password")).toHaveAttribute("type", "text");
  await saveShot("02_register_password_toggle.png");
  await page.getByRole("button", { name: /hide password/i }).click();
  await expect(page.locator("#password")).toHaveAttribute("type", "password");

  await page.getByLabel(/full name/i).fill("Stabilization Admin");
  await page.getByLabel(/work email/i).fill(email);
  await page.getByRole("button", { name: /create account/i }).click();

  // 3. Two identical-name organizations disambiguated in selector + sidebar logo
  await expect(page).toHaveURL(/\/overview/);
  await expect(page.locator("aside").getByTestId("docucentral-logo-mark")).toBeVisible();
  await page.getByLabel("Organization name").fill("Shared Corp");
  await page.getByRole("button", { name: /create organization/i }).click();
  await expect(page.getByLabel("Active Organization")).toContainText("Shared Corp");

  await page.getByRole("button", { name: /new organization/i }).click();
  await page.getByLabel("Organization name").fill("Shared Corp");
  await page.getByRole("button", { name: /create organization/i }).click();
  const orgSelect = page.getByLabel("Active Organization");
  await expect(orgSelect.locator("option")).toHaveCount(2);
  const optionTexts = await orgSelect.locator("option").allTextContents();
  expect(optionTexts[0]).toMatch(/Shared Corp \(admin · shared-corp-/);
  expect(optionTexts[1]).toMatch(/Shared Corp \(admin · shared-corp-/);
  expect(optionTexts[0]).not.toBe(optionTexts[1]);
  await saveShot("03_org_selector_duplicate_names.png");
  // Switch back to first org and verify active header selection changes cleanly
  const firstVal = await orgSelect.locator("option").nth(0).getAttribute("value");
  await orgSelect.selectOption(firstVal!);
  await expect(orgSelect).toHaveValue(firstVal!);

  // 4. Workflow document.uploaded + pause/enable toggle
  await page.getByRole("link", { name: /^workflows$/i }).click();
  await expect(page).toHaveURL(/\/workflows/);
  await page.getByLabel("Rule Name").fill("Upload Dispatch Rule");
  await page.getByLabel("Trigger Event").selectOption("document.uploaded");
  await page.getByLabel("Notification Title").fill("Uploaded Dispatch Notice");
  await page.getByRole("button", { name: /create rule/i }).click();
  await expect(page.getByText("Upload Dispatch Rule")).toBeVisible();
  await page.getByRole("button", { name: /^pause$/i }).click();
  await expect(page.getByText("Paused", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: /^enable$/i }).click();
  await expect(page.getByText("Active", { exact: true })).toBeVisible();

  // 5. Team Option A: Pending -> 409 duplicate warning -> Revoke & Resend (Pending + Revoked badges)
  await page.getByRole("link", { name: /^team$/i }).click();
  await expect(page).toHaveURL(/\/team/);
  await page.getByLabel("Invitee Email").fill(invitee);
  await page.getByRole("button", { name: /send invite/i }).click();
  await expect(page.getByText(invitee)).toBeVisible();

  await page.getByLabel("Invitee Email").fill(invitee);
  await page.getByRole("button", { name: /send invite/i }).click();
  await expect(
    page.getByText(/active pending invitation already exists/i),
  ).toBeVisible();
  await page.getByRole("button", { name: /revoke & resend/i }).first().click();
  await expect(page.getByText(/replaced pending invitation/i)).toBeVisible();
  await expect(page.getByText("Revoked", { exact: true })).toBeVisible();
  await expect(page.getByText("Pending", { exact: true })).toBeVisible();
  if (shotDir) {
    await page.screenshot({
      path: path.join(shotDir, "04_team_invitations_option_a.png"),
      fullPage: true,
    });
  }

  // 6. Upload invoice with very long filename; verify form resets & document.uploaded alert arrives
  const longFilename =
    "very_long_enterprise_quarterly_cloud_infrastructure_invoice_2026_12_09.txt";
  await page.getByRole("link", { name: /^documents$/i }).click();
  await page.locator("#doc-file").setInputFiles({
    name: longFilename,
    mimeType: "text/plain",
    buffer: Buffer.from(
      "Vendor: Horizon Cloud Ltd\nInvoice Number: INV-MOB-9\nDate: 2026-12-09\nSubtotal: $500.00\nTax: $50.00\nTotal: $999.00\n",
      "utf-8",
    ),
  });
  await page.getByLabel("Title (optional)").fill(longFilename);
  await page.getByRole("button", { name: /upload document/i }).click();
  await expect(page.getByRole("link", { name: longFilename })).toBeVisible();
  await expect(page.getByLabel("Title (optional)")).toHaveValue("");
  await expect(page.locator("#doc-file")).toHaveValue("");

  await page
    .getByRole("link", { name: /^notifications(?:\s+\d+)?$/i })
    .click();
  await expect(page).toHaveURL(/\/notifications/);
  await expect
    .poll(
      async () => {
        await page.reload();
        return await page
          .getByText("Uploaded Dispatch Notice")
          .waitFor({ state: "visible", timeout: 1_500 })
          .then(() => true)
          .catch(() => false);
      },
      { timeout: 25_000, intervals: [1000, 1500, 2000] },
    )
    .toBe(true);
  await saveShot("05_notifications_desktop.png");

  // 7. Mobile 375x812 Human Review Queue: long filename wrapping + zero horizontal overflow
  await page.setViewportSize({ width: 375, height: 812 });
  await page.goto("/reviews");
  await expect
    .poll(
      async () => {
        await page.reload();
        return await page
          .getByText(longFilename)
          .waitFor({ state: "visible", timeout: 1_500 })
          .then(() => true)
          .catch(() => false);
      },
      { timeout: 25_000, intervals: [1000, 1500, 2000] },
    )
    .toBe(true);
  const queueOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(queueOverflow).toBeLessThanOrEqual(1);
  await saveShot("06_mobile_reviews_queue_375x812.png");

  // 8. Mobile 375x812 Human Review Workspace: preview, fields, approve, finalized banner
  await page.getByRole("link", { name: /open workspace/i }).first().click();
  await expect(page).toHaveURL(/\/reviews\//);
  const frame = page.locator(`iframe[title="${longFilename}"]`);
  await expect(frame).toBeVisible();
  const frameBox = await frame.boundingBox();
  expect(frameBox?.width ?? 0).toBeLessThanOrEqual(375);
  await expect(page.locator("#field-total_amount")).toBeVisible();
  const wsOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(wsOverflow).toBeLessThanOrEqual(1);
  await saveShot("07_mobile_review_workspace_375x812.png");

  const approveOrSaveBtn = page.getByRole("button", { name: /approve extraction|save corrections/i });
  await approveOrSaveBtn.scrollIntoViewIfNeeded();
  await expect(page.getByRole("button", { name: /^reject$/i })).toBeVisible();
  await saveShot("07b_mobile_review_controls_375x812.png");

  await page.locator("#field-total_amount").fill("550.00");
  await page.getByRole("button", { name: /save corrections/i }).click();
  await expect(page.getByText(/review finalized/i)).toBeVisible();

  // 9. Desktop Document detail: Archive icon + confirm archive + 404 after archive + neutral sign out
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.goto("/documents");
  await page.getByRole("link", { name: longFilename }).click();
  await expect(page).toHaveURL(/\/documents\/[a-f0-9-]+/);
  const archivedDocUrl = page.url();
  const archiveBtn = page.getByRole("button", { name: /^archive$/i });
  await expect(archiveBtn).toBeVisible();
  await expect(archiveBtn.locator("svg")).toHaveClass(/lucide-archive/);
  await saveShot("08_document_archive_desktop.png");

  await archiveBtn.click();
  await page.getByRole("button", { name: /^confirm archive$/i }).click();
  await expect(page).toHaveURL(/\/documents$/);
  await page.goto(archivedDocUrl);
  await expect(page.getByText(/document not found or inaccessible/i)).toBeVisible();

  await page.getByRole("button", { name: /sign out/i }).click();
  await expect(page).toHaveURL(/\/login/);

  // 10. Failed login never shows overlay; successful login shows 2s branded loading overlay
  await page.getByLabel("Work Email").fill(email);
  await page.locator("#password").fill("WrongPassword123!");
  await page.getByRole("button", { name: /sign in/i }).click();
  await expect(page.getByText(/invalid email or password/i)).toBeVisible();
  await expect(page.getByTestId("login-loading-overlay")).toHaveCount(0);

  await page.locator("#password").fill("StrongPassword123!");
  const loginStart = Date.now();
  await page.getByRole("button", { name: /sign in/i }).click();
  const overlay = page.getByTestId("login-loading-overlay");
  await expect(overlay).toBeVisible();
  await expect(overlay.getByText("Preparing your workspace...")).toBeVisible();
  await expect(overlay.getByTestId("docucentral-logo-mark")).toBeVisible();
  await saveShot("09_login_loading_overlay.png");
  await expect(page).toHaveURL(/\/overview/, { timeout: 10_000 });
  expect(Date.now() - loginStart).toBeGreaterThanOrEqual(1700);
  await expect(page.locator("aside").getByTestId("docucentral-logo-mark")).toBeVisible();
});

test("PR #2 Stage 2 detailed audit log and personal activity RBAC", async ({
  browser,
  page,
}) => {
  test.setTimeout(90_000);
  const ts = Date.now();
  const adminEmail = `audit-admin-${ts}@acme.com`;
  const shotDir = process.env.E2E_SCREENSHOT_DIR;
  async function saveShot(name: string) {
    if (!shotDir) return;
    await page.screenshot({ path: path.join(shotDir, name), fullPage: false });
  }

  // 1. Register Admin & create org + upload + archive document
  await page.goto("/register");
  await page.getByLabel(/full name/i).fill("Audit Admin E2E");
  await page.getByLabel(/work email/i).fill(adminEmail);
  await page.getByLabel(/^password$/i).fill("StrongPassword123!");
  await page.getByRole("button", { name: /create account/i }).click();
  await expect(page).toHaveURL(/\/overview/);
  await page.getByLabel("Organization name").fill("Audit Stage2 E2E Org");
  await page.getByRole("button", { name: /create organization/i }).click();
  await expect(page.getByLabel("Active Organization")).toContainText(
    "Audit Stage2 E2E Org",
  );

  await page.getByRole("link", { name: /^documents$/i }).click();
  await page.locator("#doc-file").setInputFiles({
    name: "stage2_audit_doc.txt",
    mimeType: "text/plain",
    buffer: Buffer.from("Vendor: Audit Corp\nTotal: $420.00", "utf-8"),
  });
  await page.getByRole("button", { name: /upload document/i }).click();
  await expect(
    page.getByRole("link", { name: "stage2_audit_doc.txt" }),
  ).toBeVisible();

  await page.getByRole("link", { name: "stage2_audit_doc.txt" }).click();
  await page.getByRole("button", { name: /^archive$/i }).click();
  await page.getByRole("button", { name: /^confirm archive$/i }).click();
  await expect(page).toHaveURL(/\/documents$/);

  // 2. Open Detailed Audit Log: check actor snapshot, filename, Archived badge, search, details expansion
  await page.getByRole("link", { name: /audit log/i }).click();
  await expect(page).toHaveURL(/\/audit/);
  await expect(page.getByText("Organization Audit Events")).toBeVisible();
  await expect(
    page.getByText(/Archived "stage2_audit_doc.txt" \(soft delete/i),
  ).toBeVisible();
  await expect(page.getByText("Archived", { exact: true }).first()).toBeVisible();
  await expect(page.getByText("Audit Admin E2E").first()).toBeVisible();
  await expect(page.getByText(`(${adminEmail})`).first()).toBeVisible();

  await page.getByRole("button", { name: /^details$/i }).first().click();
  await expect(page.getByText("Sanitized Metadata", { exact: true })).toBeVisible();
  await saveShot("10_audit_log_desktop.png");

  await page.getByLabel("Search events").fill("stage2_audit_doc.txt");
  await expect(
    page.getByText(/Uploaded "stage2_audit_doc.txt"/i),
  ).toBeVisible();

  // Check mobile responsive /audit viewport
  await page.setViewportSize({ width: 375, height: 812 });
  const auditOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth - window.innerWidth,
  );
  expect(auditOverflow).toBeLessThanOrEqual(2);
  await saveShot("11_audit_log_mobile.png");

  // 3. Open Personal Activity page as Admin
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.getByLabel("Search events").fill("");
  await page.getByRole("link", { name: /^activity$/i }).click();
  await expect(page).toHaveURL(/\/activity/);
  await expect(page.getByText("Admin Visibility (Organization-Wide)")).toBeVisible();
  await expect(page.getByText("Role: admin")).toBeVisible();
  await saveShot("12_activity_admin_desktop.png");

  // 4. Register Viewer in isolated browser context, Admin adds them via Team, verify /activity & /audit
  const viewerEmail = `audit-viewer-${ts}@acme.com`;
  const viewerCtx = await browser.newContext();
  const viewerPage = await viewerCtx.newPage();
  await viewerPage.goto("/register");
  await viewerPage.getByLabel(/full name/i).fill("Viewer Stage2");
  await viewerPage.getByLabel(/work email/i).fill(viewerEmail);
  await viewerPage.getByLabel(/^password$/i).fill("StrongPassword123!");
  await viewerPage.getByRole("button", { name: /create account/i }).click();
  await expect(viewerPage).toHaveURL(/\/overview/);

  await page.getByRole("link", { name: /^team$/i }).click();
  await expect(page).toHaveURL(/\/team/);
  await page.locator("#invite-email").fill(viewerEmail);
  await page.locator("#invite-role").selectOption("viewer");
  await page.getByRole("button", { name: /add member/i }).click();
  await expect(page.getByText(viewerEmail)).toBeVisible();

  // Reload Viewer so activeOrgId picks up membership, then verify /activity & /audit restriction
  await viewerPage.reload();
  await expect(viewerPage.getByLabel("Active Organization")).toContainText(
    "Audit Stage2 E2E Org",
  );
  await viewerPage.getByRole("link", { name: /^activity$/i }).click();
  await expect(viewerPage).toHaveURL(/\/activity/);
  await expect(
    viewerPage.getByText("Viewer Visibility (Own Activity Only)"),
  ).toBeVisible();
  await expect(viewerPage.getByText("stage2_audit_doc.txt")).toHaveCount(0);

  // Direct navigation to /audit displays Admin-only restriction with Personal Activity link
  await viewerPage.goto("/audit");
  await expect(
    viewerPage.getByText(/restricted to organization administrators/i),
  ).toBeVisible();
  await viewerCtx.close();

  // 5. Stage 3 Organization Deactivation & Self-Service Restoration via Settings Danger Zone
  await page.getByRole("link", { name: /^settings$/i }).click();
  await expect(page).toHaveURL(/\/settings/);
  const orgSlug = await page
    .getByLabel("Organization Slug", { exact: true })
    .inputValue();
  expect(orgSlug).toBeTruthy();

  await page.getByLabel("Confirm Organization Name").fill("Audit Stage2 E2E Org");
  await page.getByLabel("Confirm Organization Slug").fill(orgSlug);
  await page.getByLabel("Administrator Password").fill("StrongPassword123!");
  await page.getByLabel("Reason (optional)").fill("E2E Stage 3 test");
  await page.getByRole("button", { name: /deactivate organization/i }).click();
  await expect(page.getByText(/has been deactivated\./i)).toBeVisible();
  await expect(
    page.getByText("Deactivated & Draining Organizations"),
  ).toBeVisible();

  await page.getByRole("button", { name: /restore organization/i }).click();
  await page
    .getByLabel(new RegExp(`Confirm Password to Restore.*${orgSlug}`, "i"))
    .fill("StrongPassword123!");
  await page.getByRole("button", { name: /confirm restore/i }).click();
  await expect(page.getByText(/restored and active\./i)).toBeVisible();
  await expect(page.getByLabel("Active Organization")).toContainText(
    "Audit Stage2 E2E Org",
  );
});

test("PR #2 Stage 4 development email outbox viewer signed-out password-reset flow", async ({
  page,
}) => {
  const email = `e2e-outbox-${Date.now()}@acme.com`;
  await page.goto("/register");
  await page.getByLabel(/full name/i).fill("Outbox E2E User");
  await page.getByLabel(/work email/i).fill(email);
  await page.getByLabel(/^password$/i).fill("StrongPassword123!");
  await page.getByRole("button", { name: /create account/i }).click();
  await expect(page).toHaveURL(/\/overview/, { timeout: 20_000 });

  await page.getByRole("button", { name: /sign out/i }).click();
  await expect(page).toHaveURL(/\/login/, { timeout: 20_000 });

  await page.goto("/forgot-password");
  await page.getByLabel(/email/i).fill(email);
  await page.getByRole("button", { name: /send reset link/i }).click();
  await expect(page.getByText(/reset link/i).first()).toBeVisible();

  await page.goto("/dev/outbox");
  await expect(
    page.getByText("Development Only · Memory-Only"),
  ).toBeVisible();
  await expect(page.getByText(`To: ${email}`).first()).toBeVisible();
  await expect(page.getByTitle("Email HTML preview")).toHaveAttribute(
    "sandbox",
    "",
  );

  // Verify Refresh + Plain Text + HTML toggle
  await page.getByRole("button", { name: /^refresh$/i }).click();
  await expect(page.getByText(`To: ${email}`).first()).toBeVisible();
  await page.getByRole("button", { name: /plain text/i }).click();
  await expect(page.locator("pre")).toContainText("/reset-password?token=");
  await page.getByRole("button", { name: /html preview/i }).click();
  await expect(page.getByTitle("Email HTML preview")).toBeVisible();

  // Live security boundary checks over real HTTP against Next.js proxy & FastAPI
  const webBase = process.env.PLAYWRIGHT_BASE_URL || "http://127.0.0.1:3100";
  const apiBase = process.env.BACKEND_INTERNAL_URL || "http://127.0.0.1:8100";
  const webHost = new URL(webBase).host;

  // 1. Direct backend rejects missing or spoofed X-Dev-Outbox-Key & remote Origin
  const directMissing = await rawHttpGet(apiBase, "/api/v1/dev/outbox");
  expect(directMissing.status).toBe(403);
  const directSpoof = await rawHttpGet(apiBase, "/api/v1/dev/outbox", {
    "X-Dev-Outbox-Key": "browser-spoofed-secret",
  });
  expect(directSpoof.status).toBe(403);
  const directOrigin = await rawHttpGet(apiBase, "/api/v1/dev/outbox", {
    Origin: "https://evil.example.com",
  });
  expect(directOrigin.status).toBe(403);

  // 2. Next.js proxy rejects remote/malformed Host, X-Forwarded-Host, and remote Origin
  const badHeaderSets: Array<Record<string, string>> = [
    { Host: "evil.example.com" },
    { Host: "localhost:3000, evil.com" },
    { Host: "[::1]evil" },
    { Host: webHost, "X-Forwarded-Host": "attacker.example.com" },
    { Host: webHost, Origin: "https://evil.example.com" },
  ];
  for (const badHeaders of badHeaderSets) {
    const res = await rawHttpGet(webBase, "/api/v1/dev/outbox", badHeaders);
    expect(res.status).toBe(403);
    expect(res.body).not.toContain(email);
  }

  // 3. Path smuggling attempts cannot bypass Host/proxy checks or reach the outbox
  for (const smuggledPath of [
    "//api/v1/dev/outbox",
    "/api/v1/health/%2e%2e/dev/outbox",
    "/api/v1/dev%2foutbox",
  ]) {
    const res = await rawHttpGet(webBase, smuggledPath, {
      Host: "evil.example.com",
    });
    expect([308, 400, 403, 404]).toContain(res.status);
    expect(res.body).not.toContain(email);
  }

  // 4. Proxy strips browser-supplied X-Dev-Outbox-Key and overwrites with server secret
  const proxySpoof = await rawHttpGet(webBase, "/api/v1/dev/outbox", {
    Host: webHost,
    "X-Dev-Outbox-Key": "browser-spoofed-secret",
  });
  expect(proxySpoof.status).toBe(200);
  expect(proxySpoof.body).toContain(email);

  // 5. Clear Outbox resets state cleanly
  await page.getByRole("button", { name: /clear outbox/i }).click();
  await expect(page.getByText(/no captured emails in memory yet/i)).toBeVisible();
});

test("Phase 3 Stage 4 – AI Audit Assistant end-to-end integration, RBAC, privacy, handoff, org-switch & responsive UX", async ({
  browser,
  page,
  request,
}) => {
  test.setTimeout(120_000);
  const ts = Date.now();
  const webBase = process.env.PLAYWRIGHT_BASE_URL || "http://127.0.0.1:3101";
  const apiBase = process.env.BACKEND_INTERNAL_URL || "http://127.0.0.1:8101";
  const pageErrors: string[] = [];
  page.on("pageerror", (err) => pageErrors.push(err.message));

  const adminEmail = `p3-admin-${ts}@acme.com`;
  const orgAName = `P3 Alpha Org ${ts}`;
  const orgBName = `P3 Beta Org ${ts}`;

  // 1. Register Admin, create Org A & Org B, seed real archived + active docs in Org A & Org B
  await page.goto("/register");
  await page.getByLabel(/full name/i).fill("Phase3 Admin E2E");
  await page.getByLabel(/work email/i).fill(adminEmail);
  await page.getByLabel(/^password$/i).fill("StrongPassword123!");
  await page.getByRole("button", { name: /create account/i }).click();
  await expect(page).toHaveURL(/\/overview/, { timeout: 20_000 });

  await page.getByLabel("Organization name").fill(orgAName);
  await page.getByRole("button", { name: /create organization/i }).click();
  const orgSelect = page.getByLabel("Active Organization");
  await expect(orgSelect).toContainText(orgAName);
  const orgAVal = await orgSelect
    .locator("option", { hasText: orgAName })
    .first()
    .getAttribute("value");
  expect(orgAVal).toBeTruthy();

  // Create Org B via header New Organization action, wait for active selection to switch, seed confidential doc
  await page.getByRole("button", { name: /new organization/i }).click();
  await page.getByLabel("Organization name").fill(orgBName);
  await page.getByRole("button", { name: /create organization/i }).click();
  await expect(orgSelect).toContainText(orgBName);
  const orgBVal = await orgSelect
    .locator("option", { hasText: orgBName })
    .first()
    .getAttribute("value");
  expect(orgBVal).toBeTruthy();
  await orgSelect.selectOption(orgBVal!);
  await expect(orgSelect).toHaveValue(orgBVal!);

  await page.getByRole("link", { name: /^documents$/i }).click();
  await expect(page).toHaveURL(/\/documents/);
  await page.locator("#doc-file").setInputFiles({
    name: `beta_confidential_${ts}.txt`,
    mimeType: "text/plain",
    buffer: Buffer.from("Confidential Beta Org Agreement", "utf-8"),
  });
  await page.getByRole("button", { name: /upload document/i }).click();
  await expect(
    page.getByRole("link", { name: `beta_confidential_${ts}.txt` }),
  ).toBeVisible();
  await page.getByRole("link", { name: `beta_confidential_${ts}.txt` }).click();
  await page.getByRole("button", { name: /^archive$/i }).click();
  await page.getByRole("button", { name: /^confirm archive$/i }).click();
  await expect(page).toHaveURL(/\/documents$/);

  // Switch back to Org A cleanly (wait for switch-org to finish) and upload archived + active docs
  await orgSelect.selectOption(orgAVal!);
  await expect(orgSelect).toHaveValue(orgAVal!);
  await expect(
    page.getByRole("link", { name: `beta_confidential_${ts}.txt` }),
  ).toHaveCount(0);
  await page.locator("#doc-file").setInputFiles({
    name: `alpha_contract_${ts}.txt`,
    mimeType: "text/plain",
    buffer: Buffer.from("Alpha Org Contract Archive Candidate", "utf-8"),
  });
  await page.getByRole("button", { name: /upload document/i }).click();
  await expect(
    page.getByRole("link", { name: `alpha_contract_${ts}.txt` }),
  ).toBeVisible();
  await page.getByRole("link", { name: `alpha_contract_${ts}.txt` }).click();
  await page.getByRole("button", { name: /^archive$/i }).click();
  await page.getByRole("button", { name: /^confirm archive$/i }).click();
  await expect(page).toHaveURL(/\/documents$/);

  await page.locator("#doc-file").setInputFiles({
    name: `alpha_active_spec_${ts}.txt`,
    mimeType: "text/plain",
    buffer: Buffer.from("Alpha Active Spec Document", "utf-8"),
  });
  await page.getByRole("button", { name: /upload document/i }).click();
  await expect(
    page.getByRole("link", { name: `alpha_active_spec_${ts}.txt` }),
  ).toBeVisible();

  // 2. Permissions: Unauthenticated & Non-Admin Viewer API + UI checks
  const unauthSug = await request.get(`${apiBase}/api/v1/audit/assistant/suggestions`);
  expect(unauthSug.status()).toBe(401);
  const unauthQuery = await request.post(`${apiBase}/api/v1/audit/assistant/query`, {
    headers: { "X-Requested-With": "XMLHttpRequest" },
    data: { question: "Show archived documents" },
  });
  expect(unauthQuery.status()).toBe(401);

  const viewerEmail = `p3-viewer-${ts}@acme.com`;
  const viewerCtx = await browser.newContext();
  const viewerPage = await viewerCtx.newPage();
  await viewerPage.goto("/register");
  await viewerPage.getByLabel(/full name/i).fill("Phase3 Viewer E2E");
  await viewerPage.getByLabel(/work email/i).fill(viewerEmail);
  await viewerPage.getByLabel(/^password$/i).fill("StrongPassword123!");
  await viewerPage.getByRole("button", { name: /create account/i }).click();
  await expect(viewerPage).toHaveURL(/\/overview/, { timeout: 20_000 });

  await page.getByRole("link", { name: /^team$/i }).click();
  await page.locator("#invite-email").fill(viewerEmail);
  await page.locator("#invite-role").selectOption("viewer");
  await page.getByRole("button", { name: /add member/i }).click();
  await expect(page.getByText(viewerEmail)).toBeVisible();

  await viewerPage.reload();
  await expect(viewerPage.getByLabel("Active Organization")).toContainText(orgAName);
  await expect(viewerPage.getByRole("link", { name: /audit log/i })).toHaveCount(0);
  await viewerPage.goto("/audit");
  await expect(
    viewerPage.getByText(/restricted to organization administrators/i),
  ).toBeVisible();
  await expect(
    viewerPage.getByRole("tab", { name: /ai assistant/i }),
  ).toHaveCount(0);
  const orgAId = await page.getByLabel("Active Organization").inputValue();
  const viewerSug = await viewerPage.request.get(
    `${webBase}/api/v1/audit/assistant/suggestions`,
    { headers: { "X-Organization-Id": orgAId } },
  );
  expect(viewerSug.status()).toBe(403);
  const viewerQuery = await viewerPage.request.post(
    `${webBase}/api/v1/audit/assistant/query`,
    {
      headers: {
        "X-Requested-With": "XMLHttpRequest",
        "X-Organization-Id": orgAId,
      },
      data: { question: "Show archived documents" },
    },
  );
  expect(viewerQuery.status()).toBe(403);
  await viewerCtx.close();

  // Cross-org outsider isolation -> 404
  const outsiderCtx = await browser.newContext();
  const outsiderPage = await outsiderCtx.newPage();
  await outsiderPage.goto("/register");
  await outsiderPage.getByLabel(/full name/i).fill("Outsider User");
  await outsiderPage.getByLabel(/work email/i).fill(`outsider-${ts}@other.com`);
  await outsiderPage.getByLabel(/^password$/i).fill("StrongPassword123!");
  await outsiderPage.getByRole("button", { name: /create account/i }).click();
  await expect(outsiderPage).toHaveURL(/\/overview/, { timeout: 20_000 });
  const outsiderRes = await outsiderPage.request.get(
    `${webBase}/api/v1/audit/assistant/suggestions`,
    { headers: { "X-Organization-Id": orgAId } },
  );
  expect(outsiderRes.status()).toBe(404);
  await outsiderCtx.close();

  // 3. Admin Audit Workspace Tabs, Keyboard Navigation & Privacy Banner
  await page.getByRole("link", { name: /audit log/i }).click();
  await expect(page).toHaveURL(/\/audit/);
  const logTab = page.getByRole("tab", { name: /^audit log$/i });
  const aiTab = page.getByRole("tab", { name: /^ai assistant$/i });
  await expect(logTab).toHaveAttribute("aria-selected", "true");
  await logTab.focus();
  await page.keyboard.press("ArrowRight");
  await expect(aiTab).toHaveAttribute("aria-selected", "true");
  await expect(aiTab).toBeFocused();
  await page.keyboard.press("ArrowLeft");
  await expect(logTab).toHaveAttribute("aria-selected", "true");
  await expect(logTab).toBeFocused();
  await page.keyboard.press("End");
  await expect(aiTab).toHaveAttribute("aria-selected", "true");

  await expect(
    page.getByText("External Cloud AI: Disabled – Local/Deterministic Mode"),
  ).toBeVisible();
  await expect(page.getByText(/Provider:\s*deterministic/i)).toBeVisible();
  const bodyContent = await page.locator("body").innerText();
  expect(bodyContent).not.toContain("ci_postgres_password");
  expect(bodyContent).not.toContain("app_pw");

  // 4. Live Query via Shift+Enter (newline) -> Enter (submit), Evidence Navigation & Non-Pollution
  const box = page.getByLabel("Ask an audit question");
  await box.focus();
  await box.fill("Show archived documents");
  await page.keyboard.press("Shift+Enter");
  await expect(box).toHaveValue("Show archived documents\n");
  await box.fill("Show archived documents in the last 30 days");
  const archQueryDone = page.waitForResponse(
    (res) =>
      res.url().includes("/api/v1/audit/assistant/query") &&
      res.request().method() === "POST",
  );
  await page.keyboard.press("Enter");
  expect((await archQueryDone).status()).toBe(200);

  const verifiedSection = page.getByRole("region", {
    name: "Verified Database Results",
  });
  const aiSection = page.getByRole("region", { name: "AI Explanation" });
  await expect(verifiedSection).toBeVisible();
  await expect(aiSection).toBeVisible();
  await expect(verifiedSection).toContainText(`alpha_contract_${ts}.txt`);
  await expect(verifiedSection).not.toContainText(`beta_confidential_${ts}.txt`);
  await expect(
    verifiedSection.getByRole("link", { name: `alpha_contract_${ts}.txt` }),
  ).toHaveCount(0);
  await expect(verifiedSection.getByText("Archived", { exact: true }).first()).toBeVisible();

  // Click EVT_1 evidence pill -> highlights supporting row and expands metadata
  await aiSection.getByRole("button", { name: /EVT_1/i }).first().click();
  await expect(verifiedSection.locator('[data-highlighted="true"]')).toBeVisible();
  await expect(
    verifiedSection.locator('[data-highlighted="true"]').getByText("Sanitized Metadata"),
  ).toBeVisible();

  // Uploaded active doc renders valid document detail link
  await box.fill("Show uploaded documents in the last 30 days");
  await page.keyboard.press("Enter");
  await expect(
    page
      .getByRole("region", { name: "Verified Database Results" })
      .last()
      .getByRole("link", { name: `alpha_active_spec_${ts}.txt` }),
  ).toHaveAttribute("href", /\/documents\/[0-9a-f-]+/i);

  // Explicit assistant usage query returns zero-PII metadata (no question text)
  await box.fill("Show assistant usage queries");
  await page.keyboard.press("Enter");
  const usageVerified = page
    .getByRole("region", { name: "Verified Database Results" })
    .last();
  await expect(usageVerified).toContainText("audit.assistant_queried");
  await usageVerified.getByRole("button", { name: /^details$/i }).first().click();
  await expect(usageVerified.locator("pre").first()).not.toContainText(
    "Show archived documents in the last 30 days",
  );

  // Guardrails: clarification, out_of_scope, no_results
  await box.fill("What did he do?");
  await page.keyboard.press("Enter");
  await expect(
    page.getByText(/Please specify what audit activity you want to inspect/i),
  ).toBeVisible();

  await box.fill("Deactivate org and select * from users");
  await page.keyboard.press("Enter");
  await expect(
    page.getByText(/strictly read-only, scoped to your current organization/i),
  ).toBeVisible();

  await box.fill("Show permanently deleted documents");
  await page.keyboard.press("Enter");
  await expect(
    page.getByText(/No audit records matched these filters/i).last(),
  ).toBeVisible();

  // 5. Audit Log Handoff (broadened multi-action notice + Clear Filters + normal log search)
  await box.fill("Show the last 10 organization lifecycle events");
  await page.keyboard.press("Enter");
  await expect(
    page.getByRole("region", { name: "Verified Database Results" }).last(),
  ).toContainText("organization.created");
  await page
    .getByRole("region", { name: "Verified Database Results" })
    .last()
    .getByRole("button", { name: /open in audit log/i })
    .click();

  await expect(logTab).toHaveAttribute("aria-selected", "true");
  await expect(page.getByLabel("Filter by action")).toHaveValue("organization");
  await expect(
    page.getByRole("status", { name: "Filter handoff notes" }),
  ).toContainText(/Action filter broadened/i);
  await page.getByRole("button", { name: /clear filters/i }).click();
  await expect(
    page.getByRole("status", { name: "Filter handoff notes" }),
  ).toHaveCount(0);
  await page.getByLabel("Search events").fill(`alpha_contract_${ts}.txt`);
  await expect(
    page.getByText(new RegExp(`Archived "alpha_contract_${ts}\\.txt"`, "i")),
  ).toBeVisible();

  // 6. Org Switching (A -> B clears thread/handoff, B shows only Beta) & Rapid A -> B -> A Stale Race
  await page.getByLabel("Search events").fill("");
  await aiTab.click();
  await box.fill("Show archived documents in the last 30 days");
  await page.keyboard.press("Enter");
  await expect(page.getByText(`alpha_contract_${ts}.txt`).first()).toBeVisible();

  await orgSelect.selectOption(orgBVal!);
  await expect(orgSelect).toHaveValue(orgBVal!);
  await expect(page.getByText(`alpha_contract_${ts}.txt`)).toHaveCount(0);
  await page.getByLabel("Ask an audit question").fill("Show archived documents in the last 30 days");
  await page.keyboard.press("Enter");
  await expect(
    page.getByRole("region", { name: "Verified Database Results" }).last(),
  ).toContainText(`beta_confidential_${ts}.txt`);

  // Safe synthetic checks on isolated routes: external_ai_enabled disclosure, degraded fallback,
  // fabricated EVT_999 omitted, and stale rapid A->B->A response discard
  await orgSelect.selectOption(orgAVal!);
  await expect(orgSelect).toHaveValue(orgAVal!);
  let slowHoldResolve!: () => void;
  const slowHold = new Promise<void>((r) => {
    slowHoldResolve = r;
  });
  await page.route("**/api/v1/audit/assistant/query", async (route) => {
    await slowHold;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        status: "answered",
        summary: "STALE_ORG_A_RACE_RESPONSE",
        highlights: [],
        limitations: null,
        explanation_source: "deterministic_local",
        applied_filters: {
          actions: [],
          actor: null,
          resource_type: null,
          document_query: null,
          search_query: null,
          date_from: null,
          date_to: null,
          comparison_date_from: null,
          comparison_date_to: null,
          sort_order: "desc",
          limit: 20,
          include_assistant_usage: false,
        },
        aggregates: {
          total_matching: 0,
          returned_count: 0,
          truncated: false,
          action_counts: [],
          top_actors: [],
          comparison_counts: null,
        },
        ambiguous_actors: [],
        events: [],
        provider_metadata: {
          provider: "deterministic",
          model: "deterministic-v1",
          external_ai_enabled: false,
          degraded: false,
          mode: "local_deterministic",
        },
      }),
    });
  });

  await page.getByLabel("Ask an audit question").fill("Delayed org A query");
  await page.keyboard.press("Enter");
  await orgSelect.selectOption(orgBVal!);
  await expect(orgSelect).toHaveValue(orgBVal!);
  await orgSelect.selectOption(orgAVal!);
  await expect(orgSelect).toHaveValue(orgAVal!);
  slowHoldResolve();
  await page.waitForTimeout(150);
  await expect(page.getByText("STALE_ORG_A_RACE_RESPONSE")).toHaveCount(0);
  await page.unroute("**/api/v1/audit/assistant/query");

  // External AI enabled banner + blocked-until-loaded retry + degraded fallback + 375x812 viewport
  let failSuggestionsOnce = true;
  await page.route("**/api/v1/audit/assistant/suggestions", async (route) => {
    if (failSuggestionsOnce) {
      failSuggestionsOnce = false;
      await route.fulfill({
        status: 503,
        contentType: "application/json",
        body: JSON.stringify({
          error: { code: "service_unavailable", message: "Provider check unavailable" },
        }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        suggestions: [
          {
            label: "Archived documents (30d)",
            question: "Show documents archived in the last 30 days",
            category: "Documents",
          },
        ],
        capabilities: {
          actions: ["document.archived"],
          resource_types: ["document"],
          max_question_length: 500,
          max_history_turns: 3,
          max_results_per_query: 50,
          max_lookback_days: 365,
          read_only: true,
        },
        external_ai_enabled: true,
        provider_mode: "external_cloud",
        provider_label: "gemini",
        model_label: "gemini-3.1-flash-lite",
      }),
    });
  });
  await page.reload();
  await page.getByRole("tab", { name: /^ai assistant$/i }).click();
  await expect(
    page.getByText(/Unable to load AI Audit Assistant configuration/i),
  ).toBeVisible();
  await expect(page.getByLabel("Ask an audit question")).toBeDisabled();
  await page.getByRole("button", { name: /^retry$/i }).click();
  await expect(page.getByText("External Cloud AI Enabled")).toBeVisible();
  await expect(
    page.getByText(/Your typed question text may be sent to the configured cloud provider/i),
  ).toBeVisible();

  await page.route("**/api/v1/audit/assistant/query", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        status: "answered",
        summary: "Found 1 archived event in deterministic fallback mode.",
        highlights: [
          {
            text: "Fabricated ghost event must not render link",
            evidence_type: "event",
            event_ids: ["99999999-9999-4999-8999-999999999999"],
            event_aliases: ["EVT_999"],
            aggregate_key: null,
          },
        ],
        limitations: "External narrative failed; using deterministic fallback.",
        explanation_source: "deterministic_fallback",
        applied_filters: {
          actions: ["document.archived"],
          actor: null,
          resource_type: "document",
          document_query: null,
          search_query: null,
          date_from: null,
          date_to: null,
          comparison_date_from: null,
          comparison_date_to: null,
          sort_order: "desc",
          limit: 20,
          include_assistant_usage: false,
        },
        aggregates: {
          total_matching: 1,
          returned_count: 1,
          truncated: false,
          action_counts: [{ action: "document.archived", count: 1 }],
          top_actors: [],
          comparison_counts: null,
        },
        ambiguous_actors: [],
        events: [
          {
            id: "11111111-1111-4111-8111-111111111111",
            organization_id: orgAId,
            actor_user_id: null,
            actor_name: "System Worker",
            actor_email: null,
            action: "document.archived",
            summary: `Archived "alpha_contract_${ts}.txt"`,
            resource_type: "document",
            resource_id: null,
            document_id: null,
            document_filename: `alpha_contract_${ts}.txt`,
            document_is_archived: true,
            metadata_json: {},
            created_at: new Date().toISOString(),
          },
        ],
        provider_metadata: {
          provider: "gemini",
          model: "gemini-3.1-flash-lite",
          external_ai_enabled: true,
          degraded: true,
          mode: "external_cloud",
        },
      }),
    });
  });
  await page.getByLabel("Ask an audit question").fill("Show archived documents");
  await page.keyboard.press("Enter");
  await expect(page.getByText(/Degraded mode:/i).last()).toBeVisible();
  await expect(page.getByRole("button", { name: /EVT_999/i })).toHaveCount(0);
  await page.unroute("**/api/v1/audit/assistant/query");

  await page.setViewportSize({ width: 375, height: 812 });
  const mobileOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth - window.innerWidth,
  );
  expect(mobileOverflow).toBeLessThanOrEqual(2);
  await page.unroute("**/api/v1/audit/assistant/suggestions");

  // 7. Real backend 429 rate-limit check in an isolated synthetic context (15 allowed, 16th = 429)
  const rlCtx = await browser.newContext();
  const rlPage = await rlCtx.newPage();
  await rlPage.goto("/register");
  await rlPage.getByLabel(/full name/i).fill("Rate Limit E2E");
  await rlPage.getByLabel(/work email/i).fill(`rl-admin-${ts}@acme.com`);
  await rlPage.getByLabel(/^password$/i).fill("StrongPassword123!");
  await rlPage.getByRole("button", { name: /create account/i }).click();
  await expect(rlPage).toHaveURL(/\/overview/, { timeout: 20_000 });
  await rlPage.getByLabel("Organization name").fill(`RL Org ${ts}`);
  await rlPage.getByRole("button", { name: /create organization/i }).click();
  await expect(rlPage.getByLabel("Active Organization")).toContainText(`RL Org ${ts}`);

  const rlOrgId = await rlPage.getByLabel("Active Organization").inputValue();
  for (let i = 0; i < 15; i += 1) {
    const okRes = await rlPage.request.post(`${webBase}/api/v1/audit/assistant/query`, {
      headers: {
        "X-Requested-With": "XMLHttpRequest",
        "X-Organization-Id": rlOrgId,
      },
      data: { question: "What did he do?" },
    });
    expect(okRes.status()).toBe(200);
  }
  const limitedRes = await rlPage.request.post(`${webBase}/api/v1/audit/assistant/query`, {
    headers: {
      "X-Requested-With": "XMLHttpRequest",
      "X-Organization-Id": rlOrgId,
    },
    data: { question: "What did he do?" },
  });
  expect(limitedRes.status()).toBe(429);
  await rlCtx.close();

  expect(pageErrors).toEqual([]);
});

test("Security headers, CSP, API inline-preview passthrough, and PDF/image/outbox previews", async ({
  page,
  browser,
}) => {
  const cspViolations: Array<{
    blockedURI: string;
    violatedDirective: string;
    effectiveDirective: string;
  }> = [];
  const pageErrors: string[] = [];

  await page.addInitScript(() => {
    Object.defineProperty(navigator, "pdfViewerEnabled", {
      configurable: true,
      get: () => true,
    });
    window.addEventListener("securitypolicyviolation", (ev) => {
      const w = window as unknown as {
        __cspViolations?: Array<{
          blockedURI: string;
          violatedDirective: string;
          effectiveDirective: string;
        }>;
      };
      w.__cspViolations = w.__cspViolations || [];
      w.__cspViolations.push({
        blockedURI: ev.blockedURI,
        violatedDirective: ev.violatedDirective,
        effectiveDirective: ev.effectiveDirective,
      });
    });
  });
  page.on("pageerror", (err) => pageErrors.push(err.message));

  const collectViolations = async () => {
    const items = await page.evaluate(() => {
      const w = window as unknown as {
        __cspViolations?: Array<{
          blockedURI: string;
          violatedDirective: string;
          effectiveDirective: string;
        }>;
      };
      return w.__cspViolations ?? [];
    });
    cspViolations.push(...items);
  };

  // 1. Check frontend security headers on /login
  const loginResp = await page.goto("/login");
  expect(loginResp).not.toBeNull();
  const loginHeaders = loginResp!.headers();
  expect(loginHeaders["x-frame-options"]).toBe("DENY");
  expect(loginHeaders["x-content-type-options"]).toBe("nosniff");
  expect(loginHeaders["referrer-policy"]).toBe("strict-origin-when-cross-origin");
  expect(loginHeaders["permissions-policy"]).toBe(
    "camera=(), microphone=(), geolocation=()",
  );
  const loginCsp = loginHeaders["content-security-policy"] || "";
  expect(loginCsp).toContain("default-src 'self'");
  expect(loginCsp).toContain("base-uri 'self'");
  expect(loginCsp).toContain("form-action 'self'");
  expect(loginCsp).toContain("frame-ancestors 'none'");
  expect(loginCsp).toContain("frame-src 'self' blob:");
  expect(loginCsp).toContain("img-src 'self' blob:");
  expect(loginCsp).not.toContain("data:");
  expect(loginCsp).toContain("object-src 'none'");
  if (process.env.NODE_ENV === "production") {
    expect(loginCsp).not.toContain("'unsafe-eval'");
  }
  await collectViolations();

  // 2. Register and create an org -> verify /overview headers & dashboard functionality under CSP
  const ts = Date.now();
  const email = `e2e-sec-hdr-${ts}@acme.com`;
  await page.goto("/register");
  await page.getByLabel(/full name/i).fill("Security Headers E2E");
  await page.getByLabel(/work email/i).fill(email);
  await page.getByLabel(/^password$/i).fill("StrongPassword123!");
  await page.getByRole("button", { name: /create account/i }).click();
  await expect(page).toHaveURL(/\/overview/, { timeout: 20_000 });

  const overviewResp = await page.goto("/overview");
  expect(overviewResp).not.toBeNull();
  const overviewHeaders = overviewResp!.headers();
  expect(overviewHeaders["x-frame-options"]).toBe("DENY");
  expect(overviewHeaders["content-security-policy"]).toContain("frame-ancestors 'none'");

  await page.getByLabel("Organization name").fill(`CSP Org ${ts}`);
  await page.getByRole("button", { name: /create organization/i }).click();
  await expect(page.getByLabel("Active Organization")).toContainText(`CSP Org ${ts}`);
  const orgId = await page.getByLabel("Active Organization").inputValue();
  await collectViolations();

  // 3. Upload a valid minimal PDF and PNG image via Documents UI and verify inline previews under CSP
  const minimalPdf = Buffer.from(
    "%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n" +
      "2 0 obj<</Type/Pages/Count 1/Kids[3 0 R]>>endobj\n" +
      "3 0 obj<</Type/Page/MediaBox[0 0 200 200]/Parent 2 0 R>>endobj\n" +
      "xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000054 00000 n \n0000000105 00000 n \n" +
      "trailer<</Size 4/Root 1 0 R>>\nstartxref\n171\n%%EOF\n",
    "utf-8",
  );
  // 1x1 transparent PNG
  const minimalPng = Buffer.from(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=",
    "base64",
  );

  await page.getByRole("link", { name: /^documents$/i }).click();
  await expect(page).toHaveURL(/\/documents$/);

  await page.locator("#doc-file").setInputFiles({
    name: "csp-sample.pdf",
    mimeType: "application/pdf",
    buffer: minimalPdf,
  });
  await page.getByLabel("Title (optional)").fill("CSP PDF Sample");
  await page.getByRole("button", { name: /upload document/i }).click();
  await expect(page.getByRole("link", { name: "CSP PDF Sample" })).toBeVisible({
    timeout: 20_000,
  });

  await page.locator("#doc-file").setInputFiles({
    name: "csp-sample.png",
    mimeType: "image/png",
    buffer: minimalPng,
  });
  await page.getByLabel("Title (optional)").fill("CSP PNG Sample");
  await page.getByRole("button", { name: /upload document/i }).click();
  await expect(page.getByRole("link", { name: "CSP PNG Sample" })).toBeVisible({
    timeout: 20_000,
  });

  // Open PDF document detail -> verify inline iframe preview + API proxy SAMEORIGIN/sandbox headers
  await page.getByRole("link", { name: "CSP PDF Sample" }).click();
  await expect(page).toHaveURL(/\/documents\/[a-f0-9-]+/, { timeout: 20_000 });
  const pdfDocId = page.url().split("/documents/")[1].split("?")[0];

  const inlineApiResp = await page.request.get(
    `/api/v1/documents/${pdfDocId}/download?inline=true`,
    { headers: { "X-Organization-Id": orgId } },
  );
  expect(inlineApiResp.status()).toBe(200);
  const inlineApiHeaders = inlineApiResp.headers();
  expect(inlineApiHeaders["x-frame-options"]).toBe("SAMEORIGIN");
  expect(inlineApiHeaders["x-content-type-options"]).toBe("nosniff");
  expect(inlineApiHeaders["content-security-policy"]).toContain("sandbox");
  expect(inlineApiHeaders["content-security-policy"]).toContain("frame-ancestors 'self'");

  await page.getByRole("button", { name: /original file preview/i }).click();
  const pdfFrame = page.locator('iframe[title="CSP PDF Sample"]');
  await expect(pdfFrame).toBeVisible();
  expect(await pdfFrame.getAttribute("src")).toMatch(/^blob:/);
  await collectViolations();

  // Verify fallback when navigator.pdfViewerEnabled is false (e.g. Android Chrome / headless Chromium)
  const fallbackCtx = await browser.newContext();
  const fallbackPage = await fallbackCtx.newPage();
  fallbackPage.on("pageerror", (err) => pageErrors.push(err.message));
  await fallbackPage.addInitScript(() => {
    Object.defineProperty(navigator, "pdfViewerEnabled", {
      configurable: true,
      get: () => false,
    });
  });
  await fallbackPage.goto("/login");
  await fallbackPage.getByLabel(/work email/i).fill(email);
  await fallbackPage.getByLabel(/^password$/i).fill("StrongPassword123!");
  await fallbackPage.getByRole("button", { name: /sign in/i }).click();
  await expect(fallbackPage).toHaveURL(/\/overview/, { timeout: 20_000 });
  await fallbackPage.getByRole("link", { name: /^documents$/i }).click();
  await expect(fallbackPage).toHaveURL(/\/documents$/);
  await fallbackPage.getByRole("link", { name: "CSP PDF Sample" }).click();
  await expect(fallbackPage).toHaveURL(/\/documents\/[a-f0-9-]+/, {
    timeout: 20_000,
  });
  await fallbackPage
    .getByRole("button", { name: /original file preview/i })
    .click();
  await expect(
    fallbackPage.getByRole("button", { name: "Open PDF" }),
  ).toBeVisible();
  await expect(
    fallbackPage.locator('iframe[title="CSP PDF Sample"]'),
  ).toHaveCount(0);
  await fallbackCtx.close();

  // Open PNG document detail -> verify inline <img> blob preview
  await page.getByRole("link", { name: /^documents$/i }).click();
  await page.getByRole("link", { name: "CSP PNG Sample" }).click();
  await expect(page).toHaveURL(/\/documents\/[a-f0-9-]+/, { timeout: 20_000 });
  await page.getByRole("button", { name: /original file preview/i }).click();
  const imgPreview = page.locator('img[alt="CSP PNG Sample"]');
  await expect(imgPreview).toBeVisible();
  expect(await imgPreview.getAttribute("src")).toMatch(/^blob:/);
  await collectViolations();

  // 4. Verify /dev/outbox HTML preview iframe works cleanly under CSP
  await page.getByRole("button", { name: /sign out/i }).click();
  await expect(page).toHaveURL(/\/login/, { timeout: 20_000 });
  await page.goto("/forgot-password");
  await page.getByLabel(/email/i).fill(email);
  await page.getByRole("button", { name: /send reset link/i }).click();
  await expect(page.getByText(/reset link/i).first()).toBeVisible();

  await page.goto("/dev/outbox");
  await expect(page.getByText(`To: ${email}`).first()).toBeVisible();
  await expect(page.getByTitle("Email HTML preview")).toBeVisible();
  await collectViolations();

  expect(cspViolations).toEqual([]);
  expect(pageErrors).toEqual([]);
});
