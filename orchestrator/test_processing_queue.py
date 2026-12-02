import importlib
import json
import sys
import unittest
from contextlib import nullcontext
from types import ModuleType
from unittest.mock import Mock, patch

requests_module = sys.modules.get("requests") or ModuleType("requests")
processor_module_name = (
    f"{__package__}.processor" if __package__ else "processor"
)
with patch.dict(sys.modules, {"requests": requests_module}):
    processor_module = importlib.import_module(processor_module_name)
    ProcessorWorker = processor_module.ProcessorWorker

try:
    from . import db
    from . import orchestrator as orchestrator_module
    from .orchestrator import Orchestrator
    from . import processing_queue
    from .queue_limits import get_next_batch_size, get_queue_limits
except ImportError:
    import db
    import orchestrator as orchestrator_module
    from orchestrator import Orchestrator
    import processing_queue
    from queue_limits import get_next_batch_size, get_queue_limits


class ProcessorRedisClientTests(unittest.TestCase):
    def test_socket_timeout_exceeds_blocking_queue_timeout(self):
        with patch.object(processor_module.redis, "Redis") as redis_constructor:
            processor_module.create_redis_client({"host": "redis", "port": "6379"})

        kwargs = redis_constructor.call_args.kwargs
        self.assertEqual(kwargs["socket_timeout"], 15)
        self.assertEqual(kwargs["socket_connect_timeout"], 5)
        self.assertGreater(
            kwargs["socket_timeout"],
            processor_module.PROCESSOR_QUEUE_BLOCK_TIMEOUT_SECONDS,
        )


class QueueLimitTests(unittest.TestCase):
    def test_worker_count_sets_batch_and_concurrency_limits(self):
        self.assertEqual(get_queue_limits(3), (3, 5))

    def test_first_batch_is_worker_sized_and_refill_starts_at_threshold(self):
        self.assertEqual(get_next_batch_size(3, 0), 3)
        self.assertEqual(get_next_batch_size(3, 2), 3)
        self.assertEqual(get_next_batch_size(3, 3), 0)
        self.assertEqual(get_next_batch_size(3, 5), 0)

    def test_single_worker_never_exceeds_one_simultaneous_task(self):
        self.assertEqual(get_queue_limits(1), (1, 1))
        self.assertEqual(get_next_batch_size(1, 0), 1)
        self.assertEqual(get_next_batch_size(1, 1), 0)

    def test_non_positive_worker_count_uses_one_worker(self):
        self.assertEqual(get_queue_limits(0), (1, 1))


class QueueEnqueueTests(unittest.TestCase):
    class FakeLock:
        def acquire(self, blocking=True):
            return True

        def release(self):
            pass

    class FakePipeline:
        def __init__(self, fail=False):
            self.items = []
            self.fail = fail

        def rpush(self, key, value):
            self.items.append((key, value))

        def execute(self):
            if self.fail:
                raise RuntimeError("Redis unavailable")
            return [1 for _ in self.items]

    class FakeRedis:
        def __init__(self, fail=False, queue_lengths=None):
            self.last_pipeline = None
            self.fail = fail
            self.queue_lengths = queue_lengths or {}

        def pipeline(self, transaction=True):
            self.last_pipeline = QueueEnqueueTests.FakePipeline(self.fail)
            return self.last_pipeline

        def llen(self, key):
            return self.queue_lengths.get(key, 0)

        def lock(self, key, timeout=None, blocking_timeout=None):
            return QueueEnqueueTests.FakeLock()

    def test_enqueue_publishes_reserved_posts_in_database_order(self):
        redis_client = self.FakeRedis()
        database = Mock()
        posts = [
            {"id_raw_post": 11, "source_url": "https://example.test/11"},
            {"id_raw_post": 19, "source_url": "https://example.test/19"},
        ]
        database.claim_raw_posts_for_processing.return_value = posts
        result = processing_queue.enqueue_next_batch(
            redis_client, "process_tasks", 2, db_module=database
        )

        database.claim_raw_posts_for_processing.assert_called_once_with(2)
        self.assertEqual(result["post_ids"], [11, 19])
        queued = [json.loads(value) for _, value in redis_client.last_pipeline.items]
        self.assertEqual([task["id_raw_post"] for task in queued], [11, 19])
        self.assertEqual(queued[0]["source_url"], "https://example.test/11")

    def test_enqueue_failure_releases_reserved_posts(self):
        redis_client = self.FakeRedis(fail=True)
        database = Mock()
        database.claim_raw_posts_for_processing.return_value = [
            {"id_raw_post": 11, "source_url": ""}
        ]
        with self.assertRaises(RuntimeError):
            processing_queue.enqueue_next_batch(
                redis_client, "process_tasks", 1, db_module=database
            )

        database.update_post_process_status_batch.assert_called_once_with([11], "raw")

    def test_existing_redis_tasks_prevent_another_batch(self):
        redis_client = self.FakeRedis(
            queue_lengths={"process_tasks": 1, "process_active_tasks": 1}
        )
        database = Mock()
        database.claim_raw_posts_for_processing.return_value = []

        result = processing_queue.enqueue_next_batch(
            redis_client,
            "process_tasks",
            2,
            db_module=database,
            active_queue_key="process_active_tasks",
        )

        self.assertEqual(result["queued"], 0)
        database.claim_raw_posts_for_processing.assert_not_called()


