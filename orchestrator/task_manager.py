"""
Task manager for the CardataScraper orchestrator.
Manages the state of scraping tasks in Redis.
"""

import json
import time
import uuid
from typing import Optional, Dict, Any, List


class TaskManager:
    """Manages scraping tasks using Redis as the backend."""

    def __init__(self, redis_client):
        """
        Initialize the task manager.

        Args:
            redis_client: Redis client instance
        """
        self.redis = redis_client
        self.tasks_key = "orchestrator:tasks"
        self.results_key = "scrape_results"
        self.errors_key = "scrape_errors"
        self.queue_key = "scrape_tasks"
        self.seen_hashes_key = "orchestrator:seen_hashes"

    def create_task(self, url: str) -> Optional[Dict[str, Any]]:
        """
        Create a new scraping task.

        Unlike the previous implementation, this no longer blocks duplicate URLs.
        The same URL can be scraped repeatedly; the orchestrator's auto-cycler
        controls the frequency, prioritizing the least recently scraped sources.

        Args:
            url: The Facebook Marketplace URL to scrape

        Returns:
            Task dict if created
        """
        task_id = str(uuid.uuid4())
        task = {
            "taskId": task_id,
            "url": url,
            "status": "pending",
            "createdAt": time.time(),
            "updatedAt": time.time(),
        }

        # Store task
        self.redis.hset(self.tasks_key, task_id, json.dumps(task))

        # Track last scrape time for this URL in Redis (no blocking, just tracking)
        url_hash = hash(url)
        self.redis.set(f"{self.seen_hashes_key}:url:{url_hash}:last_scraped", time.time())

        # Add to queue
        self.redis.rpush(self.queue_key, json.dumps(task))

        print(f"[TaskManager] Task created: {task_id} for {url}")
        return task

    def create_multiple_tasks(self, urls: List[str]) -> Dict[str, Any]:
        """
        Create multiple scraping tasks.

        Args:
            urls: List of Facebook Marketplace URLs

        Returns:
            Dict with created count (all URLs are now accepted)
        """
        created = 0

        for url in urls:
            result = self.create_task(url)
            if result:
                created += 1

        return {
            "created": created,
            "duplicates": 0,
            "total": len(urls),
        }

    def update_task_status(self, task_id: str, status: str, error: Optional[str] = None):
        """
        Update the status of a task.

        Args:
            task_id: The task ID
            status: New status (pending, scraping, completed, failed)
            error: Optional error message
        """
        task_json = self.redis.hget(self.tasks_key, task_id)
        if not task_json:
            return

        task = json.loads(task_json)
        task["status"] = status
        task["updatedAt"] = time.time()
        if error:
            task["error"] = error

        self.redis.hset(self.tasks_key, task_id, json.dumps(task))

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """
        Get a task by ID.

        Args:
            task_id: The task ID

        Returns:
            Task dict or None if not found
        """
        task_json = self.redis.hget(self.tasks_key, task_id)
        if not task_json:
            return None
        return json.loads(task_json)

    def get_all_tasks(self) -> List[Dict[str, Any]]:
        """
        Get all tasks.

        Returns:
            List of all task dicts
        """
        tasks = self.redis.hgetall(self.tasks_key)
        return [json.loads(task) for task in tasks.values()]

    def get_tasks_by_status(self, status: str) -> List[Dict[str, Any]]:
        """
        Get tasks filtered by status.

        Args:
            status: Status to filter by

        Returns:
            List of tasks with the specified status
        """
        all_tasks = self.get_all_tasks()
        return [task for task in all_tasks if task.get("status") == status]

    def get_queue_length(self) -> int:
        """
        Get the number of tasks in the queue.

        Returns:
            Number of pending tasks
        """
        return self.redis.llen(self.queue_key)

    def get_results_count(self) -> int:
        """
        Get the number of results stored.

        Returns:
            Number of results
        """
        return self.redis.llen(self.results_key)

    def get_errors_count(self) -> int:
        """
        Get the number of errors stored.

        Returns:
            Number of errors
        """
        return self.redis.llen(self.errors_key)

    def get_status_summary(self) -> Dict[str, Any]:
        """
        Get a summary of the orchestrator status.

        Returns:
            Dict with status information
        """
        all_tasks = self.get_all_tasks()

        status_counts = {}
        for task in all_tasks:
            status = task.get("status", "unknown")
            status_counts[status] = status_counts.get(status, 0) + 1

        return {
            "total_tasks": len(all_tasks),
            "pending_tasks": self.get_queue_length(),
            "results_count": self.get_results_count(),
            "errors_count": self.get_errors_count(),
            "status_breakdown": status_counts,
        }

    def cleanup_old_tasks(self, max_age_hours: int = 24):
        """
        Remove tasks older than the specified age.

        Args:
            max_age_hours: Maximum age in hours
        """
        current_time = time.time()
        max_age_seconds = max_age_hours * 3600

        tasks = self.redis.hgetall(self.tasks_key)
        for task_id, task_json in tasks.items():
            task = json.loads(task_json)
            if current_time - task.get("createdAt", 0) > max_age_seconds:
                self.redis.hdel(self.tasks_key, task_id)
                print(f"[TaskManager] Cleaned up old task: {task_id}")

    def get_url_last_scraped(self, url: str) -> Optional[float]:
        """
        Get the last scraped timestamp for a URL.

        Args:
            url: The URL to check

        Returns:
            Timestamp (float) if the URL was scraped before, None otherwise
        """
        url_hash = hash(url)
        last_scraped = self.redis.get(f"{self.seen_hashes_key}:url:{url_hash}:last_scraped")
        if last_scraped:
            return float(last_scraped)
        return None

    def get_urls_last_scraped(self, urls: List[str]) -> Dict[str, Optional[float]]:
        """
        Get last scraped timestamps for multiple URLs.

        Args:
            urls: List of URLs to check

        Returns:
            Dict mapping URL to last scraped timestamp (None if never scraped)
        """
        result = {}
        for url in urls:
            result[url] = self.get_url_last_scraped(url)
        return result
