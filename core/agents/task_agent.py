# EchoMind — Task Memory Agent

import logging
from datetime import datetime, timezone
from typing import List, Dict, Optional

from ..scoring import parse_db_ts
from ..models.task import TaskMemory
from ..storage.sqlite_store import stable_memory_key

logger = logging.getLogger("MemoryAgent")


class TaskMemoryAgent:
    MAX_ITEMS = 5000  # default; overridable per instance (v1.2.22)

    def __init__(self, max_items: int = None):
        if max_items is not None:
            self.max_items = int(max_items)
        self.store: Dict[str, TaskMemory] = {}

    def _evict_oldest(self):
        """LRU eviction: remove oldest 10% when over max_items."""
        limit = getattr(self, "max_items", self.MAX_ITEMS)
        if len(self.store) <= limit:
            return
        excess = len(self.store) - int(limit * 0.9)
        logger.warning(
            "%s eviction: store=%d > max_items=%d; evicting %d oldest",
            self.__class__.__name__, len(self.store), limit, excess)

        def _age(task: TaskMemory) -> float:
            parsed = parse_db_ts(task.updated_at or task.created_at)
            return parsed.timestamp() if parsed else float("-inf")

        for k in sorted(self.store, key=lambda key: _age(self.store[key]))[:excess]:
            del self.store[k]


    

    def create_task(self, user_id: str, task_id: str, title: str,
                     steps: List[Dict], profile: str = "default",
                     project: str = "default", task_type: str = None,
                     metadata: Dict = None, task_status: str = "pending") -> str:
        entry_metadata = {"task_type": task_type} if task_type else {}
        # v1.2.14 provenance: caller metadata (e.g. the source envelope) is
        # merged after the task_type so an explicit envelope key wins.
        if isinstance(metadata, dict):
            entry_metadata.update(metadata)
        task = TaskMemory(
            user_id=user_id, task_id=task_id, title=title,
            status=task_status or "pending",
            steps=steps, profile=profile, project=project,
            metadata=entry_metadata,
        )
        store_key = stable_memory_key(user_id, task_id)
        self.store[store_key] = task
        self._evict_oldest()
        logger.info(f"Task created: {store_key}")
        return task.id

    def update_step(self, task_id: str, step_index: int, status: str, result: str) -> bool:
        if task_id not in self.store:
            return False
        task = self.store[task_id]
        if step_index >= len(task.steps):
            return False
        task.steps[step_index]["status"] = status
        task.steps[step_index]["result"] = result
        task.updated_at = datetime.now(timezone.utc)
        return True

    def get_task_progress(self, task_id: str) -> Optional[Dict]:
        if task_id not in self.store:
            return None
        task = self.store[task_id]
        return {
            "status": task.status, "steps": task.steps,
            "title": task.title, "updated_at": task.updated_at.isoformat(),
        }

    def get_recent_tasks(self, user_id: str, task_type: str = None, project: str = None,
                          limit: int = 5, profile: str = None) -> List[Dict]:
        tasks = [t for t in self.store.values()
                 if t.user_id == user_id
                 and (not project or t.project == project)
                 and (not profile or t.profile == profile)
                 and (not task_type or t.metadata.get("task_type") == task_type)]
        tasks.sort(key=lambda x: x.updated_at or datetime.now(timezone.utc), reverse=True)
        return [{"task_id": t.task_id, "title": t.title, "status": t.status,
                 "created_at": t.created_at.isoformat() if t.created_at else "",
                 "updated_at": t.updated_at.isoformat() if t.updated_at else ""} for t in tasks[:limit]]
