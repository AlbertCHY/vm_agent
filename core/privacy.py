"""本機資料假名化層 (Pseudonymization)：進出雲端 Gemini 前的固定可逆轉換

設計原則：
1. 無狀態固定雙射：不依賴外部對照表，LangGraph Checkpoint 跨重啟續跑仍可正確還原。
2. IPv4：將設定的內網 CIDR (PRIVACY_MASK_IP_CIDRS) 映至不重疊的保留段 240.0..254.255，
   第 3 段固定置換、第 4 段保持不變 (保留 /24~/30 子網結構與閘道推理)；不觸碰 127.x、0.0.0.0、255.x 與公網 IP。
3. 人名 / 工號：以 `‹...›` 包覆，使用標準 Big5 Level-1 常用繁體字與英數字各自獨立雙射，
   還原時同時支援無定界符反查與異常殘留標記 (`⚠`)。
   取捨說明：自由文字 (對話訊息與工具文字輸出) 的自動偵測僅比對 ≥3 字已知人名 (避免 2 字常見詞誤遮)，
   2 字人名則於結構化 JSON 負責人欄位、輸入預覽確認與明確標記的對話詞表處理。
4. 集中邊界：供 `clients/llm.py`、`supervisor/agent.py` 通用 Tool Wrapper 與 `cli/session.py` 共用。
"""
from __future__ import annotations

import difflib
import functools
import hashlib
import ipaddress
import json
import random
import re
import sqlite3
import string
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional, Sequence

from langchain_core.tools import BaseTool

import config

_DELIM_L = "‹"
_DELIM_R = "›"
_SAFE_NAME_SEP_RE = re.compile(r"(\s*[/,、;]\s*)")
_DELIM_SPAN_RE = re.compile(r"‹([^‹›\n]+)›")
_INLINE_MARK_RE = re.compile(r"(?<![\w.])@([^@\n]{2,40})@(?![\w.])")
_IPV4_RE = re.compile(
    r"(?<![\dA-Za-z._-])((?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
    r"(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3})(?![\d.])"
)
_SPEC_OWNER_LINE_RE = re.compile(
    r"^(\s*-\s*[^:\n]*\[(?:APOwner|OSOwner|DBOwner)\]\s*:\s*)(.+?)(\s*(?:（審核修改）)?\s*)$",
    re.MULTILINE,
)

_NAME_JSON_KEYS = frozenset({
    "ap_owner",
    "os_owner",
    "db_owner",
    "APOwner",
    "OSOwner",
    "DBOwner",
    "applicant",
    "created_by",
    "owned_by",
})
_OMIT_DESC_TOOLS = frozenset({"query_vm_by_ip", "query_vm_detail", "search_vm_inventory"})
_IP_ONLY_TEXT_TOOLS = frozenset({
    "diagnose_vm_system_health",
    "diagnose_vm_auth_issue",
    "diagnose_vm_file_transfer",
    "diagnose_vm_gui_issue",
    "diagnose_vm_network",
    "inspect_vm_detail",
})
_UNMASK_OWNER_ARGS = frozenset({"owner", "ap_owner", "os_owner", "db_owner"})

_THREAD_MASK_TERMS: ContextVar[tuple[str, ...]] = ContextVar("aria_thread_mask_terms", default=())
_ACTIVE_THREAD_ID: ContextVar[Optional[str]] = ContextVar("aria_active_thread_id", default=None)


@contextmanager
def bind_thread_mask_terms(terms: Iterable[str], thread_id: Optional[str] = None) -> Iterator[None]:
    """將目前對話 Thread 額外標記的敏感詞彙 (與 thread_id) 綁定至執行上下文"""
    cleaned = tuple(dict.fromkeys(str(t).strip() for t in terms if t and str(t).strip()))
    token_terms = _THREAD_MASK_TERMS.set(cleaned)
    token_tid = _ACTIVE_THREAD_ID.set(thread_id) if thread_id is not None else None
    try:
        yield
    finally:
        _THREAD_MASK_TERMS.reset(token_terms)
        if token_tid is not None:
            _ACTIVE_THREAD_ID.reset(token_tid)


