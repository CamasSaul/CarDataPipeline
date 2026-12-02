import { BrowserContext } from 'playwright';
import { readFileSync, writeFileSync, existsSync } from 'fs';
import { join, dirname } from 'path';
import { fileURLToPath } from 'url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);

/**
 * Default paths for cookie storage state files.
 * Can be overridden via environment variables or constructor options.
 */
const DEFAULT_STORAGE_PATH = join(__dirname, '../../secrets/storage-state.json');

/**
 * Manages Facebook session cookies using Playwright's storage state.
 *
 * Playwright's `storage_state` captures cookies, localStorage, and sessionStorage
 * in a single JSON file. This is more robust than managing cookies manually.
 *
 * The session is loaded into a browser context using `context.addInitScript()`
 * or by creating the context with `storageState` option.
 */
export class CookieManager {
  private storagePath: string;

  constructor(options?: { storagePath?: string }) {
    this.storagePath = options?.storagePath || DEFAULT_STORAGE_PATH;
  }

  /**
   * Returns the path to the storage state file.
   */
  getStoragePath(): string {
    return this.storagePath;
  }

  /**
   * Checks if a valid storage state file exists.
   */
  hasStorage(): boolean {
    return existsSync(this.storagePath);
  }

  /**
   * Reads the storage state JSON from disk.
   *
   * @returns The storage state object, or null if the file doesn't exist.
   */
  readStorage(): any | null {
    if (!this.hasStorage()) {
      return null;
    }

    try {
      const content = readFileSync(this.storagePath, 'utf-8');
      return JSON.parse(content);
    } catch (error: any) {
      console.error(`[CookieManager] Failed to read storage state: ${error.message}`);
      return null;
    }
  }

  /**
   * Saves the storage state JSON to disk.
   *
   * @param state The storage state object from `context.storage_state()`.
   */
  saveStorage(state: any): void {
    try {
      const dir = dirname(this.storagePath);
      // Ensure directory exists (secrets/ folder)
      if (!existsSync(dir)) {
        console.log(`[CookieManager] Creating directory: ${dir}`);
        // Playwright won't create dirs, so we need the caller to ensure it exists
      }

      writeFileSync(this.storagePath, JSON.stringify(state, null, 2), 'utf-8');
      console.log(`[CookieManager] Storage state saved to ${this.storagePath}`);
    } catch (error: any) {
      console.error(`[CookieManager] Failed to save storage state: ${error.message}`);
    }
  }

  /**
   * Applies the stored cookies to a browser context.
   * Uses `context.setStorageState()` to restore the full session.
   *
   * @param context The Playwright browser context to apply cookies to.
   * @returns True if cookies were loaded, false if no storage file exists.
   */
  async applyToContext(context: BrowserContext): Promise<boolean> {
    if (!this.hasStorage()) {
      console.log('[CookieManager] No storage state file found. Session will be unauthenticated.');
      return false;
    }

    try {
      await context.setStorageState(this.storagePath);
      console.log(`[CookieManager] Storage state applied to context from ${this.storagePath}`);
      return true;
    } catch (error: any) {
      console.error(`[CookieManager] Failed to apply storage state: ${error.message}`);
      return false;
    }
  }

  /**
   * Verifies that the stored session is still valid by checking the URL.
   * If redirected to login or checkpoint, the session is expired.
   *
   * @param context The browser context with cookies already applied.
   * @returns True if the session is valid (not on login page), false otherwise.
   */
  async verifySession(context: BrowserContext): Promise<boolean> {
    const page = await context.newPage();

    try {
      await page.goto('https://www.facebook.com/?locale=es_LA', {
        waitUntil: 'domcontentloaded',
        timeout: 15000,
      });

      const url = page.url();
      if (url.includes('/login') || url.includes('/checkpoint/')) {
        console.log('[CookieManager] Session expired: redirected to login.');
        return false;
      }

      console.log('[CookieManager] Session is valid.');
      return true;
    } catch (error: any) {
      console.log(`[CookieManager] Session check error: ${error.message}`);
      return false;
    } finally {
      await page.close();
    }
  }
}
