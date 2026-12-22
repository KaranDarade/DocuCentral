import { expect, test, type Page } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";

const VIEWPORTS = [
  { name: "320x568", width: 320, height: 568 },
  { name: "360x800", width: 360, height: 800 },
  { name: "390x844", width: 390, height: 844 },
  { name: "430x932", width: 430, height: 932 },
  { name: "768x1024", width: 768, height: 1024 },
  { name: "1024x768", width: 1024, height: 768 },
  { name: "1280x800", width: 1280, height: 800 },
  { name: "1440x900", width: 1440, height: 900 },
  { name: "1920x1080", width: 1920, height: 1080 },
] as const;

const SCREENSHOT_DIR = process.env.RESPONSIVE_SCREENSHOT_DIR || "";

async function maybeCapture(page: Page, filename: string) {
  if (!SCREENSHOT_DIR) return;
  fs.mkdirSync(SCREENSHOT_DIR, { recursive: true });
  await page.screenshot({
    path: path.join(SCREENSHOT_DIR, filename),
    fullPage: false,
  });
}

async function assertNoLayoutDefects(
  page: Page,
  contextLabel: string,
  options: { checkHeaderControls?: boolean; scopeSelector?: string } = {},
) {
  const result = await page.evaluate(
    ({ checkHeader, scopeSelector }) => {
      const vw = window.innerWidth;
      const docOverflow =
        document.documentElement.scrollWidth -
        document.documentElement.clientWidth;

      const rootEl: ParentNode = scopeSelector
        ? (document.querySelector(scopeSelector) ?? document)
        : document;

      const offenders: Array<{
        tag: string;
        text: string;
        right: number;
        left: number;
      }> = [];

      for (const el of rootEl.querySelectorAll("*")) {
        const s = window.getComputedStyle(el);
        if (s.display === "none" || s.visibility === "hidden") continue;
        if (el.classList.contains("sr-only")) continue;
        if (el.closest(".overflow-x-auto") || el.closest("table")) continue;

        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) continue;

        if (r.right > vw + 2 || r.left < -2) {
          offenders.push({
            tag: el.tagName.toLowerCase(),
            text: (el.textContent || "").trim().slice(0, 40),
            right: Math.round(r.right),
            left: Math.round(r.left),
          });
        }
      }

      // Check header org switcher + badge never squish or collide
      let headerIssue: string | null = null;
      if (checkHeader) {
        const select = document.querySelector("#org-switcher");
        const bell = document.querySelector('a[aria-label="Notifications inbox"]');
        const badge = document.querySelector("header span.capitalize");
        if (select) {
          const sr = select.getBoundingClientRect();
          if (sr.width > 0 && sr.width < 110) {
            headerIssue = `org-switcher squished to ${Math.round(sr.width)}px`;
          }
          if (badge && bell) {
            const br = badge.getBoundingClientRect();
            const nr = bell.getBoundingClientRect();
            const ix = Math.max(
              0,
              Math.min(br.right, nr.right) - Math.max(br.left, nr.left),
            );
            const iy = Math.max(
              0,
              Math.min(br.bottom, nr.bottom) - Math.max(br.top, nr.top),
            );
            if (ix > 1 && iy > 1) {
              headerIssue = `role badge overlaps notifications bell (${Math.round(ix)}x${Math.round(iy)}px)`;
            }
          }
        }
      }

      // Check interactive controls do not unexpectedly overlap each other
      const overlaps: string[] = [];
      const interactives = Array.from(
        rootEl.querySelectorAll("button, a[href], input, select, textarea"),
      ).filter((el) => {
        const s = window.getComputedStyle(el);
        const r = el.getBoundingClientRect();
        return (
          s.display !== "none" &&
          s.visibility !== "hidden" &&
          r.width > 0 &&
          r.height > 0
        );
      });
      for (let i = 0; i < interactives.length; i++) {
        for (let j = i + 1; j < interactives.length; j++) {
          const a = interactives[i];
          const b = interactives[j];
          if (a.contains(b) || b.contains(a)) continue;
          const bLabel = b.getAttribute("aria-label") || "";
          const aLabel = a.getAttribute("aria-label") || "";
          // Allowed eye toggle icon inside relative password wrapper
          if (
            bLabel.includes("password") ||
            aLabel.includes("password")
          ) {
            continue;
          }
          const ra = a.getBoundingClientRect();
          const rb = b.getBoundingClientRect();
          const ix = Math.max(
            0,
            Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left),
          );
          const iy = Math.max(
            0,
            Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top),
          );
          if (ix > 4 && iy > 4) {
            overlaps.push(
              `${a.tagName}:${aLabel || a.textContent?.trim().slice(0, 20)} <-> ${b.tagName}:${bLabel || b.textContent?.trim().slice(0, 20)}`,
            );
          }
        }
      }

      return {
        vw,
        docOverflow,
        offenders: offenders.slice(0, 5),
        headerIssue,
        overlaps: overlaps.slice(0, 5),
      };
    },
    {
      checkHeader: Boolean(options.checkHeaderControls),
      scopeSelector: options.scopeSelector ?? null,
    },
  );

  expect(
    result.docOverflow,
    `${contextLabel} had horizontal document overflow`,
  ).toBeLessThanOrEqual(0);
  expect(
    result.offenders,
    `${contextLabel} had elements escaping viewport: ${JSON.stringify(result.offenders)}`,
  ).toEqual([]);
  expect(
    result.headerIssue,
    `${contextLabel} had header layout defect`,
  ).toBeNull();
  expect(
    result.overlaps,
    `${contextLabel} had overlapping interactive controls: ${JSON.stringify(result.overlaps)}`,
  ).toEqual([]);
}

