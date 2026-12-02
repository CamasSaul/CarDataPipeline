"""
Processor Worker for CardataScraper.
Consumes raw posts from Redis, extracts car data via Ollama, and publishes results.
"""

import json
import logging
import os
import signal
import time
from typing import Dict, Any, Optional

import redis
import yaml

try:
    from .ollama_client import OllamaClient
    from . import db
    from . import cloud_db
except ImportError:
    from ollama_client import OllamaClient
    import db
    import cloud_db

logger = logging.getLogger(__name__)

# Keep the socket timeout longer than the blocking Redis queue operation.
PROCESSOR_QUEUE_BLOCK_TIMEOUT_SECONDS = 5
REDIS_SOCKET_TIMEOUT_SECONDS = 15
REDIS_CONNECT_TIMEOUT_SECONDS = 5

# Configure root logger
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)


def resolve_env_vars(value: Any) -> Any:
    """
    Recursively resolve ${VAR:-default} patterns in config values.

    Args:
        value: Config value (dict, list, or string)

    Returns:
        Value with environment variables resolved
    """
    import re

    if isinstance(value, dict):
        return {k: resolve_env_vars(v) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_env_vars(item) for item in value]
    if isinstance(value, str):
        pattern = re.compile(r'\$\{([^}]+)\}')

        def replacer(match: re.Match) -> str:
            expr = match.group(1)
            if ':-' in expr:
                var_name, default = expr.split(':-', 1)
                return os.environ.get(var_name.strip(), default)
            return os.environ.get(expr.strip(), '')

        return pattern.sub(replacer, value)
    return value


def create_redis_client(redis_config: Dict[str, Any]) -> redis.Redis:
    """Create a Redis client with timeouts suitable for blocking queue reads."""
    return redis.Redis(
        host=redis_config.get('host', 'localhost'),
        port=int(redis_config.get('port', 6379)),
        password=redis_config.get('password') or None,
        decode_responses=True,
        socket_connect_timeout=REDIS_CONNECT_TIMEOUT_SECONDS,
        socket_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
    )


