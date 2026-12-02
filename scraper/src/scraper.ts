import { firefox, Browser, BrowserContext, Page } from 'playwright';
import { ScraperDriver, ScrapedData } from './driver.js';
import { generateContentHash } from './hash-utils.js';
import { CookieManager } from './cookie-manager.js';
import { RedisCookieManager } from './redis-cookie-manager.js';
import { autoAuth } from './auto-auth.js';

/**
 * Thrown when the scraper detects that stored cookies are no longer valid
 * (e.g., a login popup appears). The worker should refresh cookies instead
 * of retrying the same scrape.
 */
export class CookiesExpiredError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'CookiesExpiredError';
  }
}

/**
 * Union type for cookie managers — supports both file-based and Redis-based storage.
 */
type AnyCookieManager = CookieManager | RedisCookieManager;

/**
 * Generic scraper that uses a driver for site-specific logic.
 * Manages the Playwright browser lifecycle and delegates extraction
 * to the provided driver.
 *
 * Supports automatic authentication: detects expired sessions, performs
 * auto-login with credentials, and resumes scraping transparently.
 */
export class Scraper {
  private browser: Browser | null = null;
  private context: BrowserContext | null = null;
  private page: Page | null = null;
  private driver: ScraperDriver;
  private delayBetweenRequests: number;
  private cookieManager: AnyCookieManager | null = null;

  constructor(
    driver: ScraperDriver,
    options: { delayBetweenRequests?: number; cookieManager?: AnyCookieManager } = {}
  ) {
    this.driver = driver;
    this.delayBetweenRequests = options.delayBetweenRequests ?? 2000;
    this.cookieManager = options.cookieManager ?? null;
  }

  /**
   * Initializes the browser and context with automatic authentication.
   *
   * If stored cookies exist and are valid, uses them.
   * If no cookies or session expired, performs auto-login with credentials.
   * If authentication fails, the worker stops with a fatal error.
   */
  async initialize(): Promise<void> {
    const headless = process.env.HEADLESS !== 'false';

    if (!this.cookieManager) {
      console.error('[Scraper] Fatal: No cookie manager configured. Worker cannot start without authentication.');
      process.exit(1);
    }

    try {
      // Use auto-auth: detects session, performs login if needed
      const result = await autoAuth({
        headless,
        cookieManager: this.cookieManager,
      });

      // Store browser, context, and the authenticated page
      this.browser = result.browser;
      this.context = result.context;
      this.page = result.page;

      if (result.loginPerformed) {
        console.log('[Scraper] Auto-login performed — session established.');
      } else if (result.cookiesLoaded) {
        console.log('[Scraper] Using stored cookies — session valid.');
      } else {
        console.log('[Scraper] Session established without stored cookies.');
      }
    } catch (error: any) {
      console.error(`[Scraper] Fatal: Auto-auth failed: ${error.message}. Worker stopping.`);
      process.exit(1);
    }
  }

  /**
   * Closes the browser and context.
   */
  async close(): Promise<void> {
    if (this.context) {
      await this.context.close();
      this.context = null;
    }
    if (this.browser) {
      await this.browser.close();
      this.browser = null;
    }
  }