def remember_thread_mask_terms(terms: Iterable[str]) -> None:
    """將本次新增偵測到的詞彙 (例如工單人名) 納入目前對話詞表並持久化"""
    cleaned = [str(t).strip() for t in terms if t and len(str(t).strip()) >= 2]
    if not cleaned:
        return
    merged = tuple(dict.fromkeys((*_THREAD_MASK_TERMS.get(), *cleaned)))
    _THREAD_MASK_TERMS.set(merged)
    tid = _ACTIVE_THREAD_ID.get()
    if tid:
        from core.persistence import get_app_store
        get_app_store().add_mask_terms(tid, cleaned)


def current_thread_mask_terms() -> tuple[str, ...]:
    return _THREAD_MASK_TERMS.get()


def _char_diffs(before: str, after: str) -> list[tuple[str, str]]:
    """從單行文字擷取有差異的片段，並合併相距 ≤3 字元的小間隙 (避免 IP 各段被 '.' 拆散)"""
    opcodes = difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
    spans: list[tuple[int, int, int, int]] = []
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            continue
        if spans and (i1 - spans[-1][1]) <= 3 and (j1 - spans[-1][3]) <= 3:
            pi1, _, pj1, _ = spans[-1]
            spans[-1] = (pi1, i2, pj1, j2)
        else:
            spans.append((i1, i2, j1, j2))
    return [(before[i1:i2], after[j1:j2]) for i1, i2, j1, j2 in spans]


def _diff_snippets(before: str, after: str, max_items: int = 8) -> str:
    pairs: list[tuple[str, str]] = []
    if "\n" in before or "\n" in after:
        b_lines = before.splitlines()
        a_lines = after.splitlines()
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, b_lines, a_lines, autojunk=False).get_opcodes():
            if tag == "equal":
                continue
            if tag == "replace" and (i2 - i1) == (j2 - j1):
                for bl, al in zip(b_lines[i1:i2], a_lines[j1:j2]):
                    pairs.extend(_char_diffs(bl, al))
            else:
                pairs.append((" ".join(b_lines[i1:i2]), " ".join(a_lines[j1:j2])))
    else:
        pairs.extend(_char_diffs(before, after))

    formatted: list[str] = []
    for b_seg, a_seg in pairs[:max_items]:
        b_txt = " ".join(b_seg.split())[:60] or "(無)"
        a_txt = " ".join(a_seg.split())[:60] or "(已移除)"
        formatted.append(f"{b_txt} → {a_txt}")
    if len(pairs) > max_items:
        formatted.append(f"…(+{len(pairs) - max_items})")
    return " | ".join(formatted)


def _trace(tag: str, before: str, after: str) -> None:
    if not config.PRIVACY_MASK_TRACE or before == after:
        return
    from rich.markup import escape
    from cli.render import console

    diff_text = _diff_snippets(str(before), str(after))
    if diff_text:
        console.print(f"[dim magenta]🔒 [{tag}] {escape(diff_text)}[/dim magenta]", highlight=False)


@dataclass(frozen=True)
class MaskCandidate:
    """輸入偵測階段找到的敏感片段"""
    kind: str       # "ip" | "name" | "inline"
    original: str
    masked: str
    start: int
    end: int


@lru_cache(maxsize=1)
def _big5_level1_chars() -> tuple[str, ...]:
    """Big5 常用字表 (0xA440..0xC67E 範圍內的所有標準繁體中文字)"""
    chars: list[str] = []
    seen: set[str] = set()
    for hi in range(0xA4, 0xC7):
        low_ranges = (range(0x40, 0x7F),) if hi == 0xC6 else (range(0x40, 0x7F), range(0xA1, 0xFF))
        for lr in low_ranges:
            for lo in lr:
                try:
                    ch = bytes((hi, lo)).decode("big5")
                except UnicodeDecodeError:
                    continue
                if len(ch) == 1 and "\u4e00" <= ch <= "\u9fff" and ch not in seen:
                    seen.add(ch)
                    chars.append(ch)
    return tuple(chars)


