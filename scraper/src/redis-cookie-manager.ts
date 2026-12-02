import { BrowserContext } from 'playwright';
import { Redis } from 'ioredis';

/**
 * Manages Facebook session cookies using Redis as shared storage.
 *
 * All workers connect to the same Redis instance and share a single
 * Facebook session. Only one worker performs login when cookies expire,
 * and the others wait for fresh cookies to appear in Redis.
 *
 * Redis keys:
 * - `facebook:cookies:storage-state` — JSON string (Playwright storage state).
 * - `facebook:cookies:updated_at` — Unix timestamp (seconds) of last cookie update.
 */
export class RedisCookieManager {
  private redis: Redis;
  private storageKey: string;
  private timestampKey: string;

  constructor(redis: Redis, options?: { storageKey?: string; timestampKey?: string }) {
    this.redis = redis;
    this.storageKey = options?.storageKey || 'facebook:cookies:storage-state';
    this.timestampKey = options?.timestampKey || 'facebook:cookies:updated_at';
  }

  /**
   * Returns the Redis key for the storage state.
   */
  getStorageKey(): string {
    return this.storageKey;
  }

  /**
   * Alias for getStorageKey() to maintain compatibility with CookieManager interface.
   */
  getStoragePath(): string {
    return this.storageKey;
  }

  /**
   * Checks if a valid storage state exists in Redis.
   */
  async hasStorage(): Promise<boolean> {
    try {
      const exists = await this.redis.exists(this.storageKey);
      return exists === 1;
    } catch (error: any) {
      console.error(`[RedisCookieManager] Failed to check storage: ${error.message}`);
      return false;
    }
  }

  /**
   * Reads the storage state JSON from Redis.
   *
   * @returns The storage state object, or null if not found.
   */
  async readStorage(): Promise<any | null> {
    try {
      const raw = await this.redis.get(this.storageKey);
      if (!raw) {
        return null;
      }
      return JSON.parse(raw);
    } catch (error: any) {
      console.error(`[RedisCookieManager] Failed to read storage: ${error.message}`);
      return null;
    }
  }

  /**
   * Saves the storage state JSON to Redis and updates the timestamp.
   *
   * @param state The storage state object from `context.storageState()`.
   */
  async saveStorage(state: any): Promise<void> {
    try {
      const json = JSON.stringify(state);
      const timestamp = Math.floor(Date.now() / 1000);
      // Use MSET for atomic write of both keys
      await this.redis.mset(this.storageKey, json, this.timestampKey, String(timestamp));
      console.log(`[RedisCookieManager] Storage state saved to Redis (${json.length} bytes)`);
    } catch (error: any) {
      console.error(`[RedisCookieManager] Failed to save storage: ${error.message}`);
    }
  }

  /**
   * Applies the stored cookies to a browser context.
   * Uses `context.setStorageState()` to restore the full session.
   *
   * @param context The Playwright browser context to apply cookies to.
   * @returns True if cookies were loaded, false if no storage exists in Redis.
   */
  async applyToContext(context: BrowserContext): Promise<boolean> {
    const storage = await this.readStorage();
    if (!storage) {
      console.log('[RedisCookieManager] No storage state found in Redis. Session will be unauthenticated.');
      return false;
    }

    try {
      await context.setStorageState(storage);
      console.log('[RedisCookieManager] Storage state applied to context from Redis');
      return true;
    } catch (error: any) {
      console.error(`[RedisCookieManager] Failed to apply storage state: ${error.message}`);
      return false;
    }
  }

  /**
   * Returns the Unix timestamp (seconds) of the last cookie update.
   *
   * @returns The timestamp, or null if never updated.
   */
  async getUpdatedAt(): Promise<number | null> {
    try {
      const raw = await this.redis.get(this.timestampKey);
      if (!raw) {
        return null;
      }
      return parseInt(raw, 10);
    } catch (error: any) {
      console.error(`[RedisCookieManager] Failed to read updated_at: ${error.message}`);
      return null;
    }
  }

  /**
   * Waits until the cookies are updated (timestamp changes) or timeout.
   *
   * @param beforeTimestamp The timestamp to wait for a change from.
   * @param timeoutMs Maximum milliseconds to wait.
   * @returns True if cookies were updated, false if timed out.
   */
  async waitForUpdate(beforeTimestamp: number | null, timeoutMs: number): Promise<boolean> {
    const deadline = Date.now() + timeoutMs;
    const checkInterval = 2000; // Check every 2 seconds

    while (Date.now() < deadline) {
      const current = await this.getUpdatedAt();
      if (current !== null && current !== beforeTimestamp) {
        console.log(`[RedisCookieManager] Cookies updated in Redis (timestamp: ${current})`);
        return true;
      }
      await new Promise(resolve => setTimeout(resolve, checkInterval));
    }

    console.log(`[RedisCookieManager] Timed out waiting for cookie update after ${timeoutMs}ms`);
    return false;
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
        console.log('[RedisCookieManager] Session expired: redirected to login.');
        return false;
      }

      console.log('[RedisCookieManager] Session is valid.');
      return true;
    } catch (error: any) {
      console.log(`[RedisCookieManager] Session check error: ${error.message}`);
      return false;
    } finally {
      await page.close();
    }
  }
}
