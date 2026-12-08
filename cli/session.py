"""Supervisor 對話回合執行：串流顯示、人工審核中斷處理、未完成審核自動詢問續跑"""
import json
import logging
from typing import Any, Optional, Sequence

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Prompt

import config
from cli.render import console, msg_text, msg_thoughts, print_progress, print_thoughts, print_tool_result
from cli.review import handle_review
from core.persistence import get_app_store
from core.privacy import bind_thread_mask_terms, get_privacy_masker

logger = logging.getLogger(__name__)

RECURSION_LIMIT = 60


def _run_config(thread_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": RECURSION_LIMIT}


def _render_update(update: dict[str, Any], final_text: str) -> str:
    masker = get_privacy_masker()
    for node_output in update.values():
        if not isinstance(node_output, dict):
            continue
        for msg in node_output.get("messages", []) or []:
            if isinstance(msg, AIMessage):
                if config.SHOW_AGENT_THOUGHTS:
                    thoughts = msg_thoughts(msg)
                    if thoughts:
                        print_thoughts(thoughts)
                text = msg_text(msg).strip()
                if text and msg.tool_calls and config.SHOW_AGENT_THOUGHTS:
                    console.print(f"[yellow]💭 {escape(masker.unmask_text(text))}[/yellow]", highlight=False)
                for tc in msg.tool_calls or []:
                    args = masker.unmask_text(json.dumps(tc.get("args", {}), ensure_ascii=False))
                    console.print(f"[cyan]🔧 {tc.get('name')}[/cyan] [dim]{escape(args[:200])}[/dim]", highlight=False)
                if text and not msg.tool_calls:
                    final_text = text
            elif isinstance(msg, ToolMessage):
                print_tool_result(msg)
    return final_text


def _stream(agent, payload: Any, run_config: dict[str, Any]) -> str:
    final_text = ""
    for ns, mode, chunk in agent.stream(
        payload, config=run_config, stream_mode=["updates", "custom"], subgraphs=True
    ):
        if mode == "custom":
            if config.SHOW_AGENT_THOUGHTS:
                print_progress(chunk)
        elif mode == "updates" and not ns and isinstance(chunk, dict):
            # 只呈現 Supervisor 本身的訊息；子圖內部訊息會由工具整理後回傳
            final_text = _render_update(chunk, final_text)
    return final_text


def _collect_decisions(interrupts) -> Command:
    # 一律以 interrupt id 對應恢復值：若子圖改走其他路徑 (例如密碼遺失需重新產生) 而發出新的中斷，
    # 舊的審核結果不會被誤套用到新的中斷上
    return Command(resume={itr.id: handle_review(itr.value) for itr in interrupts})


def _skip_decisions(interrupts, reason: str = "使用者放棄未完成的審核") -> Command:
    skip_val = {"action": "skip", "edits": {}, "feedback": reason}
    return Command(resume={itr.id: skip_val for itr in interrupts})


def _cancel_pending_interrupts(agent, run_config: dict[str, Any], pending) -> None:
    while pending:
        _stream(agent, _skip_decisions(pending), run_config)
        pending = list(agent.get_state(run_config).interrupts or ())
    console.print("[dim]已取消上次未完成的審核。[/dim]")


def resolve_dangling_interrupts(agent, thread_id: str) -> Optional[str]:
    """
    若指定對話 Session 仍有上次按 Ctrl+C 中斷而未完成的審核 (state.interrupts)，
    自動詢問使用者是否繼續審核：
    - 選 y：繼續完成該審核並回傳 Supervisor 的回覆文字
    - 選 n：自動以 skip 取消該工具呼叫 (補齊 ToolMessage)，避免後續傳入 HumanMessage 時報錯
    """
    run_config = _run_config(thread_id)
    pending = list(agent.get_state(run_config).interrupts or ())
    if not pending:
        return None

    ans = Prompt.ask(
        "⏸️ 偵測到上一次有未完成的審核，是否繼續審核？",
        choices=["y", "n", "Y", "N"],
        default="y",
    ).lower()
    if ans == "y":
        return run_turn(agent, thread_id, user_text=None)

    _cancel_pending_interrupts(agent, run_config, pending)
    return None


def check_startup_interrupted_session(agent) -> Optional[str]:
    """CLI 啟動時檢查是否有上次未完成審核的前景對話 Session，若有則詢問是否續跑"""
    for s in get_app_store().list_sessions(limit=20):
        if s.get("kind") not in ("chat", "ticket"):
            continue
        tid = s["thread_id"]
        run_config = _run_config(tid)
        try:
            state = agent.get_state(run_config)
        except Exception:
            continue
        pending = list(state.interrupts or ())
        if not pending:
            continue
        title = escape((s.get("title") or tid)[:60])
        ans = Prompt.ask(
            f"⏸️ 偵測到上次對話「{title}」({tid}) 有未完成的審核，是否繼續？",
            choices=["y", "n", "Y", "N"],
            default="y",
        ).lower()
        if ans == "y":
            run_turn(agent, tid, user_text=None)
            return tid
        _cancel_pending_interrupts(agent, run_config, pending)
        break
    return None


def confirm_and_mask_input(
    user_text: str,
    thread_terms: Sequence[str] = (),
) -> Optional[tuple[str, list[str]]]:
    """
    若偵測到內網 IP、已知人名或行內 `@詞@` 標記，於終端機顯示遮罩預覽供使用者確認或微調；
    未偵測到任何敏感項目時直接放行，不打擾日常對話。
    回傳 (送往 LLM 的文字, 本次新增需記住的詞彙)；使用者取消時回傳 None。
    """
    masker = get_privacy_masker()
    if not masker.enabled:
        return user_text, []

    candidates = masker.detect_candidates(user_text, extra_names=thread_terms)
    if not candidates:
        return user_text, []

    disabled: set[int] = set()
    extra_terms: list[str] = []
    kind_labels = {"ip": "IP", "name": "人名", "inline": "自訂"}

    while True:
        lines: list[str] = []
        for idx, c in enumerate(candidates, 1):
            label = kind_labels.get(c.kind, c.kind)
            if idx in disabled:
                lines.append(f"[dim strikethrough]{idx}. [{label}] {escape(c.original)} → {escape(c.masked)}[/dim strikethrough] [yellow](已取消)[/yellow]")
            else:
                lines.append(f"[cyan]{idx}.[/cyan] [{label}] {escape(c.original)} → [green]{escape(c.masked)}[/green]")
        for term in extra_terms:
            lines.append(f"[cyan]+[/cyan] [補遮] {escape(term)} → [green]{escape(masker.mask_name(term))}[/green]")
        console.print(Panel("\n".join(lines), title="🔒 送往雲端前將假名化以下內容", border_style="yellow"))

        ans = Prompt.ask(
            "[bold cyan]確認送出[/bold cyan] [dim](Enter=送出 / -編號=取消該項 / +詞彙=補遮 / c=取消)[/dim]",
            default="",
        ).strip()
        if ans == "" or ans.lower() in ("y", "yes"):
            selected = [c for idx, c in enumerate(candidates, 1) if idx not in disabled]
            new_terms = list(extra_terms) + [
                c.original[1:-1].strip() for c in selected if c.kind == "inline" and len(c.original) > 2
            ]
            masked = masker.apply_selected_masks(user_text, selected, extra_terms=extra_terms)
            return masked, new_terms
        if ans.lower() in ("c", "cancel", "q"):
            return None
        if ans.startswith("-") and ans[1:].strip().isdigit():
            idx = int(ans[1:].strip())
            if 1 <= idx <= len(candidates):
                if idx in disabled:
                    disabled.remove(idx)
                else:
                    disabled.add(idx)
            else:
                console.print(f"[yellow]找不到編號 {idx}[/yellow]")
        elif ans.startswith("+") and ans[1:].strip():
            term = ans[1:].strip()
            if term not in extra_terms:
                extra_terms.append(term)
        else:
            console.print("[yellow]無效指令，請輸入 Enter、-編號、+詞彙 或 c。[/yellow]")


def run_turn(agent, thread_id: str, user_text: Optional[str] = None, kind: str = "chat") -> str:
    """
    執行一輪對話 (user_text 為 None 時代表繼續先前暫停的流程)。
    遇到子圖人工審核中斷時，顯示審核畫面並以 Command(resume=...) 恢復，直到該輪結束。
    """
    run_config = _run_config(thread_id)
    store = get_app_store()
    masker = get_privacy_masker()
    final_text = ""

    try:
        pending = list(agent.get_state(run_config).interrupts or ())
        thread_terms = store.get_mask_terms(thread_id)

        if user_text is not None:
            if pending:
                # 同一對話上一輪在審核中被 Ctrl+C 中斷：先詢問要繼續審核或放棄結案
                resolve_dangling_interrupts(agent, thread_id)
            confirmed = confirm_and_mask_input(user_text, thread_terms)
            if confirmed is None:
                console.print("[yellow]已取消送出。[/yellow]")
                return ""
            masked_input, new_terms = confirmed
            if new_terms:
                store.add_mask_terms(thread_id, new_terms)
                thread_terms = store.get_mask_terms(thread_id)
            store.touch_session(thread_id, user_text, kind)
            payload: Any = {"messages": [HumanMessage(content=masked_input)]}
        else:
            payload = _collect_decisions(pending) if pending else None

        with bind_thread_mask_terms(thread_terms, thread_id=thread_id):
            while True:
                final_text = _stream(agent, payload, run_config) or final_text
                pending = list(agent.get_state(run_config).interrupts or ())
                if not pending:
                    break
                payload = _collect_decisions(pending)
        store.touch_session(thread_id, user_text or "", kind)
    except KeyboardInterrupt:
        console.print("\n[yellow]已中斷本輪執行；下次輸入時將自動詢問是否繼續未完成的審核。[/yellow]")
        return masker.unmask_text(final_text)
    except Exception as e:
        logger.exception("Supervisor 執行錯誤 (thread=%s)", thread_id)
        console.print(f"[bold red]Supervisor 執行發生錯誤: {type(e).__name__}: {escape(str(e))}[/bold red]")
        return masker.unmask_text(final_text)

    display_text = masker.unmask_text(final_text)
    if display_text:
        console.print(Panel(Markdown(display_text), title="🤖 Supervisor", border_style="green"))
    return display_text
