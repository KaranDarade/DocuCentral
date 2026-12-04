import { expect, test } from "@playwright/test";

test("full enterprise document lifecycle through browser UI", async ({
  context,
  page,
}) => {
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
          { timeout: 5_000 },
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
  await expect(page).toHaveURL(/\/settings/);
  await page.getByLabel("Slug").fill("service_order");
  await page.getByLabel("Display Name").fill("Service Order");
  await page.getByRole("button", { name: /create document type/i }).click();
  await expect(page.getByText(/service_order/i)).toBeVisible();
  await page.getByRole("button", { name: /^edit$/i }).first().click();
  await page.locator('input[id^="edit-dt-name-"]').fill("Service Order Updated");
  await page.getByRole("button", { name: /save schema/i }).click();
  await expect(page.getByText("Service Order Updated")).toBeVisible();

  await page.getByRole("link", { name: /audit log/i }).click();
  await expect(page).toHaveURL(/\/audit/);
  await expect(page.getByText(/document\.uploaded/i)).toBeVisible();

  // 10. Verify inline Blob preview, authenticated download filename, & multi-tab org isolation
  await page.getByRole("link", { name: /^documents$/i }).click();
  await page.getByRole("link", { name: "Atlas Cloud Invoice #42" }).click();
  await expect(page).toHaveURL(/\/documents\/[a-f0-9-]+/);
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
