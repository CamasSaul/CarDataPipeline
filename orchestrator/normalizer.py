"""
Normalizer Worker for CardataScraper.
Normalizes extracted fields locally, using Kev only for ambiguous make/model,
then publishes results to Redis for the orchestrator.
"""

import json
import logging
import os
import signal
import sys
import time
from typing import Dict, Any, Optional

import redis
import yaml

try:
    from .jev_client import KEV_FIELDS, JevClient
    from .model_catalog import load_model_catalog
    from .normalization import (
        classify_normalized_data,
        load_general_normalization_rules,
        merge_normalization_rules,
        normalize_text_fields,
        prepare_normalization,
    )
    from . import db
except ImportError:
    from jev_client import KEV_FIELDS, JevClient
    from model_catalog import load_model_catalog
    from normalization import (
        classify_normalized_data,
        load_general_normalization_rules,
        merge_normalization_rules,
        normalize_text_fields,
        prepare_normalization,
    )
    import db

logger = logging.getLogger(__name__)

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


class NormalizerWorker:
    """
    Independent worker that normalizes raw car data using Kev.

    - Polls `raw_car_data` for pending rows.
    - Sends each row to Kev for normalization.
    - Updates row status to 'normalized', 'skipped', 'invalid', or 'failed'.
    - Publishes normalized results to Redis `process_results`.
    - Skips uncertain records instead of publishing unnormalized data.
    """

    def __init__(self, config_path: str = "../config/settings.yaml"):
        """
        Initialize the normalizer worker.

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
        self.redis = redis.Redis(
            host=redis_config.get('host', 'localhost'),
            port=int(redis_config.get('port', 6379)),
            password=redis_config.get('password') or None,
            decode_responses=True,
        )

        # Queue keys
        queues = redis_config.get('queue', {})
        self.process_results_key = queues.get('process_results', 'process_results')

        # Initialize Jev client
        jev_config = self.config.get('jev', {})
        self.jev = JevClient(
            host=jev_config.get('host', 'localhost'),
            port=int(jev_config.get('port', 11434)),
            model=jev_config.get('model', 'kev:0.8b'),
            timeout=int(jev_config.get('timeout', 30)),
        )

        self.model_catalog = load_model_catalog()
        self.general_normalization_rules = load_general_normalization_rules()
        logger.info(
            "Loaded model catalog with %s makes and %s models",
            len(self.model_catalog),
            sum(len(models) for models in self.model_catalog.values()),
        )

        # Initialize local DB connection pool
        db.init_pool(db.get_dsn(self.config))

        # Load field validation rules from DB, then prefer the JSON canonical lists.
        try:
            database_rules = db.get_field_validations()
        except Exception as e:
            database_rules = {}
            logger.warning(
                f"Failed to load field validation rules from DB: {e}. "
                f"Using JSON normalization rules only."
            )
        self.validation_rules = merge_normalization_rules(
            database_rules,
            self.general_normalization_rules,
        )
        self.jev.load_validation_rules(self.validation_rules)
        logger.info(
            "Loaded %s normalization rules (%s from JSON)",
            len(self.validation_rules),
            len(self.general_normalization_rules),
        )

        # State
        self.running = False
        self.worker_id = f"normalizer-{int(time.time())}-{os.urandom(4).hex()}"
        self.stats = {
            'normalized': 0,
            'failed': 0,
            'skipped': 0,
            'invalid': 0,
        }

        # Poll interval in seconds
        self.poll_interval = int(self.config.get('orchestrator', {}).get('poll_interval', 1000) / 1000)

        logger.info(f"NormalizerWorker initialized: {self.worker_id}")

    def start(self):
        """Start the normalizer worker loop."""
        logger.info(f"[{self.worker_id}] Starting normalizer worker...")
        self.running = True

        # Check Kev connectivity
        kev_available = self.jev.health_check()
        if kev_available:
            logger.info("Kev model is available for make/model disambiguation.")
        else:
            logger.warning(
                "Kev model is not available. "
                "Rows with ambiguous make/model candidates will be skipped until Kev is available."
            )

        try:
            self._normalize_loop()
        except KeyboardInterrupt:
            logger.info("Received keyboard interrupt, shutting down...")
        finally:
            self.stop()

    def stop(self):
        """Stop the normalizer worker gracefully."""
        logger.info(f"[{self.worker_id}] Stopping normalizer worker...")
        self.running = False
        self.redis.close()
        logger.info(
            f"[{self.worker_id}] Stopped. "
            f"Stats: normalized={self.stats['normalized']}, "
            f"failed={self.stats['failed']}, "
            f"skipped={self.stats['skipped']}, "
            f"invalid={self.stats['invalid']}"
        )

    def _normalize_loop(self):
        """Main normalization loop."""
        logger.info(f"[{self.worker_id}] Waiting for pending raw car data...")

        while self.running:
            try:
                pending = db.get_pending_raw_car_data(limit=10)

                if not pending:
                    time.sleep(self.poll_interval)
                    continue

                for row in pending:
                    if not self.running:
                        break
                    self._normalize_row(row)

            except redis.ConnectionError as e:
                logger.error(f"Redis connection error: {e}")
                time.sleep(5)
            except Exception as e:
                logger.error(f"Unexpected error in normalize loop: {e}")
                time.sleep(1)

    def _normalize_row(self, row: Dict[str, Any]):
        """
        Normalize a single raw car data row using Kev.

        Args:
            row: Dict from raw_car_data with its source post text and extracted JSON
        """
        raw_id = row.get('id_raw_car_data')
        id_raw_post = row.get('id_raw_post')
        source_url = row.get('source_url', '')
        raw_text = row.get('raw_text') or ''
        ollama_json = row.get('ollama_json')

        # Ensure ollama_json is a dict (PostgreSQL may return it as dict or string)
        if isinstance(ollama_json, str):
            try:
                ollama_json = json.loads(ollama_json)
            except json.JSONDecodeError:
                logger.error(f"Failed to parse ollama_json for row {raw_id}")
                db.update_raw_car_data_status(raw_id, 'failed')
                self._publish_result(
                    raw_id,
                    id_raw_post,
                    source_url,
                    None,
                    {},
                    raw_post_status='error',
                    error='Failed to parse extracted JSON',
                )
                self.stats['failed'] += 1
                return

        if not isinstance(ollama_json, dict):
            db.update_raw_car_data_status(raw_id, 'failed')
            self._publish_result(
                raw_id,
                id_raw_post,
                source_url,
                None,
                {},
                raw_post_status='error',
                error='Extracted data is not a JSON object',
            )
            self.stats['failed'] += 1
            return

        logger.info(
            f"[{self.worker_id}] Normalizing row {raw_id} "
            f"(post {id_raw_post}, url: {source_url[:80]}...)"
        )

        prepared = prepare_normalization(
            ollama_json,
            self.validation_rules,
            model_catalog=self.model_catalog,
        )
        normalized = self.jev.normalize_car_data(
            prepared['data'],
            raw_text=raw_text,
            candidate_matches=prepared['candidates'],
        )

        if normalized is None:
            reason = "Kev could not confidently normalize the extracted data"
            db.update_raw_car_data_status(raw_id, 'skipped', reason)
            self._publish_result(
                raw_id, id_raw_post, source_url, None, ollama_json, reason
            )
            self.stats['skipped'] += 1
            return

        for field in prepared['resolved_fields']:
            normalized[field] = prepared['data'][field]
        normalized = normalize_text_fields(normalized)

        uncertain_fields = {
            field for field in prepared['uncertain_fields']
            if field in KEV_FIELDS
        }
        uncertain_fields.update(normalized.pop('_uncertain_fields', []))
        if uncertain_fields:
            reason = (
                "Insufficient normalization confidence for fields: "
                + ", ".join(sorted(uncertain_fields))
            )
            db.update_raw_car_data_status(raw_id, 'skipped', reason)
            self._publish_result(
                raw_id,
                id_raw_post,
                source_url,
                None,
                normalized,
                reason,
            )
            self.stats['skipped'] += 1
            return

        # Preserve compatibility with previously generated results.
        if normalized.get('_skip'):
            logger.info(f"Skipping post {id_raw_post}: marked to skip")
            del normalized['_skip']
            reason = "Post was marked to skip"
            db.update_raw_car_data_status(raw_id, 'skipped', reason)
            self._publish_result(
                raw_id, id_raw_post, source_url, None, normalized, reason
            )
            self.stats['skipped'] += 1
            return

        classification = classify_normalized_data(normalized)
        if classification['status'] != 'normalized':
            status = classification['status']
            reason = classification['reason']
            db.update_raw_car_data_status(raw_id, status, reason)
            self._publish_result(
                raw_id,
                id_raw_post,
                source_url,
                None,
                normalized,
                reason,
                raw_post_status='invalid' if status == 'invalid' else 'processed',
            )
            self.stats['invalid' if status == 'invalid' else 'skipped'] += 1
            return

        db.update_raw_car_data_status(raw_id, 'normalized')
        self.stats['normalized'] += 1

        # Publish normalized result
        self._publish_result(raw_id, id_raw_post, source_url, normalized, normalized)
        logger.info(
            f"[{self.worker_id}] Normalized car: "
            f"{normalized.get('make', '?')} {normalized.get('model', '?')} "
            f"({normalized.get('year', '?')}) - ${normalized.get('price', '?')}"
        )

    def _publish_result(
        self,
        id_raw_car_data: int,
        id_raw_post: int,
        source_url: str,
        car_data,
        raw_data: Dict[str, Any],
        skipped_reason: Optional[str] = None,
        raw_post_status: str = 'processed',
        error: Optional[str] = None,
    ):
        """
        Publish normalization result to Redis.

        Args:
            id_raw_car_data: Local raw extraction ID
            id_raw_post: Raw post ID
            source_url: Source URL
            car_data: Normalized car data (None if no car found)
            raw_data: Raw Ollama response data
            skipped_reason: Reason the row was not published as a car
        """
        result = {
            'id_raw_post': id_raw_post,
            'id_raw_car_data': id_raw_car_data,
            'source_url': source_url,
            'car': car_data,
            'raw_ollama': raw_data,
            'worker_id': self.worker_id,
            'processed_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'success': car_data is not None,
            'skipped_reason': skipped_reason,
            'raw_post_status': raw_post_status,
        }
        if error:
            result['error'] = error

        try:
            self.redis.rpush(self.process_results_key, json.dumps(result))
        except Exception as e:
            logger.error(f"Failed to publish result to Redis: {e}")

    def get_stats(self) -> Dict[str, Any]:
        """Return current normalization statistics."""
        return {
            'worker_id': self.worker_id,
            'running': self.running,
            **self.stats,
        }


def main():
    """Run the normalizer worker."""
    import argparse

    parser = argparse.ArgumentParser(description="CardataScraper Normalizer Worker")
    parser.add_argument(
        '--config',
        default='../config/settings.yaml',
        help='Path to settings.yaml',
    )
    args = parser.parse_args()

    worker = NormalizerWorker(config_path=args.config)

    def signal_handler(sig, frame):
        logger.info("Received shutdown signal")
        worker.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    worker.start()


if __name__ == "__main__":
    main()