class ProcessorActiveQueueTests(unittest.TestCase):
    class FakeRedis:
        def __init__(self, worker, task_json):
            self.worker = worker
            self.task_json = task_json
            self.active_removals = []
            self.blmove_calls = []

        def blmove(self, source, destination, timeout, src="LEFT", dest="RIGHT"):
            self.blmove_calls.append((source, destination, timeout, src, dest))
            self.worker.running = False
            return self.task_json

        def blpop(self, queue, timeout=0):
            self.worker.running = False
            return queue, self.task_json

        def lrem(self, key, count, value):
            self.active_removals.append((key, count, value))
            return 1

    def test_worker_moves_task_to_active_and_removes_it_after_processing(self):
        task_json = json.dumps({"id_raw_post": 11})
        worker = object.__new__(ProcessorWorker)
        worker.running = True
        worker.process_tasks_key = "process_tasks"
        worker.process_active_key = "process_active_tasks"
        worker.worker_id = "processor-test"
        worker.redis = self.FakeRedis(worker, task_json)
        worker._process_task = Mock()

        worker._process_loop()

        self.assertEqual(
            worker.redis.blmove_calls,
            [("process_tasks", "process_active_tasks", 5, "LEFT", "RIGHT")],
        )
        worker._process_task.assert_called_once_with({"id_raw_post": 11})
        self.assertEqual(
            worker.redis.active_removals,
            [("process_active_tasks", 1, task_json)],
        )


class ClaimRawPostsTests(unittest.TestCase):
    class FakeCursor:
        def __init__(self):
            self.queries = []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def execute(self, query, parameters=None):
            self.queries.append((query, parameters))

        def fetchone(self):
            return {"pending_count": 0}

        def fetchall(self):
            return [{"id_raw_post": 11, "source_url": "https://example.test/11"}]

    class FakeConnection:
        def __init__(self, cursor):
            self.cursor_instance = cursor

        def cursor(self, cursor_factory=None):
            return self.cursor_instance

    def test_claim_selects_raw_posts_without_counting_pending_rows(self):
        cursor = self.FakeCursor()
        connection = self.FakeConnection(cursor)

        with patch.object(db, "get_connection", return_value=nullcontext(connection)):
            posts = db.claim_raw_posts_for_processing(batch_size=1)

        self.assertEqual(
            posts,
            [{"id_raw_post": 11, "source_url": "https://example.test/11"}],
        )
        self.assertEqual(len(cursor.queries), 2)
        self.assertIn("WHERE process_status = 'raw'", cursor.queries[1][0])


class RawCarDataInsertTests(unittest.TestCase):
    class FakeCursor:
        def __init__(self):
            self.queries = []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def execute(self, query, parameters=None):
            self.queries.append((query, parameters))

        def fetchone(self):
            return (42,)

    class FakeConnection:
        def __init__(self, cursor):
            self.cursor_instance = cursor

        def cursor(self):
            return self.cursor_instance

    def test_insert_marks_post_processed_in_same_transaction(self):
        cursor = self.FakeCursor()
        connection = self.FakeConnection(cursor)

        with patch.object(db, "get_connection", return_value=nullcontext(connection)):
            raw_id = db.insert_raw_car_data(11, {"make": "Toyota"})

        self.assertEqual(raw_id, 42)
        self.assertEqual(len(cursor.queries), 2)
        self.assertIn("INSERT INTO raw_car_data", cursor.queries[0][0])
        self.assertIn("UPDATE raw_posts", cursor.queries[1][0])
        self.assertEqual(cursor.queries[1][1], (11,))