@lru_cache(maxsize=1)
def _fallback_cjk_chars() -> tuple[str, ...]:
    """不在 Big5 常用字表內的其餘 CJK 漢字 (與常用字表完全互斥，確保可逆)"""
    level1 = set(_big5_level1_chars())
    return tuple(chr(cp) for cp in range(0x4E00, 0xA000) if chr(cp) not in level1)


def _make_bijection(alphabet: Sequence[Any], secret: str, salt: str) -> tuple[dict[Any, Any], dict[Any, Any]]:
    seed = hashlib.sha256(f"{secret}:{salt}".encode("utf-8")).digest()
    shuffled = list(alphabet)
    random.Random(seed).shuffle(shuffled)
    enc = dict(zip(alphabet, shuffled))
    dec = dict(zip(shuffled, alphabet))
    return enc, dec


_KNOWN_NAMES_CACHE: dict[str, tuple[int, tuple[str, ...]]] = {}


def _load_known_names_from_db(db_path: Path) -> tuple[str, ...]:
    """從本機 inventory.sqlite 讀取已知負責人與建立者清單 (依檔案 mtime_ns 快取)"""
    if not db_path.is_file():
        return ()
    try:
        mtime = db_path.stat().st_mtime_ns
    except OSError:
        return ()

    key = str(db_path)
    cached = _KNOWN_NAMES_CACHE.get(key)
    if cached and cached[0] == mtime:
        return cached[1]

    names: set[str] = set()
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            for col in ("ap_owner", "os_owner", "db_owner", "created_by", "owned_by"):
                rows = conn.execute(
                    f"SELECT DISTINCT {col} FROM vms WHERE length(TRIM({col})) > 0"
                ).fetchall()
                for (raw,) in rows:
                    for part in _SAFE_NAME_SEP_RE.split(str(raw)):
                        tok = part.strip()
                        if not tok or _SAFE_NAME_SEP_RE.fullmatch(tok) or tok in ("(未填寫)", "N/A", "n/a", "無"):
                            continue
                        names.add(tok)
        finally:
            conn.close()
    except sqlite3.Error:
        return ()

    ordered = tuple(sorted(names, key=lambda x: (-len(x), x)))
    _KNOWN_NAMES_CACHE[key] = (mtime, ordered)
    return ordered


