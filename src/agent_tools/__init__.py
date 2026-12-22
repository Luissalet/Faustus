"""
agent_tools.py — Facade module.

Re-exports tool parsing, schemas, execution, and implementations
for backward compatibility. All importers continue to work unchanged.

Sub-modules:
  - tool_parsing.py: regex patterns, parse/strip functions
  - tool_schemas.py: FUNCTION_TOOL_SCHEMAS, function_call_to_tool_block
  - tool_execution.py: execute_tool_block, format_tool_result, MCP helpers
  - tool_implementations.py: all do_* tool functions
"""

import logging
from collections import namedtuple

from src.tool_security import BUILTIN_EMAIL_TOOLS
from src.tool_utils import _truncate, get_mcp_manager, set_mcp_manager

logger = logging.getLogger(__name__)

from .subprocess_tools import BashTool, PythonTool, PowerShellTool
from .web_tools import WebSearchTool, WebFetchTool
from .filesystem_tools import ReadFileTool, WriteFileTool, EditFileTool, ApplyPatchTool, LsTool, GlobTool, GrepTool, GetWorkspaceTool
from .coding_tools import TodoWriteTool
from .subagent_tools import DelegateAgentsTool
from .night_shift_tools import (
    NightShiftTool, night_shift_decide, night_shift_deliveries, night_shift_pick, night_shift_plan, night_shift_queue,
)
from .swarm_tools import SwarmCancelTool, SwarmMapTool, SwarmResultsTool, SwarmStatusTool
from .code_tools import FindSymbolTool, CallersTool, TestsForTool, RenameSymbolTool
from .code_history_tools import CodeHistoryTool
from .document_tools import CreateDocumentTool, UpdateDocumentTool, EditDocumentTool, SuggestDocumentTool, ManageDocumentTool
from .interaction_tools import AskUserTool, UpdatePlanTool, LookupToolsTool
from .model_interaction_tools import ChatWithModelTool, AskTeacherTool, ListModelsTool
from .media_tools import InspectMediaTool, InspectDeliverableTool, MediaTransformTool, ImageJobTool
from .bg_job_tools import ManageBgJobsTool
from .session_tools import CreateSessionTool, ListSessionsTool, SendToSessionTool, ManageSessionTool
from .admin_tools import (
    ADMIN_TOOL_HANDLERS,
    do_manage_endpoints, do_manage_mcp, do_manage_webhooks,
    do_manage_tokens, do_manage_settings,
)
from .desktop_tools import DESKTOP_TOOL_HANDLERS, DESKTOP_TOOLS, ManageDesktopControlTool
from .desktop_semantic_tools import DESKTOP_SEMANTIC_TOOL_HANDLERS, SEMANTIC_TOOLS
from .exec_tools import InstallDependenciesTool, ManageScriptsTool
from .browser_tools import CaptureEvidenceTool, BrowserExtractTool
from .spreadsheet_tools import ManageSpreadsheetTool
from .git_tools import (
    GitInitTool, GitPublishTool, GitRadarTool, GitStatusTool, GitLogTool, GitDiffTool,
    GitBranchTool, GitCheckoutTool, GitCommitTool,
    GitMergeTool, GitDeleteBranchTool,
    GitPushTool, GitPullTool, GitFetchTool,
    GithubIssueTool, GitOpenPrTool,
)
from .github_ops_tools import (
    GithubLabelsTool, GithubLabelsSyncTool, GithubNotesTool, GithubReleaseCheckTool,
)
from .board_tools import (
    BoardListTool, BoardReadyTool, BoardGetTool,
    BoardCreateTool, MeetingActionsToBoardTool, BoardUpdateTool, BoardCommentTool,
    BoardLinkTool, BoardClaimTool,
)
from .requirement_tools import (
    ReqListTool, ReqGetTool, ReqMatrixTool,
    ReqProposeTool, ReqLinkTool,
)
from .project_concepts_tools import (
    ConceptsUnderstandTool, ConceptGetTool, ConceptsRootsTool,
    ConceptUpsertTool, ConceptLinkTool, ConceptRemoveTool,
)
from .project_workspace_tools import ProjectWorkspaceTool
from .design_canvas_tools import DesignCanvasTool
from .context_recall_tools import ContextRecallTool
from .brain_tools import BrainTool
from .plugin_tools import PluginAppTool, PluginsListTool
from .coworker_tools import CoworkerListTool, CoworkerRunTool, CoworkerSaveTool
from .alternatives_tools import (
    AltStartTool, AltCompareTool, AltApplyTool,
)
from .code_mode_tool import RunCodeTool
from .fanout_tools import (
    FanoutRunTool, FanoutStatusTool, FanoutResultsTool, FanoutApplyTool,
)
from .context_overflow_tool import ReadOverflowTool
from .artifact_read_tool import ReadArtifactTool, ArtifactSearchTool
from .reach_tools import ReachReadTool, ReachSearchTool, ReachDoctorTool, ReachExtractTool, ReachReadManyTool, ReachBrowserTool, ReachCrawlTool, ReachRecipeTool
from .brain_graph_tool import BrainGraphTool
from .graph_ask_tool import GraphAskTool
from .brain_canvas_tools import BrainCanvasExportTool, BrainCanvasImportTool
# Obsidian Bases over the Cerebro, goldfish reviews, experiment arms, the improvement loop and the prompt mirror.
from .brain_bases_tools import BrainBaseTool
from .goldfish_tools import GoldfishReviewTool
from .loop_lab_tools import LoopCardPlanTool, LoopArmsTool, LoopImproveTool, PromptMirrorTool
from .derivation_tools import RecipeLearnTool, DerivationGraphTool, DecisionMapTool
from .code_graph_tools import (
    CodeGraphIndexTool, CodeGraphSearchTool, CodeGraphTraceTool,
    CodeGraphChangesTool, CodeGraphImpactTool, CodeGraphArchitectureTool,
    CodeGraphSnippetTool, CodeGraphCochangesTool, CodeGraphRiskTool,
    CodeGraphCommunitiesTool, CodeGraphFlowsTool, CodeGraphDriftTool,
    CodeGraphDossierTool, CodeGraphLocateTool, CodeGraphContextPackTool,
    CodeGraphBusinessRouteTool, CodeGraphHandoffTool, CodeFloorplanTool,
)
from .structural_search_tools import StructuralSearchTool, StructuralRewriteTool
from .doc_claims_tool import DocClaimsCheckTool
from .doc_lint_tool import DocLintTool
from .prune_tools import PagePruneTool
from .blender_scene_tool import BlenderSceneTool
from .unity_tool import UnityTool
from .godot_tool import GodotTool
from .schema_extraction_tool import ExtractToSchemaTool
from .visual_index_tool import (
    VisualIndexAddTool, VisualSearchTool, ViewTileTool, VisualIndexListTool, VisualIndexRemoveTool,
)
from .hoard_project_tool import HoardProjectTool
from .process_tools import (
    ProcessListTool, ProcessReadTool, ProcessStartTool, ProcessStopTool, ProcessWriteStdinTool,
)
from .sandbox_probe_tool import SandboxProbeTool
from .turn_review_tool import TurnReviewTool
from .model_hedge_tool import ModelHedgeTool
from .run_report_tool import RunReportTool
from .agent_message_tool import AgentMessageTool
from .pdf_ops_tool import PdfOpsTool
from .page_snapshot_tools import PageFindTool, PageWindowTool
from .check_score_tool import CheckScoreTool
from .pdf_tree_tool import PdfOutlineTool, PdfReadSectionTool, PdfFindSectionTool
from .image_inspect_tool import InspectImageTool
from .text_inspect_tool import inspect_text
from .goal_tools import GoalDefineTool, GoalStatusTool, GoalEvaluateTool, GoalEvidenceTool
from .plan_tools import PlanStatusTool, PlanTaskTool, PlanDoneTool, PlanSkipTool, PlanNextTool
from .contract_tools import CriteriaCheckTool
from .prior_art_tools import PriorArtTool
from .origin_tools import ProjectOriginTool
from .uncertainty_tool import UncertaintyNextObservationTool
from .delivery_tool import DeliveryPackageTool, ScopeCompareTool, CommissionOfficeTool, ReviewDeskTool
from .app_dock_tools import AppOpenTool, AppViewTool, AppActTool
from .annotation_tools import AnnotateOpenTool, AnnotationsListTool, ReviewOpenTool, ReviewGuideTool
from .web_guidance_tools import WebGuidanceTool
from .pizarra_tools import PizarraCreateTool, PizarraReadTool, PizarraEditTool, PizarraArrangeTool
from .sheet_tools import SheetCreateTool, SheetReadTool, SheetWriteTool, SheetQueryTool
from .panel_tools import (
    PanelCreateTool, PanelUpdateTool, PanelGetTool, PanelListTool, PanelDeleteTool,
    PanelCheckTool, PanelVersionsTool, PanelRestoreTool,
    PanelDbQueryTool, PanelDbExecTool, PanelActionSetTool, PanelActionListTool, PanelActionRunTool,
    PanelFromTemplateTool, PanelSourcesTool,
)
from .miniapp_tools import (
    MiniappMakeTool, MiniappChangeTool, MiniappListTool, MiniappDataTool, MiniappKeepTool,
)
from .loop_card_tools import (
    LoopCardCreateTool, LoopCardCheckTool, LoopCardListTool, LoopCardGetTool, LoopCardDeleteTool,
)
from .ci_tools import CiFailuresTool
from .coordination_tool import CoordinationTool
from src.coordination.tools import NAMES as _COORDINATION_TOOLS

