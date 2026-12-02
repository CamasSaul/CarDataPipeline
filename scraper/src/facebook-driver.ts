import { Page } from 'playwright';
import { ScraperDriver, DriverOptions, ScrapePost } from './driver.js';
import { generateContentHash, textSimilarity } from './hash-utils.js';

/**
 * Facebook-specific driver.
 * Handles feed scrolling, post expansion, extraction via aria-posinset,
 * and deduplication by text similarity.
 */
export class FacebookDriver implements ScraperDriver {
  name = 'facebook';
  options: DriverOptions;

  private similarityThreshold: number;
  private minPostLength: number;
  private prepareTimeoutMs: number;

  constructor(opts: DriverOptions = {}) {
    this.similarityThreshold = opts.similarityThreshold ?? 0.8;
    this.minPostLength = opts.minPostLength ?? 30;
    this.prepareTimeoutMs = opts.prepareTimeoutMs ?? 60000; // 1 minute default
    this.options = {
      similarityThreshold: this.similarityThreshold,
      minPostLength: this.minPostLength,
      prepareTimeoutMs: this.prepareTimeoutMs,
    };
  }

  /**
   * Detects if a login/auth popup is blocking the page.
   * Returns true if a popup overlay is visible and cannot be closed.
   */
  async isLoginPopupBlocking(page: Page): Promise<boolean> {
    // Check for common login popup indicators
    const loginSelectors = [
      '[data-testid="modal-close"]',
      'div[role="dialog"]',
      'div.modalContent',
      '[data-testid="login-modal"]',
      'div[role="dialog"] button[aria-label="Close"]',
    ];

    for (const selector of loginSelectors) {
      try {
        const el = page.locator(selector).first();
        if (await el.isVisible({ timeout: 1000 })) {
          // Try to close it
          await this.closePopups(page);
          // Wait and check again
          await new Promise(resolve => setTimeout(resolve, 1000));
          // If the popup is still visible, it's blocking
          const stillVisible = await el.isVisible({ timeout: 500 }).catch(() => false);
          if (stillVisible) {
            return true;
          }
          return false;
        }
      } catch {
        // Not found, continue
      }
    }

    return false;
  }

  /**
   * Closes any popup overlays that block interaction with the page.
   * Facebook shows popups (login prompts, notifications, etc.) when not logged in.
   */
  async closePopups(page: Page): Promise<void> {
    await new Promise(resolve => setTimeout(resolve, 1000));

    // Try clicking the X button on common popup overlays
    const closeSelectors = [
      '[data-testid="modal-close"]',
      'div[role="dialog"] [data-testid="close-button"]',
      'button[aria-label="Close"]',
      'button.close-icon',
      '[role="dialog"] button:first-child',
    ];

    for (const selector of closeSelectors) {
      try {
        const closeBtn = page.locator(selector).first();
        if (await closeBtn.isVisible({ timeout: 1000 })) {
          await closeBtn.click({ timeout: 2000 });
          await new Promise(resolve => setTimeout(resolve, 500));
        }
      } catch {
        // Selector not found or not visible, try next
      }
    }

    // Press Escape key to close any remaining modals
    try {
      await page.keyboard.press('Escape');
      await new Promise(resolve => setTimeout(resolve, 500));
    } catch {
      // Escape may not work in all contexts
    }
  }

  /**
   * Prepares the page by closing popups, scrolling the feed and expanding posts.
   * Throws a TimeoutError if preparation exceeds the configured timeout.
   */
  async preparePage(page: Page): Promise<void> {
    const deadline = Date.now() + this.prepareTimeoutMs;

    // Close any popup overlays before scrolling
    await this.closePopups(page);

    console.log(`[FacebookDriver] Starting scroll loop for ${this.prepareTimeoutMs / 1000}s...`);

    while (Date.now() < deadline) {
      // Check if a login popup appeared during scrolling
      if (await this.isLoginPopupBlocking(page)) {
        throw new Error('Login popup appeared and could not be closed. Scraping aborted.');
      }

      // Incremental scroll: 5 micro-scrolls of 180px each
      for (let j = 0; j < 5; j++) {
        await page.mouse.wheel(0, 180);
        await new Promise(resolve => setTimeout(resolve, 100));
      }

      // Click expansion buttons to expand truncated posts (both English and Spanish UI)
      await this.clickButtons(page, 'See more');
      await this.clickButtons(page, 'Ver más');
      await this.clickButtons(page, 'See original');
      await this.clickButtons(page, 'Ver original');
    }

    console.log(`[FacebookDriver] Scroll loop completed after ${this.prepareTimeoutMs / 1000}s.`);
  }