test.describe("Responsive UI audit across mobile, tablet, and desktop viewports", () => {
  test("all authenticated and public routes render cleanly across 9 viewports without overflow or broken drawers", async ({
    page,
    browser,
  }) => {
    test.setTimeout(240_000);

    const consoleErrors: string[] = [];
    const unexpectedHttpErrors: string[] = [];
    page.on("console", (msg) => {
      if (msg.type() === "error") {
        const txt = msg.text();
        if (
          txt.includes("about:srcdoc") &&
          txt.includes("allow-scripts")
        ) {
          return;
        }
        consoleErrors.push(txt);
      }
    });
    page.on("response", (res) => {
      if (res.status() >= 400 && !res.url().includes("/api/v1/auth/session")) {
        unexpectedHttpErrors.push(`${res.status()} ${res.url()}`);
      }
    });

    const ts = Date.now();
    const email = `resp_${ts}@example.com`;
    const password = "ResponsivePass123!";
    const orgName = `Enterprise Responsive Verification Org ${ts}`;

    await page.setViewportSize({ width: 1280, height: 800 });
    await page.goto("/register");
    await page.fill("#full_name", "Alex Responsive Tester With Long Name");
    await page.fill("#email", email);
    await page.fill("#password", password);
    await page.click('button[type="submit"]');
    await page.waitForURL("**/overview");

    // Create organization
    const createOrgBtn = page.getByRole("button", {
      name: /create organization/i,
    });
    await expect(createOrgBtn).toBeVisible();
    await page.getByLabel("Organization name").fill(orgName);
    await createOrgBtn.click();
    await expect(page.locator("#org-switcher")).toContainText(orgName);

    // Upload document with long filename
    await page.goto("/documents");
    await page.setInputFiles('input[type="file"]', {
      name: "invoice_very_long_filename_enterprise_q4_2026_consolidated_statement.pdf",
      mimeType: "application/pdf",
      buffer: Buffer.from(
        "%PDF-1.4\nInvoice #INV-2026-0091\nTotal: $4,250.00\n%%EOF\n",
      ),
    });
    await page.click('button:has-text("Upload Document")');
    const firstDocLink = page.locator('a[href^="/documents/"]').first();
    await expect(firstDocLink).toBeVisible({ timeout: 15_000 });
    const firstDocHref = await firstDocLink.getAttribute("href");
    expect(firstDocHref).toBeTruthy();

    // Seed a workflow rule with a long title
    await page.goto("/workflows");
    await page
      .locator("#wf-name")
      .fill("High Value Invoice Auto-Escalation Rule For Responsive Testing");
    await page.locator("#wf-notify").fill("Validation failure requires review");
    await page.click('button:has-text("Create Rule")');
    await expect(
      page.getByText(
        "High Value Invoice Auto-Escalation Rule For Responsive Testing",
      ),
    ).toBeVisible();

    // Populate dev outbox via signed-out forgot-password flow
    const anonCtx = await browser.newContext();
    const anonPage = await anonCtx.newPage();
    await anonPage.goto("/forgot-password");
    await anonPage.fill("#email", email);
    await anonPage.click('button[type="submit"]');
    await expect(anonPage.locator('[role="status"], .bg-emerald-50').first()).toBeVisible({
      timeout: 10_000,
    }).catch(() => {});
    await anonCtx.close();

    const authRoutes = [
      "/overview",
      "/documents",
      firstDocHref!,
      "/reviews",
      "/chat",
      "/workflows",
      "/notifications",
      "/ai-ops",
      "/team",
      "/activity",
      "/audit",
      "/settings",
      "/dev/outbox",
    ];

    for (const vp of VIEWPORTS) {
      await page.setViewportSize({ width: vp.width, height: vp.height });

      for (const route of authRoutes) {
        await page.goto(route, { waitUntil: "networkidle" });
        const checkHeader = route !== "/dev/outbox";
        await assertNoLayoutDefects(page, `${vp.name} ${route}`, {
          checkHeaderControls: checkHeader,
        });
      }

      // Exercise interactive mobile navigation drawer on < 1024px viewports
      if (vp.width < 1024) {
        await page.goto("/overview", { waitUntil: "networkidle" });
        const menuBtn = page.getByRole("button", { name: "Open navigation" });
        await expect(menuBtn).toBeVisible();
        await menuBtn.click();

        const drawerAside = page.locator(".fixed aside");
        await expect(drawerAside).toBeVisible();
        const drawerBox = await drawerAside.evaluate((el) => ({
          overflowY: window.getComputedStyle(el).overflowY,
          scrollH: el.scrollHeight,
          clientH: el.clientHeight,
        }));
        if (drawerBox.scrollH > drawerBox.clientH) {
          expect(["auto", "scroll"]).toContain(drawerBox.overflowY);
        }

        const signOutBtn = drawerAside.getByRole("button", { name: "Sign out" });
        await signOutBtn.scrollIntoViewIfNeeded();
        await expect(signOutBtn).toBeVisible();

        if (vp.name === "320x568" || vp.name === "390x844") {
          await maybeCapture(page, `drawer_${vp.name}.png`);
        }

        await page
          .locator('button[aria-label="Close navigation"]')
          .last()
          .click();
        await expect(drawerAside).toBeHidden();
      } else {
        await expect(
          page.getByRole("button", { name: "Open navigation" }),
        ).toBeHidden();
      }

      // Exercise tabs & modals on Document Detail and Audit AI Assistant at representative viewports
      if (["320x568", "390x844", "768x1024", "1024x768", "1440x900"].includes(vp.name)) {
        await page.goto(firstDocHref!, { waitUntil: "networkidle" });
        await page.getByRole("button", { name: /Parsed Pages/i }).click();
        await assertNoLayoutDefects(page, `${vp.name} doc-pages-tab`, {
          checkHeaderControls: true,
        });
        await page.getByRole("button", { name: /Original File Preview/i }).click();
        await assertNoLayoutDefects(page, `${vp.name} doc-preview-tab`, {
          checkHeaderControls: true,
        });
        await page.getByRole("button", { name: "Archive" }).click();
        await expect(page.getByRole("dialog")).toBeVisible();
        await assertNoLayoutDefects(page, `${vp.name} doc-archive-dialog`, {
          scopeSelector: '[role="dialog"]',
        });
        await page.getByRole("button", { name: "Cancel" }).click();

        await page.goto("/audit", { waitUntil: "networkidle" });
        await page.getByRole("tab", { name: "AI Assistant" }).click();
        await assertNoLayoutDefects(page, `${vp.name} audit-ai-assistant`, {
          checkHeaderControls: true,
        });

        for (const sr of [
          "/overview",
          "/documents",
          "/chat",
          "/workflows",
          "/audit",
          "/settings",
          "/dev/outbox",
        ]) {
          await page.goto(sr, { waitUntil: "networkidle" });
          const slug = sr.replaceAll("/", "_").replace(/^_/, "");
          await maybeCapture(page, `${slug}_${vp.name}.png`);
        }
      }
    }

    // Check public/auth routes while signed out across key viewports
    const pubCtx = await browser.newContext();
    const pubPage = await pubCtx.newPage();
    for (const vp of [
      VIEWPORTS[0],
      VIEWPORTS[2],
      VIEWPORTS[4],
      VIEWPORTS[6],
      VIEWPORTS[7],
    ]) {
      await pubPage.setViewportSize({ width: vp.width, height: vp.height });
      for (const pubRoute of [
        "/login",
        "/register",
        "/forgot-password",
        "/reset-password?token=sample-token-for-ui-audit",
        "/accept-invite?token=sample-invite-token",
      ]) {
        await pubPage.goto(pubRoute, { waitUntil: "networkidle" });
        await assertNoLayoutDefects(pubPage, `${vp.name} ${pubRoute}`);
      }
    }
    await pubCtx.close();

    expect(consoleErrors, `Console errors: ${consoleErrors.join(" | ")}`).toEqual([]);
    expect(
      unexpectedHttpErrors,
      `Unexpected HTTP >=400: ${unexpectedHttpErrors.join(" | ")}`,
    ).toEqual([]);
  });

  test("new DocuCentral tab after closing all tabs redirects to /login while second tab with active tab stays signed in", async ({
    browser,
  }) => {
    const context = await browser.newContext();
    const tab1 = await context.newPage();

    const ts = Date.now();
    const email = `session_tab_${ts}@example.com`;
    const password = "TabSessionPass123!";

    await tab1.goto("/register");
    await tab1.fill("#full_name", "Session Guard User");
    await tab1.fill("#email", email);
    await tab1.fill("#password", password);
    await tab1.click('button[type="submit"]');
    await tab1.waitForURL("**/overview");

    // Reloading the active tab keeps the session signed in
    await tab1.reload({ waitUntil: "networkidle" });
    await expect(tab1).toHaveURL(/\/overview/);

    // Opening a second tab while Tab 1 is open keeps the session signed in
    const tab2 = await context.newPage();
    await tab2.goto("/overview", { waitUntil: "networkidle" });
    await expect(tab2).toHaveURL(/\/overview/);

    // Close all DocuCentral tabs without clicking Sign out (keeping browser context cookies)
    await tab2.close();
    await tab1.close();

    // Opening DocuCentral again in a new tab must require a fresh login
    const tab3 = await context.newPage();
    await tab3.goto("/overview");
    await tab3.waitForURL("**/login", { timeout: 10_000 });
    await expect(
      tab3.getByRole("button", { name: /sign in/i }),
    ).toBeVisible();

    await context.close();
  });
});