TOOL_HANDLERS = {
    "bash": BashTool().execute,
    "python": PythonTool().execute,
    "powershell": PowerShellTool().execute,
    "web_search": WebSearchTool().execute,
    "web_fetch": WebFetchTool().execute,
    "read_file": ReadFileTool().execute,
    "inspect_media": InspectMediaTool().execute,
    "inspect_deliverable": InspectDeliverableTool().execute,
    # A document (or text) into the user's JSON Schema, every kept value
    # backed by a quote of the document -- src/schema_extraction.py.
    "extract_to_schema": ExtractToSchemaTool().execute,
    # Local visual index of screenshots (PDF pages, web pages, pictures cut into strips
    # and searched by meaning) -- src/visual_index/ + src/agent_tools/visual_index_tool.py.
    "visual_index_add": VisualIndexAddTool().execute,
    "visual_search": VisualSearchTool().execute,
    "view_tile": ViewTileTool().execute,
    "visual_index_list": VisualIndexListTool().execute,
    "visual_index_remove": VisualIndexRemoveTool().execute,
    "hoard_project_search": HoardProjectTool('search').execute,
    "hoard_project_recall": HoardProjectTool('recall').execute,
    "image_job": ImageJobTool().execute,
    # Targeted look at ONE image/PDF page: ask a specific question about a
    # region, crop/rotate/zoom/enhance, overlay a grid, detect shapes locally,
    # or compare two images -- src/image_inspection.py + this module's own
    # src/agent_tools/image_inspect_tool.py.
    "inspect_image": InspectImageTool().execute,
    "inspect_text": inspect_text,
    "plan_media_transform": MediaTransformTool(preview=True).execute,
    "transform_media": MediaTransformTool().execute,
    "write_file": WriteFileTool().execute,
    "edit_file": EditFileTool().execute,
    "apply_patch": ApplyPatchTool().execute,
    "todowrite": TodoWriteTool().execute,
    "delegate_agents": DelegateAgentsTool().execute,
    "ls": LsTool().execute,
    # A15: re-acquire a tool body the mid-turn compaction spilled to disk.
    "read_overflow": ReadOverflowTool().execute,
    # A12: read back an offloaded (oversized) tool result by range or query.
    "read_artifact": ReadArtifactTool().execute,
    # A12 follow-up: BM25 full-text search over offloaded tool results.
    "artifact_search": ArtifactSearchTool().execute,
    "glob": GlobTool().execute,
    "grep": GrepTool().execute,
    "find_symbol": FindSymbolTool().execute,
    "callers": CallersTool().execute,
    "tests_for": TestsForTool().execute,
    "rename_symbol": RenameSymbolTool().execute,
    "install_dependencies": InstallDependenciesTool().execute,
    "manage_scripts": ManageScriptsTool().execute,
    "manage_desktop_control": ManageDesktopControlTool().execute,
    "capture_evidence": CaptureEvidenceTool().execute,
    "browser_extract": BrowserExtractTool().execute,
    "manage_spreadsheet": ManageSpreadsheetTool().execute,
    "create_document": CreateDocumentTool().execute,
    "update_document": UpdateDocumentTool().execute,
    "edit_document": EditDocumentTool().execute,
    "suggest_document": SuggestDocumentTool().execute,
    "manage_documents": ManageDocumentTool().execute,
    "get_workspace": GetWorkspaceTool().execute,
    "ask_user": AskUserTool().execute,
    "update_plan": UpdatePlanTool().execute,
    "lookup_tools": LookupToolsTool().execute,
    "chat_with_model": ChatWithModelTool().execute,
    "ask_teacher": AskTeacherTool().execute,
    "list_models": ListModelsTool().execute,
    "manage_bg_jobs": ManageBgJobsTool().execute,
    "create_session": CreateSessionTool().execute,
    "list_sessions": ListSessionsTool().execute,
    "send_to_session": SendToSessionTool().execute,
    "manage_session": ManageSessionTool().execute,
    # Git tools (Lote 87, OBJ-4): "gestionarlo en vivo con el modelo" --
    # thin executors over src.git_panel, same runner the Source Control
    # panel uses. See src/agent_tools/git_tools.py for workspace confinement
    # and the agent git policy gate.
    "git_init": GitInitTool().execute,
    "git_publish": GitPublishTool().execute,
    "git_radar": GitRadarTool().execute,
    "git_status": GitStatusTool().execute,
    "git_log": GitLogTool().execute,
    "git_diff": GitDiffTool().execute,
    "git_branch": GitBranchTool().execute,
    "git_checkout": GitCheckoutTool().execute,
    "git_commit": GitCommitTool().execute,
    "git_merge": GitMergeTool().execute,
    "git_delete_branch": GitDeleteBranchTool().execute,
    "git_push": GitPushTool().execute,
    "git_pull": GitPullTool().execute,
    "git_fetch": GitFetchTool().execute,
    # GitHub issue -> pull request (src/github_pr.py).
    "github_issue": GithubIssueTool().execute,
    "git_open_pr": GitOpenPrTool().execute,
    # /github: labels, release notes, release check (src/github_ops.py).
    "github_labels": GithubLabelsTool().execute,
    "github_labels_sync": GithubLabelsSyncTool().execute,
    "github_notes": GithubNotesTool().execute,
    "github_release_check": GithubReleaseCheckTool().execute,
    # Project board tools (Lote 92, OBJ-6): "the project's task list" --
    # thin executors over src.project_board. See src/agent_tools/board_tools.py.
    "board_list": BoardListTool().execute,
    "board_ready": BoardReadyTool().execute,
    "board_get": BoardGetTool().execute,
    "board_create": BoardCreateTool().execute,
    "meeting_actions_to_board": MeetingActionsToBoardTool().execute,
    "board_update": BoardUpdateTool().execute,
    "board_comment": BoardCommentTool().execute,
    "board_link": BoardLinkTool().execute,
    "board_claim": BoardClaimTool().execute,
    # Versioned requirements tools (ADP-18/19/20): thin executors over
    # src.requirements. See src/agent_tools/requirement_tools.py.
    "req_list": ReqListTool().execute,
    "req_get": ReqGetTool().execute,
    "req_matrix": ReqMatrixTool().execute,
    "req_propose": ReqProposeTool().execute,
    "req_link": ReqLinkTool().execute,
    # Project concepts: the agent's own persistent, per-project architecture
    # graph. See src/agent_tools/project_concepts_tools.py.
    "concepts_understand": ConceptsUnderstandTool().execute,
    "concept_get": ConceptGetTool().execute,
    "concepts_roots": ConceptsRootsTool().execute,
    "concept_upsert": ConceptUpsertTool().execute,
    "concept_link": ConceptLinkTool().execute,
    "concept_remove": ConceptRemoveTool().execute,
    # OBJ-30: declare the design before writing code, and file it in the same
    # graph. See src/agent_tools/design_canvas_tools.py.
    "design_canvas": DesignCanvasTool().execute,
    # OBJ-29: bring back what the live context packet omitted for budget, by
    # the `[ctx:<id>]` its footer lists. See src/agent_tools/context_recall_tools.py.
    "context_recall": ContextRecallTool().execute,
    # The second brain: markdown vault notes + typed entities with facts and
    # relations over time. See src/agent_tools/brain_tools.py.
    "brain": BrainTool().execute,
    # The user's own applications, connected as plugins. Reading the list is
    # free; starting one is an act and is gated as such. See
    # src/agent_tools/plugin_tools.py and src/plugin_runtime.py.
    "plugins_list": PluginsListTool().execute,
    "coworker_list": CoworkerListTool().execute,
    "coworker_run": CoworkerRunTool().execute,
    "coworker_save": CoworkerSaveTool().execute,
    "plugin_app": PluginAppTool().execute,
    # Isolated, comparable alternatives (CMP-13, W2-G): thin executors over
    # src.alternatives. See src/agent_tools/alternatives_tools.py.
    "alt_start": AltStartTool().execute,
    "alt_compare": AltCompareTool().execute,
    "alt_apply": AltApplyTool().execute,
    # Code Mode (T6, A10/A11): compose several tool calls in one isolated
    # subprocess round instead of one model round trip per call. See
    # src/code_mode/ and src/agent_tools/code_mode_tool.py.
    "run_code": RunCodeTool().execute,
    # Reach (R1): "eyes on the internet" channels with real, ordered backend
    # fallback. See src/reach/ and src/agent_tools/reach_tools.py.
    "reach_read": ReachReadTool().execute,
    "reach_search": ReachSearchTool().execute,
    "reach_doctor": ReachDoctorTool().execute,
    "reach_extract": ReachExtractTool().execute,
    "reach_read_many": ReachReadManyTool().execute,
    "reach_browser": ReachBrowserTool().execute,
    "reach_crawl": ReachCrawlTool().execute,
    "reach_recipe": ReachRecipeTool().execute,
    "brain_graph": BrainGraphTool().execute,
    "graph_ask": GraphAskTool().execute,
    # The Cerebro as JSON Canvas files -- src/brain/canvas.py.
    "brain_canvas_export": BrainCanvasExportTool().execute,
    "brain_canvas_import": BrainCanvasImportTool().execute,
    # Obsidian Bases (.base) over the Cerebro's notes (src/brain/bases.py).
    "brain_base": BrainBaseTool().execute,
    # Draft with an elephant, review with goldfish (src/goldfish.py).
    "goldfish_review": GoldfishReviewTool().execute,
    # Loop Card plan, experiment arms, improvement loop (src/loop_arms.py) and prompt mirror (src/prompt_mirror.py).
    "loop_card_plan": LoopCardPlanTool().execute,
    "loop_arms": LoopArmsTool().execute,
    "loop_improve": LoopImproveTool().execute,
    "prompt_mirror": PromptMirrorTool().execute,
    # Recipes learned from finished work, selective rebuild of derived results and the
    # decision/effect map -- src/derivation_ops.py.
    "recipe_learn": RecipeLearnTool().execute,
    "derivation_graph": DerivationGraphTool().execute,
    "decision_map": DecisionMapTool().execute,
    # Code graph (R2, Reach wave): architecture/tracing queries over
    # src.context_engine.code_index's resolved graph. See src/code_graph/.
    "code_graph_index": CodeGraphIndexTool().execute,
    "code_graph_search": CodeGraphSearchTool().execute,
    "code_graph_trace": CodeGraphTraceTool().execute,
    "code_graph_changes": CodeGraphChangesTool().execute,
    "code_graph_impact": CodeGraphImpactTool().execute,
    "code_graph_risk": CodeGraphRiskTool().execute,
    "code_graph_architecture": CodeGraphArchitectureTool().execute,
    "code_graph_snippet": CodeGraphSnippetTool().execute,
    "code_graph_cochanges": CodeGraphCochangesTool().execute,
    "code_graph_communities": CodeGraphCommunitiesTool().execute,
    "code_graph_flows": CodeGraphFlowsTool().execute,
    "code_graph_drift": CodeGraphDriftTool().execute,
    "code_graph_dossier": CodeGraphDossierTool().execute,
    "code_graph_locate": CodeGraphLocateTool().execute,
    "code_graph_context_pack": CodeGraphContextPackTool().execute,
    "code_graph_business_route": CodeGraphBusinessRouteTool().execute,
    "code_graph_handoff": CodeGraphHandoffTool().execute,
    "code_floorplan": CodeFloorplanTool().execute,
    # Structural (AST-pattern) search/rewrite via ast-grep -- shape queries
    # text grep and the code graph can't express. See src/structural_search.py.
    "structural_search": StructuralSearchTool().execute,
    "structural_rewrite": StructuralRewriteTool().execute,
    # Doc-claim drift checker: grounds backticked doc claims (paths, symbols,
    # settings keys, routes, tool names) in code evidence and flags stale
    # sections. See src/doc_claims.py.
    "doc_claims_check": DocClaimsCheckTool().execute,
    # Report-only Markdown linter (headings, numbering, links, dates, required
    # sections, forbidden content). See src/doc_lint.py.
    "doc_lint": DocLintTool().execute,
    # Query-aware page pruning (src/research_prune.py): url/html/text + query
    # -> the blocks worth reading, with scores. See src/agent_tools/prune_tools.py.
    "page_prune": PagePruneTool().execute,
    # Typed 3D scenes rendered headless with Blender (src/blender_scene): probe,
    # schema, validate, run, smoke. See src/agent_tools/blender_scene_tool.py.
    "blender_scene": BlenderSceneTool().execute,
    "unity": UnityTool().execute,
    "godot": GodotTool().execute,
    # H11: one lifecycle for a process, its stdin and its output, addressed by
    # opaque handles (src/process_manager.py). H02: real allowed/forbidden
    # access checks per operation (src/sandbox_probe.py).
    "process_start": ProcessStartTool().execute,
    "process_read": ProcessReadTool().execute,
    "process_write_stdin": ProcessWriteStdinTool().execute,
    "process_stop": ProcessStopTool().execute,
    "process_list": ProcessListTool().execute,
    "sandbox_probe": SandboxProbeTool().execute,
    # R3 (Reach wave): fan one prompt across N candidate models/endpoints,
    # each isolated via src.alternatives, ranked by src.fanout.score. See
    # src/fanout/ and src/agent_tools/fanout_tools.py.
    "fanout_run": FanoutRunTool().execute,
    "fanout_status": FanoutStatusTool().execute,
    "fanout_results": FanoutResultsTool().execute,
    "fanout_apply": FanoutApplyTool().execute,
    # PDF operations (R4, Reach wave): merge/split/rotate/compress/watermark/
    # etc. over src.pdf_ops. See src/agent_tools/pdf_ops_tool.py.
    "pdf_ops": PdfOpsTool().execute,
    # Search / window the stored browser snapshot. src/agent_tools/page_snapshot_tools.py.
    "page_find": PageFindTool().execute,
    "page_window": PageWindowTool().execute,
    # Coverage-aware score for a list of checks. src/agent_tools/check_score_tool.py.
    "check_score": CheckScoreTool().execute,
    # Structural PDF navigation (tree-index RAG, src/pdf_tree.py): a
    # deterministic outline/bookmark or heading tree with EXACT page ranges,
    # read one section at a time instead of chunking by embedding similarity.
    # See src/agent_tools/pdf_tree_tool.py.
    "pdf_outline": PdfOutlineTool().execute,
    "pdf_read_section": PdfReadSectionTool().execute,
    "pdf_find_section": PdfFindSectionTool().execute,
    # Goal with completion by evidence (WP27, Creator): thin executors over
    # src.creator.goal. Only goal_evaluate can ever move a goal to done.
    "goal_define": GoalDefineTool().execute,
    "goal_status": GoalStatusTool().execute,
    "goal_evaluate": GoalEvaluateTool().execute,
    "goal_evidence": GoalEvidenceTool().execute,
    # P1: plan tracker tools (src/plan_tracker.py) — a persisted, per-project
    # plan attachment (=== File/ZIP: ... === parsed once) instead of
    # reinjected in full every chat.
    "plan_status": PlanStatusTool().execute,
    "plan_task": PlanTaskTool().execute,
    "plan_done": PlanDoneTool().execute,
    # Lot F: git history understanding for a file/symbol -- read-only, see
    # src/code_history.py / src/agent_tools/code_history_tools.py.
    "code_history": CodeHistoryTool().execute,
    # Night shift (lot E): an unattended queue of dispatch jobs run under a
    # budget, with a morning report. See src/night_shift.py.
    "night_shift": NightShiftTool().execute,
    "night_shift_queue": night_shift_queue, "night_shift_pick": night_shift_pick, "night_shift_plan": night_shift_plan,
    "night_shift_deliveries": night_shift_deliveries, "night_shift_decide": night_shift_decide,
    "plan_skip": PlanSkipTool().execute,
    "plan_next": PlanNextTool().execute,
    # Contract criteria of the turn (src/contract_criteria.py): link each one
    # to the tool call that showed it; the harness decides the state.
    "criteria_check": CriteriaCheckTool().execute,
    # Prior art (GIT-08): reuse, adapt, or write, with every repository name
    # checked live before it reaches the user. See src/prior_art.py.
    "prior_art": PriorArtTool().execute,
    # The published repository a project folder declares as its source, read
    # for the files being worked on. See src/origin_session.py.
    "project_origin": ProjectOriginTool().execute,
    # Which observation to make next among competing hypotheses (src/uncertainty_sensor.py).
    "uncertainty_next_observation": UncertaintyNextObservationTool().execute,
    # Reproducible delivery package: editables/exports reopened from source and zip (src/delivery_package.py).
    "delivery_package": DeliveryPackageTool().execute,
    # App Dock: a Hoard open beside the chat (src/app_dock.py).
    "app_open": AppOpenTool().execute,
    "app_view": AppViewTool().execute,
    "app_act": AppActTool().execute,
    # Annotations and guided review beside the chat (src/annotations.py).
    "annotate_open": AnnotateOpenTool().execute,
    "annotations_list": AnnotationsListTool().execute,
    "review_open": ReviewOpenTool().execute,
    "review_guide": ReviewGuideTool().execute,
    # Modern web guidance: the vendored guides, searched and read (src/web_guidance.py).
    "web_guidance": WebGuidanceTool().execute,
    # Pizarra / Hoja: work surfaces (src/pizarra.py, src/hoja.py).
    "pizarra_create": PizarraCreateTool().execute,
    "pizarra_read": PizarraReadTool().execute,
    "pizarra_edit": PizarraEditTool().execute,
    "pizarra_arrange": PizarraArrangeTool().execute,
    "sheet_create": SheetCreateTool().execute,
    "sheet_read": SheetReadTool().execute,
    "sheet_write": SheetWriteTool().execute,
    "sheet_query": SheetQueryTool().execute,
    # User panels (src/panels.py) and Loop Cards (src/loop_card.py).
    "panel_create": PanelCreateTool().execute,
    "panel_update": PanelUpdateTool().execute,
    "panel_get": PanelGetTool().execute,
    "panel_list": PanelListTool().execute,
    "panel_delete": PanelDeleteTool().execute,
    "panel_check": PanelCheckTool().execute,
    "panel_versions": PanelVersionsTool().execute,
    "panel_restore": PanelRestoreTool().execute,
    # A panel's own database, server actions and templates (src/panel_db.py, src/panel_actions.py, src/panel_templates).
    "panel_db_query": PanelDbQueryTool().execute,
    "panel_db_exec": PanelDbExecTool().execute,
    "panel_action_set": PanelActionSetTool().execute,
    "panel_action_list": PanelActionListTool().execute,
    "panel_action_run": PanelActionRunTool().execute,
    "panel_from_template": PanelFromTemplateTool().execute,
    "panel_sources": PanelSourcesTool().execute,
    # Mini apps (src/miniapps): made and changed with a sentence.
    "miniapp_make": MiniappMakeTool().execute,
    "miniapp_change": MiniappChangeTool().execute,
    "miniapp_list": MiniappListTool().execute,
    "miniapp_data": MiniappDataTool().execute,
    "miniapp_keep": MiniappKeepTool().execute,
    "loop_card_create": LoopCardCreateTool().execute,
    "loop_card_check": LoopCardCheckTool().execute,
    "loop_card_list": LoopCardListTool().execute,
    "loop_card_get": LoopCardGetTool().execute,
    "loop_card_delete": LoopCardDeleteTool().execute,
    # Scope comparator: initial request / agreement / new request, effects from the decision map (src/scope_compare.py).
    "scope_compare": ScopeCompareTool().execute,
    # Commission office: scope versions, milestones, deliveries, contacts, files (src/commission_office.py).
    "commission_office": CommissionOfficeTool().execute,
    # Review desk: versions as snapshots, anchored comments, one delivered version (src/review_desk.py).
    "review_desk": ReviewDeskTool().execute,
    # CI failure analyzer (lot C): what really broke in a GitHub Actions run,
    # read from the run's own logs. See src/ci_failures.py.
    "ci_failures": CiFailuresTool().execute,
    # Swarm map: one instruction over N items in parallel, sized to the
    # backend's real parallel slots. See src/swarm/.
    "swarm_map": SwarmMapTool().execute,
    "swarm_status": SwarmStatusTool().execute,
    "swarm_results": SwarmResultsTool().execute,
    "swarm_cancel": SwarmCancelTool().execute,
}
# Config/integration admin tools (manage_endpoints/mcp/webhooks/tokens/settings).
TOOL_HANDLERS.update(ADMIN_TOOL_HANDLERS)
# Desktop control (screenshot / windows / mouse / keyboard) — FAUSTUS.
TOOL_HANDLERS.update(DESKTOP_TOOL_HANDLERS)
# ADP-08/09 semantic desktop tools (snapshot/find/act by control identity).
TOOL_HANDLERS.update(DESKTOP_SEMANTIC_TOOL_HANDLERS)


