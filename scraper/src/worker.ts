import { Redis } from 'ioredis';
import { Scraper, CookiesExpiredError } from './scraper.js';
import { ScrapedData } from './driver.js';
import { FacebookDriver } from './facebook-driver.js';
import { CookieManager } from './cookie-manager.js';
import { RedisCookieManager } from './redis-cookie-manager.js';
import { readFileSync } from 'fs';
import { parseDocument } from 'yaml';
import { join, dirname } from 'path';
import { fileURLToPath } from 'url';

/**
 * Union type for cookie managers — supports both file-based and Redis-based storage.
 */
type AnyCookieManager = CookieManager | RedisCookieManager;

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);

interface ScrapeTask {
  url: string;
  taskId?: string;
}

/**
 * Metrics collected by the worker during a scrape operation.
 * The orchestrator will complete these with DB insert results.
 */
interface ScrapeMetrics {
  task_id: string;
  worker_id: string;
  scraping_time_seconds: number;
  scraped_posts_count: number;
  invalid_rows_count: number;
}

interface ScrapeResult {
  taskId?: string;
  url: string;
  data: ScrapedData;
  workerId: string;
  completedAt: string;
  metrics: ScrapeMetrics;
}

interface ErrorResult {
  taskId?: string;
  url: string;
  error: string;
  workerId: string;
  failedAt: string;
}

export class ScraperWorker {
  private redis: Redis;
  private scraper: Scraper;
  private cookieManager: AnyCookieManager;
  private workerId: string;
  private running: boolean = false;
  private pollInterval: number;
  private maxRetries: number;
  private retryDelay: number;
  private refreshTimeoutMs: number;

  private queues = {
    tasks: 'scrape_tasks',
    results: 'scrape_results',
    errors: 'scrape_errors',
    cookieRefresh: 'cookie_refresh_requests',
  };

  constructor(redisConfig: { host: string; port: number; password?: string }) {
    this.redis = new Redis({
      host: redisConfig.host,
      port: redisConfig.port,
      password: redisConfig.password || undefined,
      retryStrategy: (times: number) => Math.min(times * 500, 5000),
    });

    // Load configuration (supports CONFIG_PATH env var for Docker containers)
    const configPath = process.env.CONFIG_PATH || join(__dirname, '../../config/settings.yaml');
    const config = parseDocument(readFileSync(configPath, 'utf-8')).toJSON() as any;

    // Create the Facebook driver with configuration options
    const facebookDriver = new FacebookDriver({
      similarityThreshold: config.scraper?.similarity_threshold,
      minPostLength: config.scraper?.min_post_length,
      prepareTimeoutMs: config.scraper?.prepare_timeout_ms,
    });

    // Use RedisCookieManager for shared cookies across workers, or fall back to file-based
    const useRedisCookies = process.env.USE_REDIS_COOKIES !== 'false';
    if (useRedisCookies) {
      this.cookieManager = new RedisCookieManager(this.redis);
      console.log('[Worker] Using RedisCookieManager for shared cookie storage');
    } else {
      this.cookieManager = new CookieManager();
      console.log('[Worker] Using file-based CookieManager');
    }

    // Create the generic scraper with the driver and cookie manager
    this.scraper = new Scraper(facebookDriver, {
      delayBetweenRequests: config.playwright?.delay_between_requests,
      cookieManager: this.cookieManager,
    });

    this.workerId = `worker-${Date.now()}-${Math.random().toString(36).substr(2, 9)}`;
    this.pollInterval = config.orchestrator?.poll_interval || 1000;
    this.maxRetries = config.scraper?.max_retries || 3;
    this.retryDelay = config.scraper?.retry_delay || 5000;
    this.refreshTimeoutMs = config.cookies?.refresh_timeout_ms || 120000; // 2 minutes default

    // Handle Redis connection events
    this.redis.on('connect', () => {
      console.log(`[${this.workerId}] Connected to Redis`);
    });

    this.redis.on('error', (error: Error) => {
      console.error(`[${this.workerId}] Redis error:`, error.message);
    });
  }

  /**
   * Start the worker loop.
   * On startup, check if cookies exist in Redis. If not, try to become the
   * cookie refresh worker via BLPOP on the cookie_refresh_requests queue.
   */
  async start(): Promise<void> {
    console.log(`[${this.workerId}] Starting scraper worker...`);

    try {
      // Before initializing, check if cookies exist in Redis.
      // If not, request a refresh. Only one worker will perform the login.
      await this.ensureCookiesAvailable();

      await this.scraper.initialize();
      this.running = true;

      console.log(`[${this.workerId}] Worker started. Polling for tasks...`);
      await this.workLoop();
    } catch (error: any) {
      console.error(`[${this.workerId}] Failed to start worker:`, error.message);
      throw error;
    }
  }

