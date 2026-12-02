"""
Orchestrator for CardataScraper.
Distributes URLs to scraper workers via Redis and monitors task progress.
"""

import json
import os
import re
import time
import threading
import signal
import sys
from typing import List, Dict, Any, Optional

import redis
import yaml
from dotenv import load_dotenv

try:
    # When run as part of the orchestrator package (Docker)
    from .task_manager import TaskManager
    from . import db
    from . import cloud_db
    from . import processing_queue
except ImportError:
    # When run standalone (local dev)
    from task_manager import TaskManager
    import db
    import cloud_db
    import processing_queue


def resolve_env_vars(value: Any) -> Any:
    """
    Recursively resolve ${VAR:-default} patterns in config values.

    Args:
        value: Config value (dict, list, or string)

    Returns:
        Value with environment variables resolved
    """
    if isinstance(value, dict):
        return {k: resolve_env_vars(v) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_env_vars(item) for item in value]
    if isinstance(value, str):
        # Match ${VAR:-default} or ${VAR} patterns
        pattern = re.compile(r'\$\{([^}]+)\}')
        def replacer(match: re.Match) -> str:
            expr = match.group(1)
            if ':-' in expr:
                var_name, default = expr.split(':-', 1)
                return os.environ.get(var_name.strip(), default)
            return os.environ.get(expr.strip(), '')
        return pattern.sub(replacer, value)
    return value