# Lot I: instincts (src/agent_tools/instinct_tools.py, src/instincts.py).
# `do_manage_instincts` mirrors `do_manage_skills`'s call shape
# (`content, owner=None`), not the generic `(content, ctx)` shape every
# other TOOL_HANDLERS entry uses — this thin adapter bridges the two so the
# tool still dispatches through `src/tool_execution.py`'s existing generic
# `elif tool in dynamic_handlers` fallback with NO change to that
# (integrator-owned) file. See `<worktree>/I_wiring.md` for the two other
# integrator-file hooks this lot does need (agent_loop.py injection,
# chat_helpers.py post-turn extraction).
async def _manage_instincts_adapter(content, ctx):
    from src.agent_tools.instinct_tools import do_manage_instincts
    owner = ctx.get("owner") if isinstance(ctx, dict) else None
    return await do_manage_instincts(content, owner=owner)


TOOL_HANDLERS["manage_instincts"] = _manage_instincts_adapter

# Bug hunter: understand a module/function, generate edge-case pytest tests
# for it, run them isolated, triage bug-vs-wrong-test, structured report --
# src/agent_tools/bug_hunt_tools.py / src/bug_hunt.py.
from .bug_hunt_tools import BugHuntTool
TOOL_HANDLERS["bug_hunt"] = BugHuntTool().execute