  /**
   * Clicks all visible buttons with the specified name.
   * Iterates backward to avoid issues with the changing DOM.
   */
  private async clickButtons(page: Page, buttonName: string): Promise<number> {
    try {
      const buttons = page.getByRole('button', { name: buttonName });
      const count = await buttons.count();
      let clicked = 0;

      for (let i = count - 1; i >= 0; i--) {
        const button = buttons.nth(i);
        try {
          if (!await button.isVisible()) {
            continue;
          }
          await button.click({ timeout: 1500 });
          clicked++;
          await new Promise(resolve => setTimeout(resolve, 50));
        } catch {
          // Button no longer available, continue
        }
      }

      return clicked;
    } catch {
      return 0;
    }
  }

  /**
   * Extracts posts from the Facebook feed using aria-posinset.
   * Uses a TreeWalker to iterate individual text nodes, filtering out
   * Facebook UI noise (repeated "Facebook" strings, short fragments, pure numbers).
   */
  async extractRawPosts(page: Page): Promise<string[]> {
    const rawPosts = await page.evaluate(({ minLength }: { minLength: number }) => {
      const feed = document.querySelector('[role="feed"]');
      if (!feed) return [];

      const posts = feed.querySelectorAll('[aria-posinset]');
      const results: string[] = [];

      posts.forEach((post: Element) => {
        // Walk all text nodes inside the post, filtering noise
        const meaningfulTexts: string[] = [];
        const walker = document.createTreeWalker(post, NodeFilter.SHOW_TEXT, null);
        let node: Node | null;
        while ((node = walker.nextNode())) {
          let text = (node.textContent || '').replace(/\s+/g, ' ').trim();
          // Skip pure "Facebook" noise (repeated "Facebook" strings)
          if (/^Facebook+$/.test(text)) continue;
          // Skip very short text fragments
          if (text.length < 3) continue;
          // Skip UI-only text that's just numbers or symbols
          if (/^[0-9+\-]{1,3}$/.test(text)) continue;
          meaningfulTexts.push(text);
        }

        // Join all meaningful text into one clean string
        const cleanText = meaningfulTexts.join(' ').replace(/\s+/g, ' ').trim();

        // Filter out very short posts
        if (cleanText.length < minLength) return;

        // If "See more" or "Ver más" appears, the post was not expanded correctly
        if (cleanText.includes('See more') || cleanText.includes('Ver más')) return;

        results.push(cleanText);
      });

      return results;
    }, { minLength: this.minPostLength });

    return rawPosts;
  }

  /**
   * Filters duplicate posts using text similarity.
   * If two texts have more than the threshold similarity, they are considered the same post
   * and the longer one is kept.
   *
   * @returns Object with the unique posts array and the count of filtered (invalid) posts.
   */
  deduplicatePosts(rawPosts: string[]): { posts: ScrapePost[]; invalidCount: number } {
    const uniquePosts: ScrapePost[] = [];
    let invalidCount = 0;

    for (const rawText of rawPosts) {
      let isDuplicate = false;

      for (let i = 0; i < uniquePosts.length; i++) {
        const similarity = textSimilarity(uniquePosts[i].text, rawText);

        if (similarity > this.similarityThreshold) {
          isDuplicate = true;
          invalidCount++;
          if (rawText.length > uniquePosts[i].text.length) {
            uniquePosts[i] = {
              text: rawText,
              contentHash: generateContentHash({ content: rawText }),
            };
          }
          break;
        }
      }

      if (!isDuplicate) {
        uniquePosts.push({
          text: rawText,
          contentHash: generateContentHash({ content: rawText }),
        });
      }
    }

    return { posts: uniquePosts, invalidCount };
  }
}
