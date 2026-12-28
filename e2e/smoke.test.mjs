// Five flows through a real browser, the built page and the real API: what the
// unit suites cannot see is the seam between them. Run: npm run build, then
// npm run test:e2e (needs Chrome, ffmpeg and the Python environment).
import assert from 'node:assert/strict';
import { execFileSync, spawn } from 'node:child_process';
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { after, afterEach, before, beforeEach, test } from 'node:test';
import { chromium } from 'playwright-core';

const ROOT = path.resolve(import.meta.dirname, '..');
const ADMIN = ['admin', 'e2e-first-password'];
const work = fs.mkdtempSync(path.join(os.tmpdir(), 'osce-e2e-'));
let server; let serverLog = ''; let base; let browser; let page; let pageErrors;

function python() {
  if (process.env.PYTHON_BIN) return process.env.PYTHON_BIN;
  return path.join(ROOT, '.venv', ...(process.platform === 'win32' ? ['Scripts', 'python.exe'] : ['bin', 'python']));
}

const freePort = () => new Promise((resolve) => {
  const probe = net.createServer().listen(0, '127.0.0.1', () => {
    const { port } = probe.address();
    probe.close(() => resolve(port));
  });
});

before(async () => {
  const port = await freePort();
  base = `http://127.0.0.1:${port}`;
  server = spawn(python(), [path.join(ROOT, 'e2e', 'serve.py'), work, String(port)], { cwd: ROOT });
  for (const stream of [server.stdout, server.stderr]) stream.on('data', (chunk) => { serverLog += chunk; });
  const deadline = Date.now() + 90_000;
  for (;;) {
    if (await fetch(`${base}/api/health/ready`).then((r) => r.ok, () => false)) break;
    if (server.exitCode !== null || Date.now() > deadline) throw new Error(`The API did not start:\n${serverLog.slice(-4000)}`);
    await new Promise((resolve) => { setTimeout(resolve, 300); });
  }
  browser = await chromium.launch({ channel: 'chrome' });
}, { timeout: 120_000 });

after(async () => {
  await browser?.close();
  if (server && server.exitCode === null) {
    const gone = new Promise((resolve) => { server.once('exit', resolve); });
    // A virtual environment's python.exe on Windows only starts the real one.
    if (process.platform === 'win32') execFileSync('taskkill', ['/PID', String(server.pid), '/T', '/F'], { stdio: 'ignore' });
    else server.kill();
    await gone;
  }
  fs.rmSync(work, { recursive: true, force: true, maxRetries: 5 });
});

beforeEach(async () => {
  page = await (await browser.newContext()).newPage();
  page.setDefaultTimeout(15_000);
  pageErrors = [];
  page.on('pageerror', (error) => pageErrors.push(error.message));
});

afterEach(async () => {
  await page.context().close();
  assert.deepEqual(pageErrors, [], 'no uncaught error in the page');
});

async function signIn(username, password) {
  await page.getByLabel('Username or email').fill(username);
  await page.getByLabel('Password', { exact: true }).fill(password);
  await page.getByRole('button', { name: /^sign in/i }).click();
}

const card = (name) => page.locator('input[aria-label="Session name"]').and(page.locator(`[title="${name}"]`));

test('a wrong password is refused and the right one opens the dashboard', async () => {
  await page.goto(base);
  await signIn(ADMIN[0], 'not-the-password');
  await page.getByRole('alert').filter({ hasText: /./ }).waitFor();
  await signIn(...ADMIN);
  await card('Finished station').waitFor();
});

test('a finished session opens on its marks, and a new name survives a reload', async () => {
  await page.goto(base);
  await signIn(...ADMIN);
  const name = card('Finished station');
  await name.fill('Renamed station');
  await name.press('Enter');
  await card('Renamed station').waitFor();
  await page.reload();
  await card('Renamed station').waitFor();

  await page.goto(`${base}/#/session/e2e-finished-session`);
  await page.getByText('Hello, I am the pharmacist.').first().waitFor();
  await page.getByRole('tab', { name: /content/i }).click();
  await page.getByText('Explains the treatment').first().waitFor();
  await page.getByText('67%').first().waitFor();
});