# Lot D: fix memory -- read-only recall of past solved issues in this project.
from .fix_memory_tools import RecallFixesTool  # noqa: E402

TOOL_HANDLERS["recall_fixes"] = RecallFixesTool().execute

# Lot C: the model managing its own context in a long run -- intents the
# agent loop applies to the live messages (src/context_self_manage.py).
from .context_tools import (  # noqa: E402
    ContextDropTool, ContextNoteTool, ContextPinTool, ContextStatusTool,
)

TOOL_HANDLERS["context_status"] = ContextStatusTool().execute
TOOL_HANDLERS["context_pin"] = ContextPinTool().execute
TOOL_HANDLERS["context_unpin"] = ContextPinTool(unpin=True).execute
TOOL_HANDLERS["context_drop"] = ContextDropTool().execute
TOOL_HANDLERS["context_note"] = ContextNoteTool().execute
TOOL_HANDLERS["project_workspace"] = ProjectWorkspaceTool().execute

# Lot P: research podcast -- a saved Deep Research report as a two-voice
# podcast (background job). src/agent_tools/research_podcast_tools.py.
from .research_podcast_tools import ResearchPodcastTool  # noqa: E402

TOOL_HANDLERS["research_podcast"] = ResearchPodcastTool().execute
TOOL_HANDLERS["turn_review"] = TurnReviewTool().execute
TOOL_HANDLERS["model_hedge"] = ModelHedgeTool().execute
TOOL_HANDLERS["run_report"] = RunReportTool().execute
TOOL_HANDLERS["agent_message"] = AgentMessageTool().execute