class Orchestrator:
    """
    Central orchestrator that manages scraping tasks.

    - Accepts URLs and distributes them to workers via Redis
    - Monitors task status and results
    - Saves posts and metrics to PostgreSQL
    - Handles retries and failures
    - Exposes system status
    """

    def __init__(self, config_path: str = "../config/settings.yaml"):
        """
        Initialize the orchestrator.

        Args:
            config_path: Path to the settings.yaml file
        """
        load_dotenv()

        # Load configuration and resolve environment variables
        with open(config_path, 'r') as f:
            self.config = resolve_env_vars(yaml.safe_load(f))

        # Initialize Redis connection
        redis_config = self.config.get('redis', {})
        self.redis = redis.Redis(
            host=redis_config.get('host', 'localhost'),
            port=int(redis_config.get('port', 6379)),
            password=redis_config.get('password') or None,
            decode_responses=True,
        )

        # Initialize task manager
        self.task_manager = TaskManager(self.redis)

        # Initialize PostgreSQL connection pool
        db.init_pool(db.get_dsn(self.config))

        # Check if cloud DB sync is enabled
        self.use_cloud_db = self.config.get('processor', {}).get('use_cloud_db', True)
        self.processor_worker_count = max(
            1, int(self.config.get('processor', {}).get('worker_count', 1))
        )

        # Initialize Neon cloud DB connection pool if configured and enabled
        self._cloud_enabled = False
        if self.use_cloud_db:
            cloud_dsn = cloud_db.get_cloud_dsn(self.config)
            if cloud_dsn:
                try:
                    cloud_db.init_cloud_pool(cloud_dsn)
                    self._cloud_enabled = True
                    print("[Orchestrator] Cloud database (Neon) pool initialized.")
                except Exception as e:
                    print(f"[Orchestrator] Warning: Failed to initialize cloud database: {e}")
            else:
                print("[Orchestrator] Cloud database (Neon) not configured. Set NEON_* env vars to enable.")
        else:
            print("[Orchestrator] Cloud database (Neon) disabled by config (use_cloud_db: false).")

        # Queue keys
        self.queues = redis_config.get('queue', {})
        self.results_key = self.queues.get('results', 'scrape_results')
        self.errors_key = self.queues.get('errors', 'scrape_errors')
        self.process_tasks_key = self.queues.get('process_tasks', 'process_tasks')
        self.process_active_key = self.queues.get(
            'process_active_tasks', 'process_active_tasks'
        )
        self.process_results_key = self.queues.get('process_results', 'process_results')

        # State
        self.running = False
        self.monitor_thread: Optional[threading.Thread] = None
        self.results: List[Dict[str, Any]] = []
        self.errors: List[Dict[str, Any]] = []

        # Task timeout
        self.task_timeout = self.config.get('orchestrator', {}).get('task_timeout', 120)

        # Batch processing metrics accumulator
        self._process_metrics = {
            'processed': 0,
            'failed': 0,
            'no_car': 0,
        }

    def start(self):
        """Start the orchestrator and monitoring loop."""
        print("[Orchestrator] Starting...")
        self.running = True

        # Queue the initial batch of raw posts.
        self._queue_pending_raw_posts()

        # Start monitoring thread
        self.monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self.monitor_thread.start()

        print("[Orchestrator] Started. Waiting for URLs...")

        # Keep main thread alive
        try:
            while self.running:
                time.sleep(1)
        except KeyboardInterrupt:
            self.stop()

    def stop(self):
        """Stop the orchestrator gracefully."""
        print("[Orchestrator] Stopping...")
        self.running = False
        if self.monitor_thread:
            self.monitor_thread.join(timeout=5)
        self.redis.close()
        cloud_db.close_cloud_pool()
        print("[Orchestrator] Stopped.")

    def submit_urls(self, urls: List[str]) -> Dict[str, Any]:
        """
        Submit URLs for scraping.

        Args:
            urls: List of Facebook Marketplace URLs

        Returns:
            Dict with submission results
        """
        print(f"[Orchestrator] Submitting {len(urls)} URLs...")
        result = self.task_manager.create_multiple_tasks(urls)
        print(f"[Orchestrator] Submitted: {result['created']} created, {result['duplicates']} duplicates")
        return result

    def submit_url(self, url: str) -> Optional[Dict[str, Any]]:
        """
        Submit a single URL for scraping.

        Args:
            url: Facebook Marketplace URL

        Returns:
            Task dict if created, None if duplicate
        """
        return self.submit_urls([url])

    def load_sources_from_db(self) -> List[Dict[str, Any]]:
        """
        Load active sources from PostgreSQL.

        Returns:
            List of active source dicts
        """
        return db.get_sources(status='active')

    def get_status(self) -> Dict[str, Any]:
        """
        Get the current status of the orchestrator.

        Returns:
            Dict with status information
        """
        summary = self.task_manager.get_status_summary()
        summary['running'] = self.running
        summary['results_count'] = len(self.results)
        summary['errors_count'] = len(self.errors)
        return summary

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """
        Get a task by ID.

        Args:
            task_id: The task ID

        Returns:
            Task dict or None
        """
        return self.task_manager.get_task(task_id)

    def get_results(self, limit: int = 100) -> List[Dict[str, Any]]:
        """
        Get recent scraping results.

        Args:
            limit: Maximum number of results to return

        Returns:
            List of results
        """
        return self.results[-limit:]

    def get_errors(self, limit: int = 100) -> List[Dict[str, Any]]:
        """
        Get recent errors.

        Args:
            limit: Maximum number of errors to return

        Returns:
            List of errors
        """
        return self.errors[-limit:]

    def _monitor_loop(self):
        """
        Background monitoring loop.
        Processes results and errors from Redis queues.
        Also runs the auto-cycler to continuously scrape sources.
        """
        print("[Orchestrator] Monitor thread started")

        while self.running:
            try:
                # Prioritize processor results and refill independently of scraping results.
                try:
                    self._process_results_from_processor()
                except Exception as e:
                    print(f"[Orchestrator] Processor result monitor error: {e}")

                self._queue_pending_raw_posts()

                # Process scraping results and errors independently so they cannot
                # prevent processor queue refills.
                try:
                    self._process_results()
                except Exception as e:
                    print(f"[Orchestrator] Scrape result monitor error: {e}")

                try:
                    self._process_errors()
                except Exception as e:
                    print(f"[Orchestrator] Scrape error monitor error: {e}")

                # Cleanup old tasks periodically
                if int(time.time()) % 3600 == 0:
                    self.task_manager.cleanup_old_tasks()

                time.sleep(1)

            except Exception as e:
                print(f"[Orchestrator] Monitor error: {e}")
                time.sleep(5)

    def _process_results(self):
        """Process results from the results queue, saving posts and metrics to DB."""
        while True:
            result_json = self.redis.lpop(self.results_key)
            if not result_json:
                break

            try:
                result = json.loads(result_json)
                self.results.append(result)

                # Update task status
                task_id = result.get('taskId')
                if task_id:
                    self.task_manager.update_task_status(task_id, 'completed')

                # Save posts and metrics to PostgreSQL
                self._save_result_to_db(result)

                print(f"[Orchestrator] Result processed: {result.get('url', 'unknown')}")

            except json.JSONDecodeError as e:
                print(f"[Orchestrator] Failed to parse result: {e}")

    def _save_result_to_db(self, result: Dict[str, Any]) -> None:
        """
        Save scrape result to PostgreSQL: insert posts and write metrics.

        The orchestrator is the sole writer of metrics_scraper.

        Args:
            result: Parsed Redis result from the worker
        """
        url = result.get('url', '')
        data = result.get('data', {})
        metrics = result.get('metrics', {})
        posts = data.get('posts', [])

        # Look up the source by URL
        source = db.get_source_by_url(url)
        if not source:
            print(f"[Orchestrator] Source not found for URL: {url}, skipping DB save")
            return

        source_id = source['id_web_src']

        # Extract worker-provided metrics
        worker_task_id = metrics.get('task_id', result.get('taskId', ''))
        worker_id = metrics.get('worker_id', result.get('workerId', ''))
        scraping_time = metrics.get('scraping_time_seconds', 0)
        scraped_posts_count = metrics.get('scraped_posts_count', len(posts))
        invalid_rows_count = metrics.get('invalid_rows_count', 0)

        # Insert posts into raw_posts
        db_start = time.time()
        try:
            new_rows_count = db.insert_posts(source_id, posts)
            db_insert_time = time.time() - db_start
        except Exception as e:
            print(f"[Orchestrator] Failed to insert posts for {url}: {e}")
            db_insert_time = time.time() - db_start
            new_rows_count = 0

        # Calculate duplicated rows (posts rejected by DB because hash already existed)
        duplicated_rows_count = scraped_posts_count - new_rows_count

        # Determine process status
        if not posts and scraped_posts_count == 0:
            process_status = 'failed'
            error_message = 'No posts scraped'
        elif new_rows_count == scraped_posts_count:
            process_status = 'success'
            error_message = None
        elif new_rows_count > 0:
            process_status = 'partial'
            error_message = None
        else:
            process_status = 'partial'
            error_message = None

        # Validate CHECK constraint: scraped_posts_count == new_rows_count + invalid_rows_count
        # If the worker's data doesn't match, adjust new_rows_count to make it valid
        if scraped_posts_count != new_rows_count + invalid_rows_count:
            print(
                f"[Orchestrator] CHECK constraint warning for {url}: "
                f"scraped={scraped_posts_count}, new={new_rows_count}, invalid={invalid_rows_count}. "
                f"Adjusting new_rows_count to {scraped_posts_count - invalid_rows_count}"
            )
            new_rows_count = scraped_posts_count - invalid_rows_count
            duplicated_rows_count = scraped_posts_count - new_rows_count

        # Write metrics row
        try:
            db.insert_metrics(
                id_web_source=source_id,
                task_id=worker_task_id,
                worker_id=worker_id,
                process_status=process_status,
                scraping_time_seconds=scraping_time,
                db_insert_time_seconds=round(db_insert_time, 4),
                scraped_posts_count=scraped_posts_count,
                new_rows_count=new_rows_count,
                invalid_rows_count=invalid_rows_count,
                duplicated_rows_count=duplicated_rows_count,
                error_message=error_message,
            )
        except Exception as e:
            print(f"[Orchestrator] Failed to insert metrics for {url}: {e}")

        # Update source last_scraped_at
        try:
            db.update_source_last_scraped(source_id)
        except Exception as e:
            print(f"[Orchestrator] Failed to update last_scraped_at for {url}: {e}")

    def _process_results_from_processor(self) -> None:
        """
        Process results from the processor worker.
        Takes car JSON from process_results and upserts to Neon cloud.
        Accumulates processing metrics for batch reporting.
        """
        while True:
            result_json = self.redis.lindex(self.process_results_key, 0)
            if not result_json:
                break

            try:
                result = json.loads(result_json)
                self._handle_processor_result(result)
            except json.JSONDecodeError as e:
                print(f"[Orchestrator] Failed to parse processor result: {e}")
                if not self._ack_processor_result(result_json):
                    break
            except Exception as e:
                print(f"[Orchestrator] Error processing processor result: {e}")
                break
            else:
                if not self._ack_processor_result(result_json):
                    break

    def _handle_processor_result(self, result: Dict[str, Any]) -> None:
        """Apply a processor result before acknowledging it in Redis."""
        id_raw_post = result.get('id_raw_post')
        id_raw_car_data = result.get('id_raw_car_data')
        car = result.get('car')
        success = result.get('success', False)
        error = result.get('error')

        if error:
            if not id_raw_car_data:
                db.update_post_process_status(id_raw_post, 'error')
            self._process_metrics['failed'] += 1
            print(f"[Orchestrator] Processor error: post {id_raw_post} - {error}")
            return

        if not success or not car:
            if not id_raw_car_data:
                post_status = result.get('raw_post_status')
                if post_status not in {'invalid', 'error'}:
                    post_status = 'invalid'
                db.update_post_process_status(id_raw_post, post_status)
            self._process_metrics['no_car'] += 1
            print(
                f"[Orchestrator] Skipping post {id_raw_post}: "
                f"{result.get('skipped_reason') or 'no car data'}"
            )
            return

        if self._cloud_enabled:
            car_data = {
                'id_raw_car_data': id_raw_car_data,
                'make': car.get('make'),
                'model': car.get('model'),
                'trim': car.get('trim'),
                'year': car.get('year'),
                'price': car.get('price'),
                'mileage': car.get('mileage'),
                'fuel_type': car.get('fuel_type'),
                'transmission': car.get('transmission'),
                'color': car.get('color'),
                'location': car.get('location'),
            }
            upsert_success = cloud_db.upsert_car(car_data)
            if upsert_success:
                print(
                    f"[Orchestrator] Car sent to cloud: "
                    f"{car.get('make', '?')} {car.get('model', '?')} "
                    f"({car.get('year', '?')}) - ${car.get('price', '?')}"
                )
            else:
                print(
                    f"[Orchestrator] Warning: Failed to upsert car to cloud: "
                    f"post {id_raw_post}"
                )
        else:
            print(
                f"[Orchestrator] Car extracted but cloud DB not configured: "
                f"{car.get('make', '?')} {car.get('model', '?')}"
            )

        self._process_metrics['processed'] += 1
        total = sum(self._process_metrics.values())
        if total >= 100:
            self._flush_process_metrics()

    def _ack_processor_result(self, result_json: str) -> bool:
        """Remove a result only after its persistent side effects succeeded."""
        try:
            removed = self.redis.lrem(self.process_results_key, 1, result_json)
            if removed == 1:
                return True
            print("[Orchestrator] Processor result was not present when acknowledging it")
        except Exception as e:
            print(f"[Orchestrator] Failed to acknowledge processor result: {e}")
        return False

    def _flush_process_metrics(self) -> None:
        """
        Flush accumulated processing metrics to the DB and reset counters.
        """
        try:
            total = sum(self._process_metrics.values())
            if total == 0:
                return

            import uuid
            batch_id = f"auto-{uuid.uuid4().hex[:12]}"
            db.insert_processor_metrics(
                batch_id=batch_id,
                posts_queued=total,
                posts_processed=self._process_metrics['processed'],
                posts_failed=self._process_metrics['failed'],
                posts_no_car=self._process_metrics['no_car'],
                processing_time_seconds=0,
            )
            print(
                f"[Orchestrator] Process metrics flushed: "
                f"processed={self._process_metrics['processed']}, "
                f"failed={self._process_metrics['failed']}, "
                f"no_car={self._process_metrics['no_car']}"
            )
        except Exception as e:
            print(f"[Orchestrator] Failed to flush process metrics: {e}")
        finally:
            self._process_metrics = {
                'processed': 0,
                'failed': 0,
                'no_car': 0,
            }

    def _queue_pending_raw_posts(self) -> Dict[str, Any]:
        """Queue at most one worker-sized batch when concurrency allows it."""
        try:
            result = processing_queue.enqueue_next_batch(
                self.redis,
                self.process_tasks_key,
                self.processor_worker_count,
                active_queue_key=self.process_active_key,
            )
            if result['queued']:
                print(
                    f"[Orchestrator] Queued {result['queued']} raw posts "
                    f"(batch size: {result['batch_size']}, "
                    f"maximum simultaneous: {result['max_simultaneous_tasks']})."
                )
            return result
        except Exception as e:
            print(f"[Orchestrator] Failed to queue the next processor batch: {e}")
            return {
                "queued": 0,
                "post_ids": [],
                "error": str(e),
                "simultaneous_tasks": 0,
            }

    def _process_errors(self):
        """Process errors from the errors queue."""
        while True:
            error_json = self.redis.lpop(self.errors_key)
            if not error_json:
                break

            try:
                error = json.loads(error_json)
                self.errors.append(error)

                # Update task status
                task_id = error.get('taskId')
                if task_id:
                    self.task_manager.update_task_status(
                        task_id,
                        'failed',
                        error.get('error', 'Unknown error')
                    )

                print(f"[Orchestrator] Error processed: {error.get('url', 'unknown')} - {error.get('error', 'Unknown')}")

            except json.JSONDecodeError as e:
                print(f"[Orchestrator] Failed to parse error: {e}")


def main():
    """Run the orchestrator."""
    orchestrator = Orchestrator()

    def signal_handler(sig, frame):
        print("\n[Orchestrator] Received shutdown signal")
        orchestrator.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    orchestrator.start()


if __name__ == "__main__":
    main()
