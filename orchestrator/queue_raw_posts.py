"""Queue the next capacity-limited batch of raw posts for processing."""

import argparse

import redis
import yaml
from dotenv import load_dotenv

try:
    from . import db
    from .processing_queue import enqueue_next_batch
except ImportError:
    import db
    from processing_queue import enqueue_next_batch


def resolve_env_vars(value):
    """Recursively resolve ${VAR:-default} patterns in config values."""
    import re

    if isinstance(value, dict):
        return {k: resolve_env_vars(v) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_env_vars(item) for item in value]
    if isinstance(value, str):
        pattern = re.compile(r'\$\{([^}]+)\}')

        def replacer(match):
            expr = match.group(1)
            if ':-' in expr:
                var_name, default = expr.split(':-', 1)
                return __import__('os').environ.get(var_name.strip(), default)
            return __import__('os').environ.get(expr.strip(), '')

        return pattern.sub(replacer, value)
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default='../config/settings.yaml', help='Path to settings.yaml')
    args = parser.parse_args()

    load_dotenv()

    # Load configuration
    with open(args.config, 'r') as f:
        config = resolve_env_vars(yaml.safe_load(f))

    # Initialize DB connection pool
    db.init_pool(db.get_dsn(config))

    # Initialize Redis connection
    redis_config = config.get('redis', {})
    r = redis.Redis(
        host=redis_config.get('host', 'localhost'),
        port=int(redis_config.get('port', 6379)),
        password=redis_config.get('password') or None,
        decode_responses=True,
    )

    queues = redis_config.get('queue', {})
    process_tasks_key = queues.get('process_tasks', 'process_tasks')
    process_active_key = queues.get('process_active_tasks', 'process_active_tasks')
    worker_count = max(1, int(config.get('processor', {}).get('worker_count', 1)))

    try:
        result = enqueue_next_batch(
            r,
            process_tasks_key,
            worker_count,
            active_queue_key=process_active_key,
        )
        print(
            f"Queued {result['queued']} posts; batch size is {result['batch_size']} "
            f"and maximum simultaneous tasks is {result['max_simultaneous_tasks']} "
            f"({result['simultaneous_tasks']} currently queued or active)."
        )
    finally:
        r.close()
        db.close_pool()


if __name__ == "__main__":
    main()
