/**
 * Auto-auth module — detects Facebook session status and performs
 * automatic login if needed, then resumes the task.
 *
 * Flow:
 * 1. Try to load existing cookies from storage state.
 * 2. Navigate to Facebook and check if the session is valid.
 * 3. If redirected to login or session expired, perform auto-login via registration trick.
 * 4. Return a browser context with a valid session.
 *
 * Uses Firefox to avoid bot detection.
 *
 * IMPORTANT: The Facebook registration form always appears in English regardless
 * of the session language. The login page URL uses `?locale=es_LA` so that the
 * resulting session is in Spanish, but the form fields use the exact same English
 * labels as the original `cookies.py`.
 */

import { firefox, Browser, BrowserContext } from 'playwright';
import { CookieManager } from './cookie-manager.js';
import { RedisCookieManager } from './redis-cookie-manager.js';
import { mkdirSync, existsSync } from 'fs';
import { dirname as pathDirname } from 'path';

/**
 * Union type for cookie managers — supports both file-based and Redis-based storage.
 */
type AnyCookieManager = CookieManager | RedisCookieManager;

const FACEBOOK_LOGIN_URL = 'https://www.facebook.com/login/?locale=es_LA';
const FACEBOOK_HOME_URL = 'https://www.facebook.com/?locale=es_LA';


/**
 * Loads Facebook credentials from environment variables.
 *
 * @returns The credentials object with `user` and `password`.
 * @throws Error if the environment variables are not set.
 */
function loadCredentials(): { user: string; password: string } {
  const user = process.env.FACEBOOK_USERNAME;
  const password = process.env.FACEBOOK_PASSWORD;

  if (!user || !password) {
    throw new Error(
      'Facebook credentials not found in environment variables.\n' +
      'Set FACEBOOK_USERNAME and FACEBOOK_PASSWORD in your .env file.'
    );
  }

  return { user, password };
}

/**
 * Checks whether the current page indicates a valid Facebook session.
 *
 * Returns false if:
 * - The URL contains /login or /checkpoint/ (redirected to login).
 * - The page contains a visible login button, which means we're on a
 *   Facebook page (e.g., a group) but not actually logged in.
 *
 * @param page The Playwright page to check.
 * @returns True if the user appears to be logged in.
 */
async function isSessionValid(page: any): Promise<boolean> {
  const url = page.url();

  // Quick rejection: redirected to login or checkpoint
  if (url.includes('/login') || url.includes('/checkpoint/')) {
    console.log(`[AutoAuth] Session invalid: ${url}`);
    return false;
  }

  // Wait a moment for the page to render so login elements are visible
  await page.waitForTimeout(1500);

  // Check for a visible login button on the page.
  // Facebook shows a login button when navigating to a group without a session,
  // even though the URL is the group URL (not /login).
  try {
    // Common login button selectors on Facebook pages when not logged in
    const loginSelectors = [
      'a[href*="/login"]',
      'a:has-text("Iniciar sesión")',
      'a:has-text("Inicia sesión")',
      '[data-testid="login-button"]',
    ];

    for (const selector of loginSelectors) {
      try {
        const loginBtn = page.locator(selector).first();
        const isVisible = await loginBtn.isVisible().catch(() => false);
        if (isVisible) {
          console.log(`[AutoAuth] Session invalid: found login button "${selector}" on ${url}`);
          return false;
        }
      } catch {
        // Try next selector
      }
    }
  } catch {
    // Fallback: if detection fails, assume session is valid
  }

  console.log(`[AutoAuth] Session valid: ${url}`);
  return true;
}

/**
 * Performs automatic Facebook login using the "Create new account" trick.
 * Fills the registration form with fictitious data but real credentials.
 * Facebook detects the existing account and logs in directly, skipping captcha.
 *
 * This follows the exact same flow as the original Python `cookies.py`.
 * The registration form always appears in English (Facebook's global portal),
 * but the login page URL uses `/es_es/` so the resulting session is in Spanish.
 *
 * Steps:
 * 1. Navigate to Spanish login page
 * 2. Click "Create new account"
 * 3. Fill the registration form (English labels, as Facebook always shows them)
 * 4. Click "Submit"
 * 5. Wait for and click "I agree" (terms acceptance)
 * 6. Wait for Spanish profile button "Tu perfil" to appear
 *
 * @param page The Playwright page to use for login.
 * @param creds The Facebook credentials.
 * @returns True if login was successful.
 */
