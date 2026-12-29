from fastapi import APIRouter

from .agent_stream import router as agent_stream_router
from .auth import router as auth_router
from .clipboard import router as clipboard_router
from .codex import router as codex_router
from .dot import router as dot_router
from .env_presets import router as env_presets_router
from .feedback_automation import router as feedback_automation_router
from .feishu_bot import alias_router as feishu_bot_alias_router
from .feishu_bot import router as feishu_bot_router
from .filesystem import router as filesystem_router
from .goal_runs import router as goal_runs_router
from .maso import router as maso_router
from .patrol import router as patrol_router
from .quota import router as quota_router
from .remote import router as remote_router
from .scheduled_tasks import router as scheduled_tasks_router
from .search import router as search_router
from .subagents import router as subagents_router
from .system import router as system_router
from .tab_child_work import router as tab_child_work_router
from .tabs import router as tabs_router
from .terminal import router as terminal_router
from .timing import router as timing_router
from .token_usage import router as token_usage_router
from .voice import router as voice_router
from .workspaces import router as workspaces_router

api_router = APIRouter()
api_router.include_router(auth_router)
api_router.include_router(feedback_automation_router)
api_router.include_router(tabs_router)
api_router.include_router(tab_child_work_router)
api_router.include_router(terminal_router)
api_router.include_router(filesystem_router)
api_router.include_router(feishu_bot_router)
api_router.include_router(feishu_bot_alias_router)
api_router.include_router(goal_runs_router)
api_router.include_router(maso_router)
api_router.include_router(patrol_router)
api_router.include_router(remote_router)
api_router.include_router(system_router)
api_router.include_router(clipboard_router)
api_router.include_router(workspaces_router)
api_router.include_router(codex_router)
api_router.include_router(env_presets_router)
api_router.include_router(scheduled_tasks_router)
api_router.include_router(search_router)
api_router.include_router(subagents_router)
api_router.include_router(agent_stream_router)
api_router.include_router(dot_router)
api_router.include_router(quota_router)
api_router.include_router(timing_router)
api_router.include_router(token_usage_router)
api_router.include_router(voice_router)

__all__ = ["api_router"]