# ---------------------------------------------------------------------------
# Constants (re-exported for backward compatibility — single source of truth
# is src.constants; always prefer importing from there for new code)
# ---------------------------------------------------------------------------
MAX_AGENT_ROUNDS = 50
SHELL_TIMEOUT = 60
PYTHON_TIMEOUT = 30

# Tool types that trigger execution
TOOL_TAGS = {"bash", "python", "powershell", "web_search", "web_fetch", "read_file", "inspect_media", "inspect_deliverable", "write_file", "edit_file",
             "plan_media_transform", "transform_media",
             # A document into the user's JSON Schema -- src/agent_tools/schema_extraction_tool.py.
             "extract_to_schema",
             # Local visual index of screenshots -- src/agent_tools/visual_index_tool.py.
             "visual_index_add", "visual_search", "view_tile", "visual_index_list", "visual_index_remove",
             "hoard_project_search", "hoard_project_recall",
             "apply_patch", "todowrite", "delegate_agents",
             "grep", "glob", "ls", "find_symbol", "callers", "tests_for", "rename_symbol",
             # Lote 54 — cableado de tools sobre librerías ya existentes:
             # EXEC-05/06 (src/tool_execution.py), DESK-01
             # (src/desktop_control_session.py), WEB-05/06
             # (src/browser_evidence.py / src/browser_extraction.py) y ART-04
             # (src/spreadsheet.py). Sin estas entradas, function_call_to_tool_block
             # (src/tool_schemas.py) rechaza la llamada nativa como "Unknown
             # function call" antes de llegar al TOOL_HANDLERS de arriba.
             "install_dependencies", "manage_scripts", "manage_desktop_control",
             "capture_evidence", "browser_extract", "manage_spreadsheet",
             "get_workspace", "manage_bg_jobs",
             "create_document", "update_document", "edit_document",
             "search_chats", "search_project_chats", "project_context",
             # Mutating half of the project's context links: attach/detach a
             # source. Separate tag from the read-only `project_context` so the
             # fence regex, dispatch and the non-admin blocklist all see it.
             "manage_project_context",
             "project_workspace",
             "project_objectives", "manage_teach_mode", "capability_health", "branch_futures",
             "memory_rules", "expert_review", "verify_claim", "review_candidature_mail", "whatsapp_read", "whatsapp_send", "whatsapp_react",
             "chat_with_model", "create_session", "list_sessions",
             "send_to_session",
             "pipeline",
             "manage_session", "manage_memory", "list_models",
             "ui_control", "generate_image", "ask_user", "update_plan",
             "lookup_tools",
             # A15 / A12: re-acquire what compaction or offload took out of context.
             "read_overflow", "read_artifact",
             # A12 follow-up: full-text search over offloaded tool results
             # (src/offload_search.py) instead of paging read_artifact blindly.
             "artifact_search",
             "manage_tasks", "api_call", "ask_teacher", "manage_skills",
             "suggest_document",
             "manage_endpoints", "manage_mcp", "manage_webhooks",
             "manage_tokens", "manage_documents", "manage_settings",
             "manage_notes", "manage_calendar",
             # Code Mode (T6, A10/A11): src/agent_tools/code_mode_tool.py.
             "run_code",
             "resolve_contact", "manage_contact",
             # Email tool names come from BUILTIN_EMAIL_TOOLS (unioned below)
             # so the fence regex, dispatch, and non-admin blocklist all cover
             # the same set.
             # Cookbook tools (LLM serving + downloads). Without these
             # entries, native function calls to e.g. list_served_models
             # are rejected as "Unknown function call" before reaching
             # the dispatcher — silent failure for the whole cookbook
             # surface.
             "download_model", "serve_model",
             "list_served_models", "stop_served_model",
             "list_downloads", "cancel_download",
             "search_hf_models", "list_cached_models",
             "list_serve_presets", "serve_preset", "adopt_served_model",
             "list_cookbook_servers",
             # Other tools the agent reaches for that were also missing.
             "edit_image", "image_job", "trigger_research", "manage_research",
             # Goal with completion by evidence (WP27, Creator):
             # src/agent_tools/goal_tools.py.
             "goal_define", "goal_status", "goal_evaluate", "goal_evidence",
             # P1: plan tracker (src/plan_tracker.py, src/agent_tools/plan_tools.py).
             "plan_status", "plan_task", "plan_done", "plan_skip", "plan_next",
             # Contract criteria (src/agent_tools/contract_tools.py).
             "criteria_check",
             # Generic loopback to any UI-button endpoint (cookbook,
             # gallery, email folders, etc.) — agent uses this when
             # there's no named tool wrapper for the action.
             "app_api",
             # Git tools (Lote 87, OBJ-4; git_merge/git_delete_branch Lote 89) —
             # src/agent_tools/git_tools.py.
             "git_init", "git_publish", "git_radar", "git_status", "git_log", "git_diff",
             "git_branch", "git_checkout", "git_commit",
             "git_merge", "git_delete_branch",
             "git_push", "git_pull", "git_fetch",
             "github_issue", "git_open_pr",
             "github_labels", "github_labels_sync", "github_notes", "github_release_check",
             # Project board tools (Lote 92, OBJ-6) -- src/agent_tools/board_tools.py.
             "board_list", "board_ready", "board_get",
             "board_create", "meeting_actions_to_board", "board_update", "board_comment",
             "board_link", "board_claim",
             # Versioned requirements tools (ADP-18/19/20) --
             # src/agent_tools/requirement_tools.py.
             "req_list", "req_get", "req_matrix",
             "req_propose", "req_link",
             # Project concepts -- src/agent_tools/project_concepts_tools.py.
             "concepts_understand", "concept_get", "concepts_roots",
             "concept_upsert", "concept_link", "concept_remove",
             # Design canvas (OBJ-30) -- src/agent_tools/design_canvas_tools.py.
             "design_canvas",
             # Recoverable omission (OBJ-29) -- src/agent_tools/context_recall_tools.py.
             "context_recall",
             # The second brain: vault notes + typed entities -- src/agent_tools/brain_tools.py.
             "brain",
             # The user's own applications -- src/agent_tools/plugin_tools.py.
             "plugins_list", "plugin_app",
             # Isolated, comparable alternatives (CMP-13, W2-G) --
             # src/agent_tools/alternatives_tools.py.
             "alt_start", "alt_compare", "alt_apply",
             # Reach (R1) -- src/agent_tools/reach_tools.py.
             "reach_read", "reach_search", "reach_doctor", "reach_extract", "reach_read_many", "reach_browser", "reach_crawl", "reach_recipe", "brain_graph", "graph_ask", "brain_canvas_export", "brain_canvas_import", "brain_base", "goldfish_review", "recipe_learn", "derivation_graph", "decision_map",
             # Code graph (R2, Reach wave) -- src/agent_tools/code_graph_tools.py.
             "code_graph_index", "code_graph_search", "code_graph_trace",
             "code_graph_changes", "code_graph_impact", "code_graph_architecture",
             "code_graph_snippet", "code_graph_cochanges", "code_graph_risk",
             "code_graph_communities", "code_graph_flows", "code_graph_drift",
             "code_graph_dossier", "code_graph_locate", "code_graph_context_pack",
             "code_graph_business_route", "code_graph_handoff", "code_floorplan",
             # Structural search/rewrite -- src/agent_tools/structural_search_tools.py.
             "structural_search", "structural_rewrite",
             # Doc-claim drift checker -- src/agent_tools/doc_claims_tool.py.
             "doc_claims_check",
             # Report-only Markdown linter -- src/agent_tools/doc_lint_tool.py.
             "doc_lint",
             # Query-aware page pruning -- src/agent_tools/prune_tools.py.
             "page_prune",
             # Typed 3D scenes rendered with Blender -- src/agent_tools/blender_scene_tool.py.
             "blender_scene",
             "unity",
             "godot",
             # Process handles and the sandbox probe -- src/agent_tools/process_tools.py,
             # src/agent_tools/sandbox_probe_tool.py.
             "process_start", "process_read", "process_write_stdin", "process_stop", "process_list",
             "sandbox_probe",
             # Review of a chat's recent turns -- src/agent_tools/turn_review_tool.py.
             "turn_review",
             # Hedged first token settings and races -- src/agent_tools/model_hedge_tool.py.
             "model_hedge",
             # Durable run records (effects, ledger, cost, steering, orphans) -- src/agent_tools/run_report_tool.py.
             "run_report",
             # Mailbox between agents (urgent wakes, hop and wake caps) -- src/agent_tools/agent_message_tool.py.
             "agent_message",
             # R3 (Reach wave): fan-out -- src/agent_tools/fanout_tools.py.
             "fanout_run", "fanout_status", "fanout_results", "fanout_apply",
             # PDF operations (R4, Reach wave) -- src/agent_tools/pdf_ops_tool.py.
             "pdf_ops",
             # Stored browser snapshot search/windows -- src/agent_tools/page_snapshot_tools.py.
             "page_find", "page_window",
             # Coverage-aware review score -- src/agent_tools/check_score_tool.py.
             "check_score",
             # Structural PDF navigation -- src/agent_tools/pdf_tree_tool.py.
             "pdf_outline", "pdf_read_section", "pdf_find_section",
             # Lot I: instincts -- src/agent_tools/instinct_tools.py.
             "manage_instincts",
             # Prior art (GIT-08): reuse/adapt/write, verified live against
             # GitHub -- src/agent_tools/prior_art_tools.py.
             "prior_art",
             # The project's own declared source, later history of a file --
             # src/agent_tools/origin_tools.py.
             "project_origin",
             # Uncertainty sensor -- src/agent_tools/uncertainty_tool.py.
             "uncertainty_next_observation",
             # Delivery package -- src/agent_tools/delivery_tool.py.
             "delivery_package", "scope_compare", "commission_office", "review_desk",
             # App Dock -- src/agent_tools/app_dock_tools.py.
             "app_open",
             "app_view",
             "app_act",
             # Annotations and guided review -- src/agent_tools/annotation_tools.py.
             "annotate_open", "annotations_list", "review_open", "review_guide",
             # Modern web guidance -- src/agent_tools/web_guidance_tools.py.
             "web_guidance",
             "pizarra_create",
             "pizarra_read",
             "pizarra_edit",
             "pizarra_arrange",
             "sheet_create",
             "sheet_read",
             "sheet_write",
             "sheet_query",
             # User panels -- src/agent_tools/panel_tools.py; Loop Cards -- src/agent_tools/loop_card_tools.py.
             "panel_create",
             "panel_update",
             "panel_get",
             "panel_list",
             "panel_delete",
             "panel_check",
             "panel_versions",
             "panel_restore",
             "panel_db_query",
             "panel_db_exec",
             "panel_action_set",
             "panel_action_list",
             "panel_action_run",
             "panel_from_template",
             "panel_sources",
             # Mini apps -- src/agent_tools/miniapp_tools.py.
             "miniapp_make",
             "miniapp_change",
             "miniapp_list",
             "miniapp_data",
             "miniapp_keep",
             "loop_card_create",
             "loop_card_check",
             "loop_card_list",
             "loop_card_get",
             "loop_card_delete",
             # Loop Card plan, arms, improvement loop, prompt mirror -- src/agent_tools/loop_lab_tools.py.
             "loop_card_plan", "loop_arms", "loop_improve", "prompt_mirror",
             # Targeted image inspection -- src/agent_tools/image_inspect_tool.py.
             "inspect_image",
             "inspect_text",
             # Autonomous bug hunter -- src/agent_tools/bug_hunt_tools.py.
             "bug_hunt",
             # CI failure analyzer -- src/agent_tools/ci_tools.py.
             "ci_failures",
             # Fix memory recall -- src/agent_tools/fix_memory_tools.py.
             "recall_fixes",
             # Night shift -- src/agent_tools/night_shift_tools.py.
             "night_shift", "night_shift_queue", "night_shift_pick", "night_shift_plan", "night_shift_deliveries", "night_shift_decide",
             # Git history for a file/symbol -- src/code_history.py.
             "code_history",
             # Context self-management -- src/agent_tools/context_tools.py.
             "context_status", "context_pin", "context_unpin",
             "context_drop", "context_note",
             # Swarm map -- src/agent_tools/swarm_tools.py.
             "swarm_map", "swarm_status", "swarm_results", "swarm_cancel",
             # Research podcast -- src/agent_tools/research_podcast_tools.py.
             "research_podcast"} | BUILTIN_EMAIL_TOOLS | DESKTOP_TOOLS | SEMANTIC_TOOLS

