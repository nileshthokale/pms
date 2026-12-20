const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const https = require('node:https');
const { spawn } = require('node:child_process');
const root = path.resolve(__dirname, '../..');
const { chromium } = require(path.join(root, 'temp/super_admin_validation/tooling/node_modules/playwright'));
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
const url = 'https://127.0.0.1:55441';

async function serviceReady() {
  return new Promise(resolve => {
    https.get(url + '/health', { rejectUnauthorized: false }, response => {
      response.resume();
      resolve(response.statusCode === 200);
    }).on('error', () => resolve(false));
  });
}

(async () => {
  const testEnv = { ...process.env };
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
  service.stderr.on('data', data => output += data.toString());
  let browser;
  try {
    for (let i = 0; i < 100 && !await serviceReady(); i++) await wait(100);
    assert.ok(await serviceReady(), output);
    browser = await chromium.launch({
      executablePath: 'C:/Program Files/Google/Chrome/Application/chrome.exe',
      headless: true,
    });
    const context = await browser.newContext({ ignoreHTTPSErrors: true, viewport: { width: 1440, height: 960 } });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));

    await page.goto(url + '/admin/sign-in');
    await page.locator('#username').fill('developer');
    await page.locator('#password').fill('test-password-123');
    await Promise.all([
      page.waitForURL(url + '/admin'),
      page.getByRole('button', { name: 'Sign in', exact: true }).click(),
    ]);
    await page.waitForFunction(() => document.querySelector('#summary').getAttribute('aria-busy') === 'false');
    assert.equal(await page.locator('#summary .kpi-card').count(), 5);

    // Navigate to Devices & open ONE Inspect view
    await page.locator('.sidebar-nav [data-view="devices"]').click();
    await page.locator('#devices tr').first().waitFor();
    await page.locator('#devices tr').first().getByRole('button', { name: 'Inspect' }).click();
    await page.locator('#inspect-drawer[open]').waitFor();

    // Check History tab + overflow Revoke Workstation -> confirm modal
    await page.locator('#inspect-tabs [data-tab="history"]').click();
    assert.ok((await page.locator('#inspect-body').textContent()).includes('Device activated'));
    await page.locator('#inspect-tabs [data-tab="desktop"]').click();

    await page.locator('#inspect-body .overflow-trigger').click();
    await page.locator('#inspect-body .overflow-menu button', { hasText: 'Revoke Workstation' }).click();
    await page.locator('#confirmation[open]').waitFor();
    await page.locator('#reason').fill('Browser controlled revocation test');
    await page.locator('#confirm').check();
    await page.locator('#apply').click();
    await page.locator('#result').filter({ hasText: 'Device revoked' }).waitFor();

    // Reactivate workstation
    await page.locator('#inspect-body .overflow-trigger').click();
    await page.locator('#inspect-body .overflow-menu button', { hasText: 'Reactivate Workstation' }).click();
    await page.locator('#reason').fill('Browser controlled reactivation test');
    await page.locator('#confirm').check();
    await page.locator('#apply').click();
    await page.locator('#result').filter({ hasText: 'Device reactivated' }).waitFor();

    // Revoke & reactivate license from Customers & Licenses
    await page.locator('#inspect-close').click();
    await page.locator('.sidebar-nav [data-view="licenses"]').click();
    await page.locator('#licenses tr').first().waitFor();
    await page.locator('#licenses tr').first().locator('.overflow-trigger').click();
    await page.locator('#licenses tr').first().locator('.overflow-menu button', { hasText: 'Revoke License' }).click();
    await page.locator('#reason').fill('Browser controlled license revocation');
    await page.locator('#confirm').check();
    await page.locator('#apply').click();
    await page.locator('#licenses .badge.REVOKED').waitFor();

    await page.locator('#licenses tr').first().locator('.overflow-trigger').click();
    await page.locator('#licenses tr').first().locator('.overflow-menu button', { hasText: 'Reactivate License' }).click();
    await page.locator('#reason').fill('Browser controlled license reactivation');
    await page.locator('#confirm').check();
    await page.locator('#apply').click();
    await page.locator('#licenses .badge.ACTIVE').waitFor();

    // Offline filter check
    await page.locator('.sidebar-nav [data-view="devices"]').click();
    await page.locator('#device-type').selectOption('desktop');
    await page.locator('#device-status').selectOption('OFFLINE');
    await page.waitForFunction(() => document.querySelector('#devices').textContent.includes('No devices match'));
    await page.locator('#device-status').selectOption('all');
    await page.locator('#devices tr').first().waitFor();

    assert.deepEqual(errors, []);
    await page.locator('#logout').click();
    await page.waitForURL(url + '/admin/sign-in');
    fs.mkdirSync(path.join(root, 'temp/super_admin_validation'), { recursive: true });
    fs.writeFileSync(
      path.join(root, 'temp/super_admin_validation/browser_results.json'),
      JSON.stringify({ login: true, kpis: true, unified_inspect: true, desktop_actions: true, license_actions: true, offline_filter: true, logout: true, page_errors: errors }, null, 2)
    );
    console.log('Browser acceptance passed: login, 5 KPIs, unified inspect view, desktop/license actions, filters, logout.');
  } finally {
    if (browser) await browser.close();
    service.kill();
    await wait(300);
  }
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