class ProcessorRefillMonitorTests(unittest.TestCase):
    class FakeRedis:
        def __init__(self, values):
            self.values = list(values)

        def lindex(self, key, index):
            return self.values[index] if index < len(self.values) else None

        def lrem(self, key, count, value):
            self.values.remove(value)
            return 1

    def test_processor_result_is_retained_when_status_update_fails(self):
        result_json = json.dumps({
            "id_raw_post": 11,
            "success": False,
            "error": "Temporary database error",
        })
        orchestrator = object.__new__(Orchestrator)
        orchestrator.redis = self.FakeRedis([result_json])
        orchestrator.process_results_key = "process_results"
        orchestrator._process_metrics = {"failed": 0, "no_car": 0, "processed": 0}

        with patch.object(
            orchestrator_module.db,
            "update_post_process_status",
            side_effect=RuntimeError("local database unavailable"),
        ):
            orchestrator._process_results_from_processor()

        self.assertEqual(orchestrator.redis.values, [result_json])

    def test_normalization_result_does_not_change_ollama_post_status(self):
        result_json = json.dumps({
            "id_raw_post": 11,
            "id_raw_car_data": 42,
            "success": True,
            "car": {"make": "Toyota", "model": "Corolla"},
        })
        orchestrator = object.__new__(Orchestrator)
        orchestrator.redis = self.FakeRedis([result_json])
        orchestrator.process_results_key = "process_results"
        orchestrator._cloud_enabled = False
        orchestrator._process_metrics = {"failed": 0, "no_car": 0, "processed": 0}

        with patch.object(orchestrator_module.db, "update_post_process_status") as update:
            orchestrator._process_results_from_processor()

        update.assert_not_called()
        self.assertEqual(orchestrator.redis.values, [])

    def test_invalid_normalization_result_does_not_change_ollama_post_status(self):
        result_json = json.dumps({
            "id_raw_post": 11,
            "id_raw_car_data": 42,
            "success": False,
            "raw_post_status": "invalid",
            "skipped_reason": "Missing model",
        })
        orchestrator = object.__new__(Orchestrator)
        orchestrator.redis = self.FakeRedis([result_json])
        orchestrator.process_results_key = "process_results"
        orchestrator._process_metrics = {"failed": 0, "no_car": 0, "processed": 0}

        with patch.object(orchestrator_module.db, "update_post_process_status") as update:
            orchestrator._process_results_from_processor()

        update.assert_not_called()

    def test_cloud_upsert_failure_does_not_change_ollama_post_status(self):
        result_json = json.dumps({
            "id_raw_post": 11,
            "id_raw_car_data": 42,
            "success": True,
            "car": {"make": "Toyota", "model": "Corolla"},
        })
        orchestrator = object.__new__(Orchestrator)
        orchestrator.redis = self.FakeRedis([result_json])
        orchestrator.process_results_key = "process_results"
        orchestrator._cloud_enabled = True
        orchestrator._process_metrics = {"failed": 0, "no_car": 0, "processed": 0}

        with patch.object(orchestrator_module.db, "update_post_process_status") as update:
            with patch.object(orchestrator_module.cloud_db, "upsert_car", return_value=False):
                orchestrator._process_results_from_processor()

        update.assert_not_called()

    def test_cloud_upsert_does_not_receive_source_url(self):
        orchestrator = object.__new__(Orchestrator)
        orchestrator._cloud_enabled = True
        orchestrator._process_metrics = {"failed": 0, "no_car": 0, "processed": 0}
        result = {
            "id_raw_post": 11,
            "id_raw_car_data": 42,
            "source_url": "https://example.test/11",
            "success": True,
            "car": {"make": "Toyota", "model": "Corolla"},
        }

        with patch.object(orchestrator_module.cloud_db, "upsert_car", return_value=True) as upsert:
            orchestrator._handle_processor_result(result)

        car_data = upsert.call_args.args[0]
        self.assertNotIn("source_url", car_data)

    def test_post_without_raw_car_data_is_not_marked_processed(self):
        result_json = json.dumps({
            "id_raw_post": 11,
            "success": False,
            "car": None,
        })
        orchestrator = object.__new__(Orchestrator)
        orchestrator.redis = self.FakeRedis([result_json])
        orchestrator.process_results_key = "process_results"
        orchestrator._process_metrics = {"failed": 0, "no_car": 0, "processed": 0}

        with patch.object(orchestrator_module.db, "update_post_process_status") as update:
            orchestrator._process_results_from_processor()

        update.assert_called_once_with(11, "invalid")

    def test_scrape_result_error_does_not_block_processor_refill(self):
        orchestrator = object.__new__(Orchestrator)
        orchestrator.running = True
        orchestrator._process_results_from_processor = Mock()
        orchestrator._queue_pending_raw_posts = Mock()
        orchestrator._process_results = Mock(
            side_effect=RuntimeError("Scrape database unavailable")
        )
        orchestrator._process_errors = Mock()
        orchestrator.task_manager = Mock()

        def stop_after_one_cycle(_):
            orchestrator.running = False

        with patch.object(orchestrator_module.time, "sleep", side_effect=stop_after_one_cycle):
            with patch.object(orchestrator_module.time, "time", return_value=1000):
                orchestrator._monitor_loop()

        orchestrator._process_results_from_processor.assert_called_once_with()
        orchestrator._queue_pending_raw_posts.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()