  /**
   * Ensures that cookies are available in Redis before the worker starts.
   * If no cookies exist, requests a refresh. Only one worker performs the login.
   */
  private async ensureCookiesAvailable(): Promise<void> {
    const hasStorage = 'then' in this.cookieManager.hasStorage
      ? await (this.cookieManager as RedisCookieManager).hasStorage()
      : (this.cookieManager as CookieManager).hasStorage();

    if (hasStorage) {
      console.log(`[${this.workerId}] Cookies found in storage. Proceeding.`);
      return;
    }

    console.log(`[${this.workerId}] No cookies found. Requesting refresh...`);

    // Try to become the refresh worker via BLPOP with a short timeout
    // If no one else is refreshing, this worker will do it
    await this.redis.rpush(this.queues.cookieRefresh, JSON.stringify({
      workerId: this.workerId,
      timestamp: Date.now(),
    }));

    // Try to claim the refresh task atomically
    const claimed = await this.redis.lpop(this.queues.cookieRefresh);
    if (claimed) {
      console.log(`[${this.workerId}] Claimed cookie refresh task. Performing login...`);
      await this.performCookieRefresh();
      return;
    }

    // Another worker claimed it — wait for cookies to appear
    console.log(`[${this.workerId}] Another worker is refreshing cookies. Waiting...`);
    const refreshed = await (this.cookieManager as RedisCookieManager).waitForUpdate(
      null,
      this.refreshTimeoutMs
    );
    if (!refreshed) {
      console.error(`[${this.workerId}] Timed out waiting for cookie refresh.`);
      throw new Error('Cookie refresh timed out during startup');
    }
    console.log(`[${this.workerId}] Cookies refreshed by another worker. Proceeding.`);
  }

  /**
   * Performs the cookie refresh: runs auto-auth and saves fresh cookies to Redis.
   */
  private async performCookieRefresh(): Promise<void> {
    console.log(`[${this.workerId}] Performing cookie refresh (login)...`);
    // The scraper.initialize() will call autoAuth() which will perform login
    // and save cookies via the cookieManager (RedisCookieManager).
    // We need a fresh scraper instance for this.
    const { Scraper } = await import('./scraper.js');
    const { FacebookDriver } = await import('./facebook-driver.js');

    const configPath = process.env.CONFIG_PATH || join(__dirname, '../../config/settings.yaml');
    const config = parseDocument(readFileSync(configPath, 'utf-8')).toJSON() as any;

    const facebookDriver = new FacebookDriver({
      similarityThreshold: config.scraper?.similarity_threshold,
      minPostLength: config.scraper?.min_post_length,
      prepareTimeoutMs: config.scraper?.prepare_timeout_ms,
    });

    const tempScraper = new Scraper(facebookDriver, {
      delayBetweenRequests: config.playwright?.delay_between_requests,
      cookieManager: this.cookieManager,
    });

    try {
      await tempScraper.initialize();
      console.log(`[${this.workerId}] Cookie refresh completed successfully.`);
    } finally {
      await tempScraper.close();
    }
  }

  /**
   * Handles the case when cookies expire mid-task.
   * Requeues the current task and waits for another worker to refresh cookies.
   */
  private async handleExpiredCookies(task: ScrapeTask): Promise<void> {
    console.log(`[${this.workerId}] Cookies expired mid-task. Requeuing and requesting refresh...`);

    // Requeue the current task
    await this.redis.rpush(this.queues.tasks, JSON.stringify(task));

    // Request a cookie refresh
    await this.redis.rpush(this.queues.cookieRefresh, JSON.stringify({
      workerId: this.workerId,
      timestamp: Date.now(),
    }));

    // Try to claim the refresh
    const claimed = await this.redis.lpop(this.queues.cookieRefresh);
    if (claimed) {
      console.log(`[${this.workerId}] Claimed cookie refresh. Performing login...`);
      await this.performCookieRefresh();
      return;
    }

    // Wait for another worker to refresh
    const beforeTimestamp = this.cookieManager instanceof RedisCookieManager
      ? await (this.cookieManager as RedisCookieManager).getUpdatedAt()
      : null;

    console.log(`[${this.workerId}] Waiting for cookie refresh from another worker...`);
    const refreshed = await (this.cookieManager as RedisCookieManager).waitForUpdate(
      beforeTimestamp,
      this.refreshTimeoutMs
    );

    if (!refreshed) {
      throw new Error(`Cookie refresh timed out after ${this.refreshTimeoutMs}ms`);
    }

    console.log(`[${this.workerId}] Cookies refreshed. Task requeued, will be picked up next.`);
  }