async function performAutoLogin(page: any, creds: { user: string; password: string }): Promise<boolean> {
  console.log('[AutoAuth] Performing auto-login via registration trick...');

  // Navigate to Spanish login page — ensures session language is Spanish
  console.log(`[AutoAuth] Navigating to ${FACEBOOK_LOGIN_URL}`);
  await page.goto(FACEBOOK_LOGIN_URL, { waitUntil: 'domcontentloaded', timeout: 30000 });
  console.log(`[AutoAuth] Login page loaded: ${page.url()}`);
  console.log(`[AutoAuth] Page title: ${await page.title()}`);

  // Wait a moment for the page to fully render
  await page.waitForTimeout(2000);

  // Click "Crear cuenta nueva" to open the registration form
  // With ?locale=es_LA, the entire login page and registration form are in Spanish
  console.log('[AutoAuth] Clicking "Crear cuenta nueva"...');
  const createAccountBtn = page.getByText('Crear cuenta nueva');
  await createAccountBtn.waitFor({ state: 'visible', timeout: 15000 });
  await createAccountBtn.click();
  console.log('[AutoAuth] Registration form should be open now');

  // Wait for the form to appear
  await page.waitForTimeout(1000);
  console.log(`[AutoAuth] Current URL: ${page.url()}`);

  // Fill the registration form fields — all in Spanish with ?locale=es_LA
  console.log('[AutoAuth] Filling registration form...');

  // First name (Nombre)
  console.log('[AutoAuth]   Filling Nombre...');
  await page.getByText('Nombre').first().fill('Cookies');
  console.log('[AutoAuth]   ✓ Nombre');

  // Last name (Apellido)
  console.log('[AutoAuth]   Filling Apellido...');
  await page.getByText('Apellido').first().fill('Extractor');
  console.log('[AutoAuth]   ✓ Apellido');

  // Date of birth: Month (Mes)
  console.log('[AutoAuth]   Filling Mes...');
  await page.getByRole('combobox').filter({ hasText: 'Mes' }).click();
  await page.getByText('Enero').click();
  console.log('[AutoAuth]   ✓ Mes');

  // Date of birth: Day (Día)
  console.log('[AutoAuth]   Filling Día...');
  await page.getByRole('combobox').filter({ hasText: 'Día' }).click();
  await page.getByRole('listbox').getByText('1', { exact: true }).click();
  console.log('[AutoAuth]   ✓ Día');

  // Date of birth: Year (Año)
  console.log('[AutoAuth]   Filling Año...');
  await page.getByRole('combobox').filter({ hasText: 'Año' }).click();
  await page.getByText('2000').click();
  console.log('[AutoAuth]   ✓ Año');

  // Gender — "Selecciona tu género" (confirmed from debug output)
  console.log('[AutoAuth]   Filling Género...');
  await page.getByRole('combobox').filter({ hasText: 'Selecciona tu género' }).click();
  await page.getByRole('listbox').getByText('Hombre', { exact: true }).click();
  console.log('[AutoAuth]   ✓ Género');

  // Email / phone (real credential) — "Número de celular o correo electrónico"
  console.log('[AutoAuth]   Filling Email...');
  await page.getByLabel('Número de celular o correo electrónico').fill(creds.user);
  console.log('[AutoAuth]   ✓ Email');

  // Password (real credential) — "Contraseña"
  console.log('[AutoAuth]   Filling Password...');
  await page.getByLabel('Contraseña').fill(creds.password);
  console.log('[AutoAuth]   ✓ Password');

  // Submit the form (Enviar)
  console.log('[AutoAuth] Submitting form...');
  await page.getByText('Enviar').first().click();

  // Accept terms and conditions — critical step!
  // After submit, Facebook shows a terms page with "Acepto" button in Spanish
  console.log('[AutoAuth] Waiting for terms acceptance button...');
  const agreeButton = page.getByText('Acepto', { exact: true });
  await agreeButton.waitFor({ state: 'visible' });
  console.log('[AutoAuth] Clicking "Acepto"...');
  await agreeButton.click();

  // After clicking "Acepto", Facebook redirects to the home page.
  // Wait a few seconds for the redirect and session to settle.
  console.log('[AutoAuth] Waiting for redirect after "Acepto"...');
  await page.waitForTimeout(5000);

  // Check if we landed on a checkpoint page (captcha required)
  const currentUrl = page.url();
  if (currentUrl.includes('/checkpoint/')) {
    console.log('[AutoAuth] ⚠ Facebook checkpoint detected — captcha required.');
    console.log('[AutoAuth] Please solve the captcha manually in the browser window.');
    console.log('[AutoAuth] Waiting for you to solve it (up to 120 seconds)...');

    let solved = false;
    for (let i = 0; i < 24; i++) {
      await page.waitForTimeout(5000);
      const url = page.url();
      if (!url.includes('/checkpoint/')) {
        solved = true;
        console.log(`[AutoAuth] ✓ Checkpoint solved! Redirected to: ${url}`);
        break;
      }
    }

    if (!solved) {
      throw new Error('Checkpoint not solved in time. Please try again.');
    }
  }

  // Save cookies immediately after login, before returning.
  // This ensures cookies are saved even if the user closes the browser right after.
  console.log(`[AutoAuth] Login completed, current URL: ${page.url()}`);
  console.log('[AutoAuth] Saving cookies immediately...');
  // Note: cookies will be saved by the caller (autoAuth) after this function returns.
  // This block is kept for backward compatibility but the actual save happens in autoAuth().
  console.log('[AutoAuth] ✓ Cookies will be saved by caller.');

  return true;
}

