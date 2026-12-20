// Real HTTP API + disposable PostgreSQL/SQLite fleet records; captures Pro redesign screenshots & verifies every view/tab.
const fs = require('node:fs');
const path = require('node:path');
const https = require('node:https');
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const root = path.resolve(__dirname, '../..');
const out = path.join(root, 'temp/super_admin_redesign');
const { chromium } = require(path.join(root, 'temp/super_admin_validation/tooling/node_modules/playwright'));
const url = 'https://127.0.0.1:55441';
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

function ready() {
  return new Promise(resolve => {
    https.get(url + '/health', { rejectUnauthorized: false }, r => {
      r.resume();
      resolve(r.statusCode === 200);
    }).on('error', () => resolve(false));
  });
}

async function login(page) {
  await page.goto(url + '/admin/sign-in');
  await page.locator('#username').fill('developer');
  await page.locator('#password').fill('test-password-123');
  await Promise.all([
    page.waitForURL(url + '/admin'),
    page.getByRole('button', { name: 'Sign in', exact: true }).click(),
  ]);
  await page.waitForFunction(() => document.querySelector('#summary').getAttribute('aria-busy') === 'false');
}

async function noOverflow(page) {
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), 'Page has horizontal overflow');
}

(async () => {
  fs.mkdirSync(out, { recursive: true });
  const testEnv = { ...process.env, SUPER_ADMIN_BROWSER_FLEET: '1' };
  if (!process.env.LICENSE_TEST_POSTGRES_URL) {
    delete testEnv.LICENSE_TEST_POSTGRES_URL;
  }
  const service = spawn(path.join(root, '.venv/Scripts/python.exe'), ['super_admin/tests/browser_service.py'], {
    cwd: root,
    windowsHide: true,
    stdio: ['ignore', 'pipe', 'pipe'],
    env: testEnv,
  });
  let output = '';
  let browser;
  service.stderr.on('data', data => output += data.toString());
  const errors = [];
  const results = {};

  try {
    for (let i = 0; i < 100 && !await ready(); i++) await wait(100);
    assert.ok(await ready(), output);
    browser = await chromium.launch({
      executablePath: 'C:/Program Files/Google/Chrome/Application/chrome.exe',
      headless: true,
    });
    const context = await browser.newContext({ ignoreHTTPSErrors: true, viewport: { width: 1440, height: 920 } });
    const page = await context.newPage();
    page.on('pageerror', e => errors.push(e.message));

    await login(page);
    // 1. Overview (no 3D/hero/marketing footer/update placeholder)
    assert.equal(await page.locator('#summary .kpi-card').count(), 5);
    assert.equal(await page.locator('#network-stage').count(), 0);
    assert.equal(await page.locator('#update-section').count(), 0);
    assert.equal(await page.locator('.site-footer').count(), 0);
    assert.equal(await page.locator('#nav-licenses').textContent(), '26');
    assert.equal(await page.locator('#nav-devices').textContent(), '27'); // 26 desktops + 1 mobile
    await noOverflow(page);
    await page.screenshot({ path: path.join(out, 'overview.png'), fullPage: false });
    results.overview = true;

    // 2. Customers & Licenses view + pagination + search
    await page.locator('.sidebar-nav [data-view="licenses"]').click();
    await page.locator('#licenses tr').first().waitFor();
    await page.screenshot({ path: path.join(out, 'licenses.png'), fullPage: false });
    await page.locator('#licenses-next').click();
    await page.waitForFunction(() => document.querySelector('#licenses-page').textContent.includes('21–26 of 26'));
    await page.locator('#licenses-previous').click();
    await page.waitForFunction(() => document.querySelector('#licenses-page').textContent.includes('1–20 of 26'));

    // Search Test installation 01 (which has both desktop + seeded mobile + location + bill share)
    await page.locator('#license-search').fill('Test installation 01');
    await page.waitForFunction(() => document.querySelector('#licenses-page') && document.querySelectorAll('#licenses tr').length === 1);
    await page.locator('#licenses tr').first().getByRole('button', { name: 'Inspect' }).click();
    await page.locator('#inspect-drawer[open]').waitFor();
    await page.locator('#inspect-body .inspect-summary-grid').waitFor();
    assert.ok(page.url().includes('#inspect='));
    await page.screenshot({ path: path.join(out, 'inspect_overview.png'), fullPage: false });

    // Check every inspect tab cleanly
    for (const tab of ['desktop', 'mobiles', 'location', 'shares', 'history']) {
      await page.locator(`#inspect-tabs [data-tab="${tab}"]`).click();
      await wait(120);
      await page.screenshot({ path: path.join(out, `inspect_${tab}.png`), fullPage: false });
    }
    assert.ok((await page.locator('#inspect-tabs [data-tab="location"]').textContent()).includes('Location (1)'));
    assert.ok(!(await page.locator('#inspect-tabs [data-tab="location"]').textContent()).includes('(50)'));
    results.inspect_all_tabs = true;

    // Back preserves previous view (Licenses)
    await page.locator('#inspect-back').click();
    await page.waitForFunction(() => !document.querySelector('#inspect-drawer').open);
    assert.ok(await page.locator('#view-licenses').isVisible());
    results.back_preserves_view = true;

    // 3. Devices view (unified desktop + mobile, filter by type & awaiting review)
    await page.locator('.sidebar-nav [data-view="devices"]').click();
    await page.locator('#devices tr').first().waitFor();
    await page.screenshot({ path: path.join(out, 'devices.png'), fullPage: false });
    await page.locator('#device-type').selectOption('mobile');
    await page.waitForFunction(() => document.querySelectorAll('#devices tr').length === 1 && document.querySelector('#devices').textContent.includes('Owner Galaxy S24'));
    await page.locator('#device-type').selectOption('desktop');
    await page.locator('#device-status').selectOption('NEW');
    await page.locator('#devices tr').first().waitFor();
    results.devices_filters = true;

    // 4. Audit Trail view (hide view/heartbeat noise ON by default)
    await page.locator('.sidebar-nav [data-view="audit"]').click();
    await page.locator('#audit .audit-row').first().waitFor();
    assert.ok(!(await page.locator('#audit').textContent()).includes('Admin dashboard data viewed'));
    await page.screenshot({ path: path.join(out, 'audit.png'), fullPage: false });
    results.audit_noise_hidden = true;

    // 5. Responsive Tablet (768x1024) + Mobile (390x844) + Alert Acknowledge
    await page.locator('.sidebar-nav [data-view="overview"]').click();
    const beforeAlerts = Number(await page.locator('#alert-count').textContent());
    await page.locator('#alerts').getByRole('button', { name: 'Acknowledge' }).first().click();
    await page.waitForFunction(v => Number(document.querySelector('#alert-count').textContent) === v - 1, beforeAlerts);
    await page.setViewportSize({ width: 768, height: 1024 });
    await noOverflow(page);
    await page.screenshot({ path: path.join(out, 'tablet.png'), fullPage: false });
    results.responsive_tablet = true;

    await page.setViewportSize({ width: 390, height: 844 });
    await noOverflow(page);
    await page.locator('.sidebar-nav [data-view="licenses"]').evaluate(el => el.click());
    await page.locator('#licenses tr').first().getByRole('button', { name: 'Inspect' }).click();
    await page.locator('#inspect-drawer[open]').waitFor();
    await page.screenshot({ path: path.join(out, 'mobile_inspect_sheet.png'), fullPage: false });
    await page.locator('#inspect-close').click();
    results.responsive_mobile = true;

    await page.locator('#logout').evaluate(el => el.click());
    await page.waitForURL(url + '/admin/sign-in');
    results.logout = true;
    assert.deepEqual(errors, []);
    results.page_errors = errors;
    fs.writeFileSync(path.join(out, 'browser_results.json'), JSON.stringify(results, null, 2));
    console.log(JSON.stringify(results, null, 2));
  } finally {
    if (browser) await browser.close();
    service.kill();
    await wait(300);
  }
})().catch(e => {
  console.error(e);
  process.exitCode = 1;
});