class PrivacyMasker:
    """無狀態固定可逆資料假名化引擎"""

    def __init__(
        self,
        enabled: bool,
        secret: str,
        ip_cidrs: Sequence[str] = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"),
        inventory_db_path: Optional[Path] = None,
    ):
        self.enabled = bool(enabled)
        self.secret = (secret or "").strip()
        self.inventory_db_path = inventory_db_path
        self._networks: list[ipaddress.IPv4Network] = []
        self._ab_enc: dict[tuple[int, int], tuple[int, int]] = {}
        self._ab_dec: dict[tuple[int, int], tuple[int, int]] = {}
        self._c_enc: dict[int, int] = {}
        self._c_dec: dict[int, int] = {}
        self._char_enc: dict[str, str] = {}
        self._char_dec: dict[str, str] = {}
        self._forward_regex_cache: dict[tuple[tuple[str, ...], tuple[str, ...], int], Optional[re.Pattern[str]]] = {}
        self._reverse_cache: dict[
            tuple[tuple[str, ...], tuple[str, ...]],
            tuple[dict[str, str], Optional[re.Pattern[str]]],
        ] = {}

        if not self.enabled:
            return
        if not self.secret:
            raise ValueError("PRIVACY_MASK_ENABLED=true 時必須設定非空的 PRIVACY_MASK_SECRET")

        reserved_240 = ipaddress.IPv4Network("240.0.0.0/4")
        src_ab_set: set[tuple[int, int]] = set()
        for raw_cidr in ip_cidrs:
            net = ipaddress.IPv4Network(str(raw_cidr).strip(), strict=False)
            if net.overlaps(reserved_240):
                raise ValueError(f"PRIVACY_MASK_IP_CIDRS 不可與目標保留段 240.0.0.0/4 重疊：{raw_cidr}")
            self._networks.append(net)
            if net.prefixlen <= 16:
                first_ab = int(net.network_address) >> 16
                count = 1 << (16 - net.prefixlen)
                for offset in range(count):
                    val = first_ab + offset
                    src_ab_set.add(((val >> 8) & 0xFF, val & 0xFF))
            else:
                addr_int = int(net.network_address)
                src_ab_set.add(((addr_int >> 24) & 0xFF, (addr_int >> 16) & 0xFF))

        target_ab_pool = [(a, b) for a in range(240, 255) for b in range(256)]
        src_ab = sorted(src_ab_set)
        if len(src_ab) > len(target_ab_pool):
            raise ValueError("PRIVACY_MASK_IP_CIDRS 涵蓋過多 /16 網段，超過 240.0.0.0/4 映射容量")

        seed_ab = hashlib.sha256(f"{self.secret}:ip_ab".encode("utf-8")).digest()
        shuffled_targets = list(target_ab_pool)
        random.Random(seed_ab).shuffle(shuffled_targets)
        for s_ab, t_ab in zip(src_ab, shuffled_targets):
            self._ab_enc[s_ab] = t_ab
            self._ab_dec[t_ab] = s_ab

        self._c_enc, self._c_dec = _make_bijection(list(range(256)), self.secret, "ip_c")

        for salt, alphabet in (
            ("big5_l1", _big5_level1_chars()),
            ("cjk_fb", _fallback_cjk_chars()),
            ("ascii_lower", tuple(string.ascii_lowercase)),
            ("ascii_upper", tuple(string.ascii_uppercase)),
            ("ascii_digits", tuple(string.digits)),
        ):
            enc, dec = _make_bijection(alphabet, self.secret, salt)
            self._char_enc.update(enc)
            self._char_dec.update(dec)

    # ────────────────────────────── IPv4 轉換 ──────────────────────────────

    def is_allowed_private_ip(self, ip: str) -> bool:
        try:
            addr = ipaddress.IPv4Address(str(ip).strip())
        except ValueError:
            return False
        return any(addr in net for net in self._networks)

    def is_masked_ip(self, ip: str) -> bool:
        if not self.enabled:
            return False
        try:
            addr = ipaddress.IPv4Address(str(ip).strip())
        except ValueError:
            return False
        ab = (addr.packed[0], addr.packed[1])
        src_ab = self._ab_dec.get(ab)
        if src_ab is None:
            return False
        orig_c = self._c_dec[addr.packed[2]]
        orig_addr = ipaddress.IPv4Address(bytes((src_ab[0], src_ab[1], orig_c, addr.packed[3])))
        return any(orig_addr in net for net in self._networks)

    def mask_ip(self, ip: str) -> str:
        raw = str(ip or "").strip()
        if not self.enabled or not raw:
            return ip
        try:
            addr = ipaddress.IPv4Address(raw)
        except ValueError:
            return ip
        if not any(addr in net for net in self._networks):
            return ip
        a, b, c, d = addr.packed
        ta, tb = self._ab_enc[(a, b)]
        tc = self._c_enc[c]
        return f"{ta}.{tb}.{tc}.{d}"

    def unmask_ip(self, ip: str) -> str:
        raw = str(ip or "").strip()
        if not self.enabled or not raw:
            return ip
        try:
            addr = ipaddress.IPv4Address(raw)
        except ValueError:
            return ip
        a, b, c, d = addr.packed
        src_ab = self._ab_dec.get((a, b))
        if src_ab is None:
            return ip
        oc = self._c_dec[c]
        orig = ipaddress.IPv4Address(bytes((src_ab[0], src_ab[1], oc, d)))
        if not any(orig in net for net in self._networks):
            return ip
        return str(orig)

    def mask_ips_in_text(self, text: str) -> str:
        if not self.enabled or not text:
            return text
        return _IPV4_RE.sub(lambda m: self.mask_ip(m.group(1)), text)

    def unmask_ips_in_text(self, text: str) -> str:
        if not self.enabled or not text:
            return text
        return _IPV4_RE.sub(lambda m: self.unmask_ip(m.group(1)), text)

    # ────────────────────────────── 人名 / 工號 ──────────────────────────────

    def mask_name_bare(self, val: str) -> str:
        if not self.enabled or not val:
            return val
        return "".join(self._char_enc.get(ch, ch) for ch in val)

    def _unmask_chars(self, val: str) -> str:
        if not self.enabled or not val:
            return val
        return "".join(self._char_dec.get(ch, ch) for ch in val)

    def mask_name(self, val: str) -> str:
        if not self.enabled or val is None:
            return val
        raw = str(val).strip()
        if not raw or raw in ("(未填寫)", "N/A", "n/a", "無"):
            return val
        parts = _SAFE_NAME_SEP_RE.split(raw)
        out: list[str] = []
        for part in parts:
            if not part or _SAFE_NAME_SEP_RE.fullmatch(part):
                out.append(part)
                continue
            tok = part.strip()
            if tok.startswith(_DELIM_L) and tok.endswith(_DELIM_R):
                out.append(part)
            else:
                out.append(f"{_DELIM_L}{self.mask_name_bare(tok)}{_DELIM_R}")
        return "".join(out)

    def unmask_name_value(self, val: str, extra_names: Iterable[str] = ()) -> str:
        """還原 owner / ap_owner / os_owner / db_owner 參數：有 ‹› 才整段逆轉，無定界符僅還原已知假名"""
        if not self.enabled or val is None:
            return val
        raw = str(val).strip()
        if not raw:
            return val
        reverse_map, _ = self._bare_reverse_lookup(extra_names=extra_names)
        parts = _SAFE_NAME_SEP_RE.split(raw)
        out: list[str] = []
        for part in parts:
            if not part or _SAFE_NAME_SEP_RE.fullmatch(part):
                out.append(part)
                continue
            tok = part.strip()
            if tok.startswith(_DELIM_L) and tok.endswith(_DELIM_R):
                out.append(self._unmask_chars(tok[1:-1]))
            elif tok in reverse_map:
                out.append(reverse_map[tok])
            else:
                out.append(tok)
        return "".join(out)

    def known_names(self) -> tuple[str, ...]:
        db = self.inventory_db_path if self.inventory_db_path is not None else config.INVENTORY_DB_PATH
        return _load_known_names_from_db(db)

    def _normalized_extra(self, extra_names: Iterable[str]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(
            s for t in (*current_thread_mask_terms(), *extra_names)
            if (s := str(t or "").strip()) and len(s) >= 2
        ))

    def _compiled_forward_regex(
        self,
        extra_names: Iterable[str] = (),
        *,
        min_auto_len: int = 3,
    ) -> Optional[re.Pattern[str]]:
        known = self.known_names()
        extra = self._normalized_extra(extra_names)
        key = (known, extra, min_auto_len)
        if key in self._forward_regex_cache:
            return self._forward_regex_cache[key]
        terms = set(extra)
        for t in known:
            if len(t) >= min_auto_len:
                terms.add(t)
        ordered = sorted(terms, key=lambda x: (-len(x), x))
        pat = re.compile("|".join(re.escape(t) for t in ordered)) if ordered else None
        if len(self._forward_regex_cache) >= 64:
            self._forward_regex_cache.clear()
        self._forward_regex_cache[key] = pat
        return pat

    def _bare_reverse_lookup(
        self,
        extra_names: Iterable[str] = (),
    ) -> tuple[dict[str, str], Optional[re.Pattern[str]]]:
        known = self.known_names()
        extra = self._normalized_extra(extra_names)
        key = (known, extra)
        if key in self._reverse_cache:
            return self._reverse_cache[key]
        reverse_map: dict[str, str] = {}
        for orig in sorted({*extra, *(t for t in known if len(t) >= 2)}, key=lambda x: (-len(x), x)):
            bare = self.mask_name_bare(orig)
            if bare and bare != orig:
                reverse_map.setdefault(bare, orig)
        if reverse_map:
            bare_terms = sorted(reverse_map.keys(), key=lambda x: (-len(x), x))
            bare_re: Optional[re.Pattern[str]] = re.compile("|".join(re.escape(b) for b in bare_terms))
        else:
            bare_re = None
        if len(self._reverse_cache) >= 64:
            self._reverse_cache.clear()
        self._reverse_cache[key] = (reverse_map, bare_re)
        return reverse_map, bare_re

    def _replace_with_pattern(self, text: str, pattern: Optional[re.Pattern[str]]) -> str:
        if pattern is None or not text:
            return text
        parts = re.split(r"(‹[^‹›\n]*›)", text)
        for i in range(0, len(parts), 2):
            if parts[i]:
                parts[i] = pattern.sub(lambda m: f"{_DELIM_L}{self.mask_name_bare(m.group(0))}{_DELIM_R}", parts[i])
        return "".join(parts)

    def _replace_outside_delims(self, text: str, terms: Sequence[str]) -> str:
        if not terms or not text:
            return text
        return self._replace_with_pattern(text, re.compile("|".join(re.escape(t) for t in terms)))

    def mask_text(
        self,
        text: str,
        extra_names: Iterable[str] = (),
        *,
        include_names: bool = True,
    ) -> str:
        if not self.enabled or not text:
            return text
        masked = self.mask_ips_in_text(text)
        if include_names:
            pat = self._compiled_forward_regex(extra_names=extra_names, min_auto_len=3)
            masked = self._replace_with_pattern(masked, pat)
        _trace("正向遮罩", text, masked)
        return masked

    def unmask_text(self, text: str, extra_names: Iterable[str] = ()) -> str:
        if not self.enabled or not text:
            return text
        out = self.unmask_ips_in_text(text)
        out = _DELIM_SPAN_RE.sub(lambda m: self._unmask_chars(m.group(1)), out)

        reverse_map, bare_re = self._bare_reverse_lookup(extra_names=extra_names)
        if bare_re is not None:
            out = bare_re.sub(lambda m: reverse_map[m.group(0)], out)

        # 標記殘留的孤立定界符，避免無聲失敗
        if _DELIM_L in out or _DELIM_R in out:
            out = out.replace(_DELIM_L, f"⚠{_DELIM_L}").replace(_DELIM_R, f"{_DELIM_R}⚠")
            out = out.replace("⚠⚠", "⚠")
        _trace("反向還原", text, out)
        return out

    def has_masked_residue(self, text: str) -> bool:
        if not self.enabled or not text:
            return False
        if _DELIM_L in text or _DELIM_R in text:
            return True
        return any(self.is_masked_ip(m.group(1)) for m in _IPV4_RE.finditer(text))

    # ────────────────────────────── 輸入偵測與預覽 ──────────────────────────────

    def detect_candidates(
        self,
        text: str,
        extra_names: Iterable[str] = (),
    ) -> list[MaskCandidate]:
        """偵測使用者輸入中將被假名化的片段 (行內 @詞@、內網 IP、已知人名/工號)"""
        if not self.enabled or not text:
            return []

        found: list[MaskCandidate] = []
        occupied: list[tuple[int, int]] = []

        def overlaps(s: int, e: int) -> bool:
            return any(not (e <= os or s >= oe) for os, oe in occupied)

        for m in _INLINE_MARK_RE.finditer(text):
            s, e = m.span()
            term = m.group(1).strip()
            if term and not overlaps(s, e):
                occupied.append((s, e))
                found.append(MaskCandidate("inline", m.group(0), self.mask_name(term), s, e))

        for m in _IPV4_RE.finditer(text):
            s, e = m.span(1)
            ip = m.group(1)
            if self.is_allowed_private_ip(ip) and not overlaps(s, e):
                occupied.append((s, e))
                found.append(MaskCandidate("ip", ip, self.mask_ip(ip), s, e))

        name_re = self._compiled_forward_regex(extra_names=extra_names, min_auto_len=2)
        if name_re is not None:
            for m in name_re.finditer(text):
                s, e = m.span()
                if not overlaps(s, e):
                    occupied.append((s, e))
                    found.append(MaskCandidate("name", m.group(0), self.mask_name(m.group(0)), s, e))

        found.sort(key=lambda c: c.start)
        return found

    def apply_selected_masks(
        self,
        text: str,
        selected: Sequence[MaskCandidate],
        extra_terms: Sequence[str] = (),
    ) -> str:
        """依使用者確認後的清單進行遮罩，並對額外補遮詞彙套用置換"""
        if not self.enabled or not text:
            return text
        if selected:
            ordered = sorted(selected, key=lambda c: c.start)
            chunks: list[str] = []
            cursor = 0
            for c in ordered:
                chunks.append(text[cursor:c.start])
                chunks.append(c.masked)
                cursor = c.end
            chunks.append(text[cursor:])
            out = "".join(chunks)
        else:
            out = text
        cleaned_extra = sorted({t.strip() for t in extra_terms if t and t.strip()}, key=lambda x: (-len(x), x))
        if cleaned_extra:
            out = self._replace_outside_delims(out, cleaned_extra)
        _trace("輸入遮罩", text, out)
        return out

    # ────────────────────────────── 工具輸出轉換 ──────────────────────────────

    def _mask_json_value(self, obj: Any, *, omit_desc: bool, mask_group_key: bool) -> Any:
        if isinstance(obj, dict):
            out: dict[str, Any] = {}
            for k, v in obj.items():
                if omit_desc and k in ("description", "Description"):
                    continue
                if k in _NAME_JSON_KEYS and isinstance(v, str):
                    out[k] = self.mask_name(v)
                elif mask_group_key and k == "groups" and isinstance(v, list):
                    out[k] = [
                        {
                            **g,
                            "key": self.mask_name(g["key"]) if isinstance(g.get("key"), str) else g.get("key"),
                        }
                        if isinstance(g, dict)
                        else self._mask_json_value(g, omit_desc=omit_desc, mask_group_key=False)
                        for g in v
                    ]
                else:
                    out[k] = self._mask_json_value(v, omit_desc=omit_desc, mask_group_key=False)
            return out
        if isinstance(obj, list):
            return [self._mask_json_value(item, omit_desc=omit_desc, mask_group_key=False) for item in obj]
        if isinstance(obj, str):
            return self.mask_text(obj)
        return obj