class ProcessorWorker:
    """
    Independent worker that processes raw posts with Ollama.

    - Consumes tasks from Redis `process_tasks` queue.
    - Fetches post text from local PostgreSQL.
    - Sends text to Ollama for car data extraction.
    - Publishes results to Redis `process_results` queue.
    """

    def __init__(self, config_path: str = "../config/settings.yaml"):
        """
        Initialize the processor worker.

        Args:
            config_path: Path to the settings.yaml file
        """
        from dotenv import load_dotenv
        load_dotenv()

        # Load configuration
        with open(config_path, 'r') as f:
            self.config = resolve_env_vars(yaml.safe_load(f))

        # Initialize Redis connection
        redis_config = self.config.get('redis', {})
        self.redis = create_redis_client(redis_config)

        # Queue keys
        queues = redis_config.get('queue', {})
        self.process_tasks_key = queues.get('process_tasks', 'process_tasks')
        self.process_active_key = queues.get(
            'process_active_tasks', 'process_active_tasks'
        )
        self.process_results_key = queues.get('process_results', 'process_results')

        # Initialize Ollama client
        ollama_config = self.config.get('ollama', {})
        self.ollama = OllamaClient(
            host=ollama_config.get('host', 'localhost'),
            port=int(ollama_config.get('port', 11434)),
            model=ollama_config.get('model', 'qwen3:8b'),
            timeout=int(ollama_config.get('timeout', 60)),
            max_retries=int(ollama_config.get('max_retries', 3)),
        )

        # Check if normalizer pipeline is enabled
        self.use_normalizer = self.config.get('processor', {}).get('use_normalizer', True)

        # Check if cloud DB sync is enabled
        self.use_cloud_db = self.config.get('processor', {}).get('use_cloud_db', True)

        # Initialize local DB connection pool
        db.init_pool(db.get_dsn(self.config))

        # Initialize Neon cloud DB if configured and enabled
        self._cloud_enabled = False
        if self.use_cloud_db:
            cloud_dsn = cloud_db.get_cloud_dsn(self.config)
            if cloud_dsn:
                try:
                    cloud_db.init_cloud_pool(cloud_dsn)
                    self._cloud_enabled = True
                    logger.info("Cloud database (Neon) pool initialized.")
                except Exception as e:
                    logger.warning(f"Failed to initialize cloud database: {e}")
            else:
                logger.info("Cloud database (Neon) not configured. Set NEON_* env vars to enable.")
        else:
            logger.info("Cloud database (Neon) disabled by config (use_cloud_db: false).")

        # State
        self.running = False
        self.worker_id = f"processor-{int(time.time())}-{os.urandom(4).hex()}"
        self.stats = {
            'processed': 0,
            'failed': 0,
            'ollama_errors': 0,
        }

        logger.info(f"ProcessorWorker initialized: {self.worker_id}")

    def start(self):
        """Start the processor worker loop."""
        logger.info(f"[{self.worker_id}] Starting processor worker...")
        self.running = True

        # Check Ollama connectivity
        if not self.ollama.health_check():
            logger.warning(
                "Ollama API is not reachable. "
                "The worker will keep trying on each task."
            )
        else:
            logger.info("Ollama API is reachable.")

        try:
            self._process_loop()
        except KeyboardInterrupt:
            logger.info("Received keyboard interrupt, shutting down...")
        finally:
            self.stop()

    def stop(self):
        """Stop the processor worker gracefully."""
        logger.info(f"[{self.worker_id}] Stopping processor worker...")
        self.running = False
        self.redis.close()
        cloud_db.close_cloud_pool()
        logger.info(
            f"[{self.worker_id}] Stopped. "
            f"Stats: processed={self.stats['processed']}, "
            f"failed={self.stats['failed']}, "
            f"ollama_errors={self.stats['ollama_errors']}"
        )

    def _process_loop(self):
        """Consume tasks while keeping in-flight work visible in Redis."""
        logger.info(f"[{self.worker_id}] Waiting for tasks on '{self.process_tasks_key}'...")

        while self.running:
            task_json = None
            try:
                task_json = self.redis.blmove(
                    self.process_tasks_key,
                    self.process_active_key,
                    timeout=PROCESSOR_QUEUE_BLOCK_TIMEOUT_SECONDS,
                    src="LEFT",
                    dest="RIGHT",
                )
                if task_json is None:
                    continue

                task = json.loads(task_json)
                self._process_task(task)

            except redis.ConnectionError as e:
                logger.error(f"Redis connection error: {e}")
                time.sleep(5)
            except Exception as e:
                logger.error(f"Unexpected error in process loop: {e}")
                time.sleep(1)
            finally:
                if task_json is not None:
                    try:
                        self.redis.lrem(self.process_active_key, 1, task_json)
                    except Exception as e:
                        logger.error(f"Failed to remove completed task from active queue: {e}")

    def _process_task(self, task: Dict[str, Any]):
        """
        Process a single task: extract car data from post text via Ollama.

        Args:
            task: Dict with id_raw_post, source_url, and optionally post_text
        """
        id_raw_post = task.get('id_raw_post')
        source_url = task.get('source_url', '')
        post_text = task.get('post_text')

        logger.info(
            f"[{self.worker_id}] Processing post {id_raw_post} "
            f"(url: {source_url[:80]}...)"
        )

        # Fetch post text from DB if not provided
        if not post_text:
            try:
                post = db.get_post_by_id(id_raw_post)
                if post:
                    post_text = post.get('raw_text', '')
                else:
                    logger.warning(f"Post {id_raw_post} not found in DB, skipping.")
                    self._publish_error(id_raw_post, source_url, "Post not found in DB")
                    return
            except Exception as e:
                logger.error(f"Failed to fetch post {id_raw_post} from DB: {e}")
                self._publish_error(id_raw_post, source_url, f"DB error: {e}")
                return

        if not post_text or len(post_text.strip()) < 10:
            logger.warning(f"Post {id_raw_post} has empty or very short text, skipping.")
            self._publish_error(id_raw_post, source_url, "Empty or very short post text")
            return

        # Extract car data via Ollama
        try:
            car_data = self.ollama.extract_car_data(post_text)
        except Exception as e:
            logger.error(f"Ollama extraction failed for post {id_raw_post}: {e}")
            self.stats['ollama_errors'] += 1
            self._publish_error(id_raw_post, source_url, f"Ollama error: {e}")
            return

        if car_data is None:
            logger.warning(f"Ollama returned no data for post {id_raw_post}")
            self.stats['ollama_errors'] += 1
            self._publish_error(id_raw_post, source_url, "Ollama returned no data")
            return

        # Check if the result indicates no car was found (all nulls)
        if all(v is None for v in car_data.values()):
            logger.info(f"No car data found in post {id_raw_post}, skipping.")
            self._publish_result(id_raw_post, source_url, None, car_data)
            self.stats['processed'] += 1
            return

        raw_car_data_id = self._save_to_raw_car_data(id_raw_post, car_data)
        if raw_car_data_id is None:
            self._publish_error(
                id_raw_post,
                source_url,
                "Failed to save extraction to raw_car_data",
            )
            return

        if self.use_normalizer:
            logger.info(
                f"Queued raw car data {raw_car_data_id} for normalization "
                f"(post {id_raw_post})"
            )
            self.stats['processed'] += 1
            return

        db.update_raw_car_data_status(
            raw_car_data_id,
            'skipped',
            'Normalization is disabled in processor settings',
        )
        logger.info(
            f"Skipping normalization for raw car data {raw_car_data_id} "
            "because use_normalizer is disabled"
        )

        self.stats['processed'] += 1

    def _publish_result(
        self,
        id_raw_post: int,
        source_url: str,
        car_data: Optional[Dict[str, Any]],
        raw_ollama_data: Dict[str, Any],
    ):
        """
        Publish processing result to Redis.

        Args:
            id_raw_post: Raw post ID
            source_url: Source URL
            car_data: Extracted car data (None if no car found)
            raw_ollama_data: Raw Ollama response data
        """
        result = {
            'id_raw_post': id_raw_post,
            'source_url': source_url,
            'car': car_data,
            'raw_ollama': raw_ollama_data,
            'worker_id': self.worker_id,
            'processed_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'success': car_data is not None,
        }

        try:
            self.redis.rpush(self.process_results_key, json.dumps(result))
        except Exception as e:
            logger.error(f"Failed to publish result to Redis: {e}")

    def _save_to_raw_car_data(
        self,
        id_raw_post: int,
        car_data: Dict[str, Any],
    ) -> Optional[int]:
        """
        Save Ollama extraction result to raw_car_data table for normalization.

        Args:
            id_raw_post: Raw post ID
            car_data: Extracted car data from Ollama

        Returns:
            The inserted raw_car_data ID, or None if persistence failed
        """
        try:
            raw_car_data_id = db.insert_raw_car_data(id_raw_post, car_data)
            logger.debug(f"Saved raw car data for post {id_raw_post} to database")
            return raw_car_data_id
        except Exception as e:
            logger.error(f"Failed to save raw car data for post {id_raw_post}: {e}")
            return None

    def _publish_error(
        self,
        id_raw_post: int,
        source_url: str,
        error_message: str,
    ):
        """
        Publish error result to Redis.

        Args:
            id_raw_post: Raw post ID
            source_url: Source URL
            error_message: Error description
        """
        result = {
            'id_raw_post': id_raw_post,
            'source_url': source_url,
            'car': None,
            'raw_ollama': {},
            'worker_id': self.worker_id,
            'processed_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'success': False,
            'error': error_message,
        }

        try:
            self.redis.rpush(self.process_results_key, json.dumps(result))
            self.stats['failed'] += 1
        except Exception as e:
            logger.error(f"Failed to publish error to Redis: {e}")

    def get_stats(self) -> Dict[str, Any]:
        """Return current processing statistics."""
        return {
            'worker_id': self.worker_id,
            'running': self.running,
            **self.stats,
        }


def main():
    """Run the processor worker."""
    import argparse

    parser = argparse.ArgumentParser(description="CardataScraper Processor Worker")
    parser.add_argument(
        '--config',
        default='../config/settings.yaml',
        help='Path to settings.yaml',
    )
    args = parser.parse_args()

    worker = ProcessorWorker(config_path=args.config)

    def signal_handler(sig, frame):
        logger.info("Received shutdown signal")
        worker.running = False

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    worker.start()


if __name__ == "__main__":
    main()