/**
 * Result of the auto-auth process.
 */
export interface AutoAuthResult {
  /** The browser instance (caller must close it). */
  browser: Browser;
  /** The browser context with a valid session. */
  context: BrowserContext;
  /** The page used for session check/login — reuse it instead of creating a new one. */
  page: any;
  /** Whether cookies were loaded from storage. */
  cookiesLoaded: boolean;
  /** Whether auto-login was performed. */
  loginPerformed: boolean;
}

/**
 * Creates a browser context with a valid Facebook session.
 *
 * If stored cookies exist and are valid, uses them.
 * If no cookies or session expired, performs auto-login with credentials.
 *
 * Supports both file-based (CookieManager) and Redis-based (RedisCookieManager) storage.
 *
 * @param options Configuration options.
 * @param options.headless Whether to run the browser in headless mode.
 * @param options.cookieManager Optional CookieManager or RedisCookieManager instance (created if not provided).
 * @returns AutoAuthResult with browser, context, and status flags.
 */
export async function autoAuth(options?: {
  headless?: boolean;
  cookieManager?: AnyCookieManager;
}): Promise<AutoAuthResult> {
  const headless = options?.headless ?? true;
  const cookieManager = options?.cookieManager ?? new CookieManager();

  // Ensure the secrets directory exists (only for file-based CookieManager)
  if (cookieManager instanceof CookieManager) {
    const secretsDir = pathDirname(cookieManager.getStoragePath());
    if (!existsSync(secretsDir)) {
      mkdirSync(secretsDir, { recursive: true });
    }
  }

  // Launch Firefox browser
  const browser = await firefox.launch({
    headless,
  });

  // Browser context locale sets navigator.language and Accept-Language header.
  // Playwright converts 'es_LA' to the proper BCP 47 format internally.
  const context = await browser.newContext({
    viewport: { width: 1920, height: 1080 },
    locale: 'es_LA',
  });

  let cookiesLoaded = false;
  let loginPerformed = false;

  // Step 1: Try to load stored cookies
  // hasStorage() is sync for CookieManager, async for RedisCookieManager
  const hasStorage = 'then' in (cookieManager as any).hasStorage
    ? await (cookieManager as RedisCookieManager).hasStorage()
    : (cookieManager as CookieManager).hasStorage();

  if (hasStorage) {
    console.log('[AutoAuth] Loading stored cookies...');
    cookiesLoaded = await cookieManager.applyToContext(context);
  } else {
    console.log('[AutoAuth] No stored cookies found.');
  }

  const page = await context.newPage();

  try {
    // Step 2: Navigate to Facebook and check session
    console.log('[AutoAuth] Checking session status...');
    await page.goto(FACEBOOK_HOME_URL, {
      waitUntil: 'domcontentloaded',
      timeout: 15000,
    });

    const valid = await isSessionValid(page);

    if (valid) {
      console.log('[AutoAuth] Session is valid — no login needed.');
      return { browser, context, page, cookiesLoaded, loginPerformed: false };
    }

    // Step 3: Session invalid — perform auto-login
    console.log('[AutoAuth] Session invalid or expired. Attempting auto-login...');

    try {
      const creds = loadCredentials();
      loginPerformed = await performAutoLogin(page, creds);
    } catch (error: any) {
      console.error(`[AutoAuth] Failed to load credentials: ${error.message}`);
      throw new Error('Auto-login failed: credentials not available.');
    }

    if (!loginPerformed) {
      throw new Error('Auto-login failed: could not establish session.');
    }

    // Step 4: Save the new cookies
    console.log('[AutoAuth] Saving new session cookies...');
    const state = await context.storageState();
    // saveStorage() is sync for CookieManager, async for RedisCookieManager
    if ('then' in cookieManager.saveStorage) {
      await (cookieManager as RedisCookieManager).saveStorage(state);
    } else {
      (cookieManager as CookieManager).saveStorage(state);
    }

    return { browser, context, page, cookiesLoaded, loginPerformed };
  } catch (error: any) {
    await browser.close();
    throw error;
  }
}