def _extract_ticket_extra_names(raw_content: str) -> list[str]:
    names: list[str] = []
    try:
        data = json.loads(raw_content)
    except (json.JSONDecodeError, TypeError):
        return names
    for t in data.get("tickets") or []:
        if not isinstance(t, dict):
            continue
        app = str(t.get("applicant") or "").strip()
        if app:
            names.append(app)
            if "(" in app:
                names.append(app.split("(", 1)[0].strip())
        for item in t.get("action_items") or []:
            if not isinstance(item, dict):
                continue
            for key in ("ap_owner", "os_owner", "db_owner"):
                val = str(item.get(key) or "").strip()
                if val:
                    names.append(val)
    return [n for n in names if len(n) >= 2]


def mask_tool_output(tool_name: str, content: str, masker: PrivacyMasker) -> str:
    """依工具類型對回給 Gemini 的工具結果做遮罩"""
    if not masker.enabled or not content:
        return content

    if tool_name in _IP_ONLY_TEXT_TOOLS:
        out = masker.mask_ips_in_text(content)
        _trace(f"Tool出口:{tool_name}", content, out)
        return out

    omit_desc = tool_name in _OMIT_DESC_TOOLS
    extra_names = _extract_ticket_extra_names(content) if tool_name == "scan_and_parse_tickets" else ()
    if extra_names and _ACTIVE_THREAD_ID.get():
        remember_thread_mask_terms(extra_names)

    try:
        parsed = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        masked = _SPEC_OWNER_LINE_RE.sub(
            lambda m: f"{m.group(1)}{masker.mask_name(m.group(2))}{m.group(3)}",
            content,
        )
        out = masker.mask_text(masked, extra_names=extra_names)
        _trace(f"Tool出口:{tool_name}", content, out)
        return out

    mask_group_key = (
        tool_name == "summarize_vm_resources"
        and isinstance(parsed, dict)
        and parsed.get("group_by") in ("ap_owner", "os_owner", "db_owner")
    )
    if extra_names and not _ACTIVE_THREAD_ID.get():
        with bind_thread_mask_terms((*current_thread_mask_terms(), *extra_names)):
            masked_obj = masker._mask_json_value(parsed, omit_desc=omit_desc, mask_group_key=mask_group_key)
    else:
        masked_obj = masker._mask_json_value(parsed, omit_desc=omit_desc, mask_group_key=mask_group_key)
    out = json.dumps(masked_obj, ensure_ascii=False, indent=2, default=str)
    _trace(f"Tool出口:{tool_name}", content, out)
    return out