ToolBlock = namedtuple("ToolBlock", ["tool_type", "content"])

TOOL_TAGS |= set(_COORDINATION_TOOLS)
TOOL_HANDLERS.update({name: CoordinationTool(name).execute for name in _COORDINATION_TOOLS})

# The Agora through the hub's link, so it is also there when Faustus runs away from the hub's PC --
# src/agent_tools/agora_tool.py.
from .agora_tool import AgoraTool  # noqa: E402

TOOL_TAGS |= {"agora_read", "agora_write"}
TOOL_HANDLERS["agora_read"] = AgoraTool(write=False).execute
TOOL_HANDLERS["agora_write"] = AgoraTool(write=True).execute

# The family's central memory as a source the agent searches and cites, in the chat's own scope --
# src/agent_tools/family_memory_tools.py, src/family_memory.py.
from .family_memory_tools import FamilyMemorySearchTool  # noqa: E402

TOOL_TAGS |= {"family_memory_search"}
TOOL_HANDLERS["family_memory_search"] = FamilyMemorySearchTool().execute

# What in the learned memory deserves a second look (claims without backing, contradictions) --
# src/agent_tools/memory_review_tools.py, src/memory_review.py.
from .memory_review_tools import MemoryReviewTool  # noqa: E402

TOOL_TAGS |= {"memory_review"}
TOOL_HANDLERS["memory_review"] = MemoryReviewTool().execute

