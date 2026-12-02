import { Page } from 'playwright';

/**
 * Represents a post or element extracted during scraping.
 */
export interface ScrapePost {
  text: string;
  contentHash: string;
}

/**
 * Generic result of a scraping operation.
 */
export interface ScrapedData {
  posts: ScrapePost[];
  scrapedAt: string;
  status: 'success' | 'error' | 'invalid';
  error?: string;
  /**
   * Number of posts filtered out by the driver (too short, "See more",
   * "See original", duplicates by text similarity).
   */
  invalidPosts?: number;
}

/**
 * Configurable options for a driver.
 */
export interface DriverOptions {
  similarityThreshold?: number;
  minPostLength?: number;
  /**
   * Maximum time in milliseconds for preparePage() to run.
   * Default: 60000 (1 minute).
   */
  prepareTimeoutMs?: number;
}

/**
 * Interface that every scraper driver must implement.
 * Each site (Facebook, Mercado Libre, etc.) will have its own driver
 * with specific logic to interact with the page and extract data.
 */
export interface ScraperDriver {
  /**
   * Driver identifier name (e.g., 'facebook', 'mercadolibre').
   */
  name: string;

  /**
   * Configurable driver options.
   */
  options: DriverOptions;

  /**
   * Prepares the page after navigating to the URL.
   * For example: scrolling, clicking buttons to expand content,
   * waiting for dynamic elements to load.
   *
   * @param page The Playwright page already navigated to the URL.
   */
  preparePage(page: Page): Promise<void>;

  /**
   * Extracts posts or elements from the page.
   *
   * @param page The prepared Playwright page.
   * @returns Array of raw extracted texts.
   */
  extractRawPosts(page: Page): Promise<string[]>;

}
