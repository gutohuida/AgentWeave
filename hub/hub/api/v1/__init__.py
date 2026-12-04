"""Compose all v1 routers."""

from fastapi import APIRouter

from .accounting import router as accounting_router
from .agent_actions import router as agent_actions_router
from .agent_chat import conversations_router as project_conversations_router
from .agent_chat import instance_conversations_router
from .agent_chat import router as agent_chat_router
from .agent_trigger import router as agent_trigger_router
from .agents import router as agents_router
from .changes import router as changes_router
from .charters import router as charters_router
from .checkpoints import router as checkpoints_router
from .checks import checks_router
from .dashboards import agent_router as dashboards_agent_router
from .dashboards import router as dashboards_router
from .events import instance_router as instance_events_router
from .events import router as events_router
from .fs_browse import router as fs_browse_router
from .history import router as history_router
from .hub_settings import router as hub_settings_router
from .inbound_queue import router as inbound_queue_router
from .inbound_queue import statuses_router as queue_statuses_router
from .instructions import router as instructions_router
from .jobs import router as jobs_router
from .ledger import router as ledger_router
from .logs import router as logs_router
from .loops import router as loops_router
from .manager import router as manager_router
from .mender import mender_router, stalls_router
from .messages import router as messages_router
from .model_catalog import router as model_catalog_router
from .native_dialog import router as native_dialog_router
from .notify_settings import router as notify_settings_router
from .opencode import router as opencode_router
from .overview import router as overview_router
from .permissions import router as permissions_router
from .projects import router as projects_router
from .questions import router as questions_router
from .runners import router as runners_router
from .runs import router as runs_router
from .session_sync import router as session_sync_router
from .settings_proposals import router as settings_proposals_router
from .setup import router as setup_router
from .spec import instance_builds_router
from .spec import router as spec_router
from .stats import router as stats_router
from .status import instance_router as instance_work_router
from .status import router as status_router
from .tasks import router as tasks_router
from .terminal import agent_router as terminal_agent_router
from .terminal import router as terminal_router
from .thread import router as thread_router
from .traces import router as traces_router
from .usage_windows import router as usage_windows_router
from .vault import router as vault_router
from .workspace import router as workspace_router
from .worktrees import router as worktrees_router

v1_router = APIRouter(prefix="/api/v1")
v1_router.include_router(projects_router)
v1_router.include_router(instance_events_router)
v1_router.include_router(model_catalog_router)
v1_router.include_router(fs_browse_router)
v1_router.include_router(native_dialog_router)
v1_router.include_router(notify_settings_router)
v1_router.include_router(hub_settings_router)
v1_router.include_router(instance_conversations_router)
v1_router.include_router(instance_builds_router)
v1_router.include_router(instance_work_router)
v1_router.include_router(usage_windows_router)

project_resources_router = APIRouter(prefix="/projects/{project_id}")
project_resources_router.include_router(accounting_router)
project_resources_router.include_router(ledger_router)
project_resources_router.include_router(overview_router)
project_resources_router.include_router(stats_router)
project_resources_router.include_router(thread_router)
project_resources_router.include_router(messages_router)
project_resources_router.include_router(tasks_router)
project_resources_router.include_router(checks_router)
project_resources_router.include_router(questions_router)
project_resources_router.include_router(permissions_router)
project_resources_router.include_router(status_router)
project_resources_router.include_router(events_router)
project_resources_router.include_router(agent_trigger_router)
project_resources_router.include_router(agents_router)
project_resources_router.include_router(agent_chat_router)
project_resources_router.include_router(project_conversations_router)
project_resources_router.include_router(session_sync_router)
project_resources_router.include_router(jobs_router)
project_resources_router.include_router(loops_router)
project_resources_router.include_router(instructions_router)
project_resources_router.include_router(spec_router)
project_resources_router.include_router(logs_router)
project_resources_router.include_router(changes_router)
project_resources_router.include_router(worktrees_router)
project_resources_router.include_router(inbound_queue_router)
project_resources_router.include_router(queue_statuses_router)
project_resources_router.include_router(workspace_router)
project_resources_router.include_router(checkpoints_router)
project_resources_router.include_router(runners_router)
project_resources_router.include_router(opencode_router)
project_resources_router.include_router(runs_router)
project_resources_router.include_router(charters_router)
project_resources_router.include_router(manager_router)
project_resources_router.include_router(stalls_router)
project_resources_router.include_router(vault_router)
project_resources_router.include_router(traces_router)
project_resources_router.include_router(history_router)
project_resources_router.include_router(dashboards_router)
project_resources_router.include_router(terminal_router)
project_resources_router.include_router(settings_proposals_router)
v1_router.include_router(project_resources_router)

v1_router.include_router(mender_router)
v1_router.include_router(agent_actions_router)
v1_router.include_router(dashboards_agent_router)
v1_router.include_router(terminal_agent_router)
v1_router.include_router(setup_router)