# A multi-step request kept as a resumable sequence of expected results --
# src/agent_tools/assignment_tools.py, src/assignments.py.
from .assignment_tools import AssignmentTool  # noqa: E402

TOOL_TAGS |= {"assignment"}
TOOL_HANDLERS["assignment"] = AssignmentTool().execute

# What was solved three times the same way, kept as a program that runs without a model -- src/procedures.
from .procedure_tools import handlers as _procedure_handlers  # noqa: E402

TOOL_HANDLERS.update(_procedure_handlers())
TOOL_TAGS |= set(_procedure_handlers())

# A task the person shows once, turned into a procedure -- src/teach_mode/lessons.py.
from .teach_tools import TeachTaskTool  # noqa: E402

TOOL_TAGS |= {"teach_task"}
TOOL_HANDLERS["teach_task"] = TeachTaskTool().execute

# ---------------------------------------------------------------------------
# Re-exports from sub-modules
# ---------------------------------------------------------------------------

# Document functions
from .document_tools import (
    set_active_document, 
    set_active_model
)

# Parsing, schemas, execution and implementations are re-exported LAZILY
# (PEP 562). Each of those modules imports `ToolBlock` / `TOOL_TAGS` from this
# package, so re-exporting them eagerly here closed an import cycle: the tool
# stack could only be imported through `src.agent_tools` first. Entered from
# anywhere else -- `src.tool_schemas`, `src.tool_policy`, `src.tool_serve`,
# `src.tool_discovery` -- it raised ImportError on a partially initialised
# module. In the app that never showed, because the package is imported at
# startup; in the suite it made tests pass or fail by which test ran first,
# and `tool_serve.schema_for` swallowed it and served tools with no schema.
_LAZY_EXPORTS = {
    # Parsing
    "parse_tool_blocks": "src.tool_parsing",
    "strip_tool_blocks": "src.tool_parsing",
    "_TOOL_NAME_MAP": "src.tool_parsing",
    "_TOOL_BLOCK_RE": "src.tool_parsing",
    "_TOOL_CALL_RE": "src.tool_parsing",
    "_XML_TOOL_CALL_RE": "src.tool_parsing",
    "_XML_INVOKE_RE": "src.tool_parsing",
    "_XML_PARAM_RE": "src.tool_parsing",
    # Schemas
    "FUNCTION_TOOL_SCHEMAS": "src.tool_schemas",
    "function_call_to_tool_block": "src.tool_schemas",
    # Execution
    "execute_tool_block": "src.tool_execution",
    "format_tool_result": "src.tool_execution",
    # Implementations
    "do_search_chats": "src.tool_implementations",
    "do_manage_skills": "src.tool_implementations",
    "do_manage_tasks": "src.tool_implementations",
    "do_api_call": "src.tool_implementations",
    # Lot I: instincts -- lives in its own module (see the note above
    # TOOL_HANDLERS["manage_instincts"]), not src.tool_implementations.
    "do_manage_instincts": "src.agent_tools.instinct_tools",
}


def __getattr__(name):
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_LAZY_EXPORTS))