test('an uploaded recording is stored whole and waits in the queue', async () => {
  const video = path.join(work, 'station.mp4');
  execFileSync('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=320x240:rate=10:duration=3', '-f', 'lavfi',
    '-i', 'sine=duration=3', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest', '-y', video]);
  await page.goto(base);
  await signIn(...ADMIN);
  await page.locator('input[type=file][accept="video/*"]').setInputFiles(video);
  await page.locator('input[type=file][accept*="pdf"]').first().setInputFiles(path.join(ROOT, 'rubrics', 'PHR1012 OSCE Rubric.pdf'));
  await page.getByRole('button', { name: 'Upload and start assessment' }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel(/session name/i).fill('Uploaded station');
  await dialog.getByRole('button', { name: 'Upload and start assessment' }).click();
  await card('Uploaded station').waitFor();

  const token = await page.evaluate(() => sessionStorage.getItem('osce-ai-marker:auth-token'));
  const find = async () => {
    const answer = await fetch(`${base}/api/sessions?q=Uploaded`, { headers: { Authorization: `Bearer ${token}` } });
    return (await answer.json()).sessions[0];
  };
  const deadline = Date.now() + 30_000;
  let session = await find();
  while (session.status !== 'queued' && Date.now() < deadline) {
    await new Promise((resolve) => { setTimeout(resolve, 300); });
    session = await find();
  }
  assert.equal(session.status, 'queued', session.error || serverLog.slice(-2000));
  const stored = fs.readdirSync(path.join(work, 'storage', 'objects'), { recursive: true }).filter((name) => name.endsWith('.mp4'));
  assert.equal(stored.length, 1);
  assert.deepEqual(fs.readFileSync(path.join(work, 'storage', 'objects', stored[0])), fs.readFileSync(video));
});

test('an invited marker activates the account, signs in and is kept out of Users', async () => {
  await page.goto(base);
  await signIn(...ADMIN);
  await page.locator('input[aria-label="Session name"]').first().waitFor();
  await page.goto(`${base}/#/users`);
  await page.locator('#invite-email').fill('marker@example.edu');
  const answered = page.waitForResponse((r) => r.url().endsWith('/api/admin/users') && r.request().method() === 'POST');
  await page.locator('#invite-email').press('Enter');
  const { inviteLink } = await (await answered).json();
  await page.context().close();

  page = await (await browser.newContext()).newPage();
  page.setDefaultTimeout(15_000);
  page.on('pageerror', (error) => pageErrors.push(error.message));
  await page.goto(inviteLink);
  await page.getByLabel('New password').fill('a-marker-password');
  await page.getByLabel('Confirm password').fill('a-marker-password');
  await page.getByRole('button', { name: 'Activate account' }).click();
  await page.getByRole('button', { name: 'Go to sign in' }).click();
  await signIn('marker@example.edu', 'a-marker-password');
  await page.locator('input[aria-label="Session name"]').first().waitFor();
  assert.equal(await page.getByRole('button', { name: 'Users', exact: true }).count(), 0);
  await page.goto(`${base}/#/users`);
  await page.waitForURL((url) => !url.hash.includes('users'));
});

test('every page loaded on demand opens', async () => {
  await page.goto(base);
  await signIn(...ADMIN);
  await page.locator('input[aria-label="Session name"]').first().waitFor();
  for (const [route, heading] of [
    ['settings', 'Settings'], ['analytics', 'Score Analytics'], ['rubric', 'Communication Rubric'], ['users', 'Users'], ['account', /account/i],
  ]) {
    await page.goto(`${base}/#/${route}`);
    await page.getByRole('heading', { level: 1, name: heading }).waitFor();
    await page.locator('main [aria-busy="true"]').first().waitFor({ state: 'detached' });
  }
});