def _unmask_tool_kwargs(kwargs: dict[str, Any], masker: PrivacyMasker) -> dict[str, Any]:
    out = dict(kwargs)
    for k, v in kwargs.items():
        if not isinstance(v, str) or k == "requirement_description":
            continue
        val = masker.unmask_ips_in_text(v)
        if k in _UNMASK_OWNER_ARGS:
            val = masker.unmask_name_value(val)
        elif k in ("target", "keyword"):
            val = masker.unmask_text(val)
        _trace(f"Tool入口:{k}", v, val)
        out[k] = val
    return out


def wrap_tool_for_privacy(orig_tool: BaseTool) -> BaseTool:
    """為 Supervisor 工具加上統一的入口反解與出口遮罩 (保留原始參數 Schema 與 artifact)"""
    orig_func = getattr(orig_tool, "func", None)
    if orig_func is None:
        return orig_tool

    @functools.wraps(orig_func)
    def wrapped(**kwargs: Any) -> Any:
        masker = get_privacy_masker()
        if not masker.enabled:
            return orig_func(**kwargs)
        real_kwargs = _unmask_tool_kwargs(kwargs, masker)
        result = orig_func(**real_kwargs)
        if getattr(orig_tool, "response_format", None) == "content_and_artifact" and isinstance(result, tuple) and len(result) == 2:
            content, artifact = result
            if isinstance(content, str):
                content = mask_tool_output(orig_tool.name, content, masker)
            return content, artifact
        if isinstance(result, str):
            return mask_tool_output(orig_tool.name, result, masker)
        return result

    return orig_tool.model_copy(update={"func": wrapped})


@lru_cache(maxsize=1)
def get_privacy_masker() -> PrivacyMasker:
    return PrivacyMasker(
        enabled=config.PRIVACY_MASK_ENABLED,
        secret=config.PRIVACY_MASK_SECRET,
        ip_cidrs=config.PRIVACY_MASK_IP_CIDRS,
        inventory_db_path=config.INVENTORY_DB_PATH,
    )