  /**
   * Scrapes a URL using the configured driver.
   *
   * If the page redirects to a login page, automatically re-authenticates
   * and retries the scrape with a fresh authenticated context.
   * The entire scrape operation has a 10-minute timeout to prevent hanging.
   */
  async scrape(url: string): Promise<ScrapedData> {
    if (!this.context) {
      throw new Error('Browser not initialized. Call initialize() first.');
    }

    const result: ScrapedData = {
      posts: [],
      scrapedAt: new Date().toISOString(),
      status: 'error',
    };

    // 10-minute timeout for the entire scrape operation
    const scrapeTimeoutMs = 600000;
    let timeoutHandle: ReturnType<typeof setTimeout> | null = null;
    let timedOut = false;

    try {
      // Start timeout guard
      timeoutHandle = setTimeout(() => {
        timedOut = true;
        // Close the page to unblock any pending operations
        if (this.page) {
          this.page.close().catch(() => {});
        }
      }, scrapeTimeoutMs);

      // Reuse the page from autoAuth — it already has the session active.
      // If the page was closed (e.g., after re-auth), create a new one.
      let page: Page = this.page || await this.context.newPage();

      // Navigate to URL with Spanish locale forced
      const navUrl = url.includes('?')
        ? `${url}&locale=es_LA`
        : `${url}?locale=es_LA`;
      await page.goto(navUrl, {
        waitUntil: 'load',
        timeout: 30000,
      });

      // Check if we were redirected to login — if so, re-authenticate
      if (page.url().includes('/login')) {
        console.log(`[Scraper] Login redirect detected for ${url}. Re-authenticating...`);

        // Close the old page
        await page.close();

        // Close old browser and re-authenticate
        if (this.context) {
          await this.context.close();
        }
        if (this.browser) {
          await this.browser.close();
        }

        const authResult = await autoAuth({
          headless: true,
          cookieManager: this.cookieManager ?? undefined,
        });

        this.browser = authResult.browser;
        this.context = authResult.context;
        this.page = authResult.page;

        if (authResult.loginPerformed) {
          console.log('[Scraper] Re-authentication successful, resuming scrape.');
        }

        // Reuse the page from autoAuth — it already has the session
        page = this.page!;
        const navUrl = url.includes('?')
          ? `${url}&locale=es_LA`
          : `${url}?locale=es_LA`;
        await page.goto(navUrl, {
          waitUntil: 'load',
          timeout: 30000,
        });

        // Double-check after re-auth
        if (page.url().includes('/login')) {
          throw new Error('Still redirected to login after re-authentication. Session may be blocked.');
        }
      }

      // Keep the page reference for the next scrape
      this.page = page;

      // Check for login popup after navigation (even if URL didn't redirect to /login)
      // Some sites show a login modal overlay instead of redirecting
      if ('isLoginPopupBlocking' in this.driver) {
        const driverWithPopupCheck = this.driver as any;
        if (await driverWithPopupCheck.isLoginPopupBlocking(page)) {
          throw new CookiesExpiredError(
            'Login popup detected after navigation. Cookies are likely expired.'
          );
        }
      }

      // Let the driver prepare the page (scroll, clicks, etc.)
      try {
        await this.driver.preparePage(page);
      } catch (prepareError: any) {
        // If preparePage fails due to a login popup, signal cookie expiration
        if (prepareError.message.includes('Login popup')) {
          throw new CookiesExpiredError(
            `Cookies expired during page preparation: ${prepareError.message}`
          );
        }
        throw prepareError;
      }

      // Extract raw posts with the driver
      const rawPosts = await this.driver.extractRawPosts(page);

      // The driver may have its own deduplication logic
      // For Facebook, we use deduplicatePosts from FacebookDriver
      // For other drivers, posts are already clean
      let posts: any[] = rawPosts.map(text => ({
        text,
        contentHash: generateContentHash({ content: text }),
      }));
      let invalidCount = 0;

      // If the driver has a deduplicatePosts method, use it
      if ('deduplicatePosts' in this.driver) {
        const driverWithDedup = this.driver as any;
        const dedupResult = driverWithDedup.deduplicatePosts(rawPosts);
        posts = dedupResult.posts;
        invalidCount = dedupResult.invalidCount || 0;
      }

      result.posts = posts;
      result.invalidPosts = invalidCount;

      result.status = 'success';

      // Delay between requests to avoid rate limiting
      await new Promise(resolve => setTimeout(resolve, this.delayBetweenRequests));

    } catch (error: any) {
      // Let CookiesExpiredError propagate to the worker so it can refresh cookies
      if (error instanceof CookiesExpiredError) {
        throw error;
      }
      if (timedOut) {
        result.error = `Scrape timed out after ${scrapeTimeoutMs / 1000}s`;
        console.error(`[Scraper] ${result.error} for ${url}`);
      } else {
        result.error = error.message || 'Unknown error during scraping';
        result.status = 'error';
        console.error(`Error scraping ${url}:`, result.error);
      }
    } finally {
      if (timeoutHandle) {
        clearTimeout(timeoutHandle);
      }
    }

    return result;
  }
}