  /**
   * Stop the worker gracefully.
   */
  async stop(): Promise<void> {
    console.log(`[${this.workerId}] Stopping worker...`);
    this.running = false;
    await this.scraper.close();
    await this.redis.quit();
    console.log(`[${this.workerId}] Worker stopped.`);
  }

  /**
   * Main work loop - continuously poll for tasks.
   */
  private async workLoop(): Promise<void> {
    while (this.running) {
      try {
        // BLPOP blocks until a task is available or timeout
        const result = await this.redis.blpop(this.queues.tasks, 1);

        if (result && result[1]) {
          const task: ScrapeTask = JSON.parse(result[1]);
          await this.processTask(task);
        }
      } catch (error: any) {
        if (this.running) {
          console.error(`[${this.workerId}] Error in work loop:`, error.message);
          await new Promise(resolve => setTimeout(resolve, this.pollInterval));
        }
      }
    }
  }

  /**
   * Process a single scrape task with retry logic.
   */
  private async processTask(task: ScrapeTask): Promise<void> {
    console.log(`[${this.workerId}] Processing task: ${task.url}`);

    let lastError: Error | null = null;

    for (let attempt = 1; attempt <= this.maxRetries; attempt++) {
      try {
        const startTime = performance.now();
        const data = await this.scraper.scrape(task.url);
        const scrapingTimeSeconds = (performance.now() - startTime) / 1000;

        const metrics: ScrapeMetrics = {
          task_id: task.taskId || '',
          worker_id: this.workerId,
          scraping_time_seconds: parseFloat(scrapingTimeSeconds.toFixed(4)),
          scraped_posts_count: data.posts.length,
          invalid_rows_count: data.invalidPosts || 0,
        };

        const result: ScrapeResult = {
          taskId: task.taskId,
          url: task.url,
          data: data,
          workerId: this.workerId,
          completedAt: new Date().toISOString(),
          metrics,
        };

        // Publish result to results queue
        await this.redis.rpush(this.queues.results, JSON.stringify(result));
        console.log(`[${this.workerId}] Task completed: ${task.url} (${data.posts.length} posts, ${metrics.invalid_rows_count} invalid, ${scrapingTimeSeconds.toFixed(2)}s)`);
        return;
      } catch (error: any) {
        // If cookies are expired (login popup detected), don't retry — refresh cookies instead
        if (error instanceof CookiesExpiredError) {
          console.error(`[${this.workerId}] ${error.message}`);
          await this.handleExpiredCookies(task);
          return;
        }

        lastError = error;
        console.error(`[${this.workerId}] Attempt ${attempt} failed for ${task.url}:`, error.message);

        if (attempt < this.maxRetries) {
          console.log(`[${this.workerId}] Retrying in ${this.retryDelay}ms...`);
          await new Promise(resolve => setTimeout(resolve, this.retryDelay));
        }
      }
    }

    // All retries failed
    const errorResult: ErrorResult = {
      taskId: task.taskId,
      url: task.url,
      error: lastError?.message || 'Unknown error',
      workerId: this.workerId,
      failedAt: new Date().toISOString(),
    };

    await this.redis.rpush(this.queues.errors, JSON.stringify(errorResult));
    console.error(`[${this.workerId}] Task failed after ${this.maxRetries} attempts: ${task.url}`);
  }

  /**
   * Get worker status.
   */
  getStatus(): { workerId: string; running: boolean } {
    return {
      workerId: this.workerId,
      running: this.running,
    };
  }
}

// Run worker if executed directly (works for both .ts via ts-node and .js via node)
const isMainModule = process.argv[1] && /worker\.(ts|js)$/.test(process.argv[1]);
if (isMainModule) {
  const worker = new ScraperWorker({
    host: process.env.REDIS_HOST || 'localhost',
    port: parseInt(process.env.REDIS_PORT || '6379'),
    password: process.env.REDIS_PASSWORD || undefined,
  });

  worker.start().catch(console.error);

  // Graceful shutdown
  process.on('SIGINT', async () => {
    await worker.stop();
    process.exit(0);
  });

  process.on('SIGTERM', async () => {
    await worker.stop();
    process.exit(0);
  });
}
