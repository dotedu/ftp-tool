"""Time parsing (UTC normalization), glob/regex matching, directory pruning, path safety, and 6-stage filter pipeline."""

from __future__ import annotations

import fnmatch
import hashlib
import posixpath
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .models import DirectoryRuleResponse, SkipReason, TimeFilterConfig


_DURATION_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([wdhms])", re.IGNORECASE)
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_SPACE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(?:\.\d+)?)?$")

SKIP_REASON_LABELS_ZH: dict[str, str] = {
    "NotIncluded": "未匹配包含规则",
    "Excluded": "规则排除",
    "Outdated": "时间过早",
    "SizeFiltered": "大小不符",
    "AlreadyDownloaded": "已下载去重",
    "DigestExists": "摘要重复",
    "WillDownload": "可下载",
}


def skip_reason_label_zh(reason: str) -> str:
    return SKIP_REASON_LABELS_ZH.get(reason, reason)


def parse_relative_duration(expr: str) -> timedelta:
    """Parse relative expressions such as '30d', '12h', '45m', '2w', '1d12h'."""
    s = expr.strip()
    if not s:
        raise ValueError("Empty relative duration")
    pos = 0
    total_seconds = 0.0
    for match in _DURATION_TOKEN_RE.finditer(s):
        if match.start() != pos and s[pos : match.start()].strip():
            raise ValueError(f"Invalid relative duration expression: {expr!r}")
        pos = match.end()
        val = float(match.group(1))
        unit = match.group(2).lower()
        if unit == "w":
            total_seconds += val * 7 * 86400
        elif unit == "d":
            total_seconds += val * 86400
        elif unit == "h":
            total_seconds += val * 3600
        elif unit == "m":
            total_seconds += val * 60
        elif unit == "s":
            total_seconds += val
    if pos == 0 or s[pos:].strip():
        raise ValueError(f"Invalid relative duration expression: {expr!r}")
    return timedelta(seconds=total_seconds)


def parse_time_to_utc(
    expr: str,
    default_tz: ZoneInfo,
    *,
    is_upper_bound: bool = False,
) -> datetime:
    s = expr.strip()
    if not s:
        raise ValueError("Timestamp expression cannot be empty")

    if _DATE_ONLY_RE.match(s):
        dt_naive = datetime.strptime(s, "%Y-%m-%d")
        if is_upper_bound:
            dt_naive = dt_naive.replace(hour=23, minute=59, second=59)
        return dt_naive.replace(tzinfo=default_tz).astimezone(timezone.utc)

    if _DATETIME_SPACE_RE.match(s):
        norm = s.replace(" ", "T")
        dt_naive = datetime.fromisoformat(norm)
        return dt_naive.replace(tzinfo=default_tz).astimezone(timezone.utc)

    iso_str = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
    try:
        dt = datetime.fromisoformat(iso_str)
    except ValueError as exc:
        raise ValueError(
            f"Unsupported time format {expr!r}; expected RFC3339, 'YYYY-MM-DD', or 'YYYY-MM-DD HH:mm:ss'"
        ) from exc

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=default_tz)
    return dt.astimezone(timezone.utc)


def check_time_window(
    mtime_epoch: int,
    tf: TimeFilterConfig,
    *,
    default_tz: ZoneInfo,
    reference_now_utc: datetime | None = None,
) -> tuple[bool, str | None]:
    if tf.mode == "none":
        return True, None

    file_dt = datetime.fromtimestamp(mtime_epoch, tz=timezone.utc)
    now_utc = reference_now_utc or datetime.now(timezone.utc)

    if tf.mode == "since":
        assert tf.value is not None
        threshold = parse_time_to_utc(tf.value, default_tz, is_upper_bound=False)
        if file_dt < threshold:
            return False, f"文件时间 {file_dt.isoformat()} 早于截止时间 {threshold.isoformat()}"
        return True, None

    if tf.mode == "before":
        assert tf.value is not None
        threshold = parse_time_to_utc(tf.value, default_tz, is_upper_bound=True)
        if file_dt > threshold:
            return False, f"文件时间 {file_dt.isoformat()} 晚于截止时间 {threshold.isoformat()}"
        return True, None

    if tf.mode == "range":
        if tf.start:
            start_dt = parse_time_to_utc(tf.start, default_tz, is_upper_bound=False)
            if file_dt < start_dt:
                return False, f"文件时间 {file_dt.isoformat()} 早于起始时间 {start_dt.isoformat()}"
        if tf.end:
            end_dt = parse_time_to_utc(tf.end, default_tz, is_upper_bound=True)
            if file_dt > end_dt:
                return False, f"文件时间 {file_dt.isoformat()} 晚于结束时间 {end_dt.isoformat()}"
        return True, None

    if tf.mode == "last":
        assert tf.value is not None
        delta = parse_relative_duration(tf.value)
        threshold = now_utc - delta
        if file_dt < threshold:
            return False, (
                f"文件时间 {file_dt.isoformat()} 早于最近 {tf.value} 的截止时间 {threshold.isoformat()}"
            )
        return True, None

    return True, None


def _compile_single_pattern(pattern: str) -> re.Pattern[str] | None:
    if pattern.startswith("re:"):
        return re.compile(pattern[3:])
    if len(pattern) >= 2 and pattern.startswith("/"):
        last_slash = pattern.rfind("/")
        if last_slash > 0:
            body = pattern[1:last_slash]
            flags_str = pattern[last_slash + 1 :]
            if all(ch in "imsx" for ch in flags_str):
                flags = 0
                if "i" in flags_str:
                    flags |= re.IGNORECASE
                if "m" in flags_str:
                    flags |= re.MULTILINE
                if "s" in flags_str:
                    flags |= re.DOTALL
                if "x" in flags_str:
                    flags |= re.VERBOSE
                return re.compile(body, flags)
    return None


def matches_single_pattern(filename: str, rel_path: str, pattern: str) -> bool:
    norm_rel = rel_path.lstrip("/")
    regex = _compile_single_pattern(pattern)
    if regex is not None:
        return bool(regex.search(filename) or regex.search(norm_rel))

    norm_pat = pattern.replace("\\", "/").lstrip("/")
    if norm_pat.startswith("**/"):
        sub_pat = norm_pat[3:]
        if fnmatch.fnmatchcase(filename, sub_pat) or fnmatch.fnmatchcase(norm_rel, sub_pat):
            return True
    if "/" in norm_pat:
        return fnmatch.fnmatchcase(norm_rel, norm_pat)
    return fnmatch.fnmatchcase(filename, norm_pat) or fnmatch.fnmatchcase(norm_rel, norm_pat)


def matches_any_pattern(filename: str, rel_path: str, patterns: list[str]) -> bool:
    return any(matches_single_pattern(filename, rel_path, p) for p in patterns)


def should_prune_directory(dir_name: str, rel_dir_path: str, exclude_dirs: list[str]) -> bool:
    if not exclude_dirs:
        return False
    norm_rel = rel_dir_path.strip("/")
    for pat in exclude_dirs:
        clean = pat.strip().replace("\\", "/").strip("/")
        if not clean:
            continue
        regex = _compile_single_pattern(clean)
        if regex is not None:
            if regex.search(dir_name) or regex.search(norm_rel):
                return True
            continue
        if "/" in clean:
            if fnmatch.fnmatchcase(norm_rel, clean) or norm_rel.endswith(f"/{clean}"):
                return True
        else:
            if dir_name == clean or fnmatch.fnmatchcase(dir_name, clean):
                return True
    return False


def compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(256 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def resolve_safe_local_destination(
    target_root: Path,
    effective_target_subdir: str,
    rel_file_path: str,
) -> Path:
    root_resolved = target_root.resolve()
    parts = [
        seg
        for seg in (effective_target_subdir + "/" + rel_file_path).replace("\\", "/").split("/")
        if seg and seg != "."
    ]
    if any(seg == ".." for seg in parts):
        raise ValueError(f"Unsafe relative remote path rejected: {rel_file_path!r}")
    dest = root_resolved.joinpath(*parts).resolve()
    try:
        dest.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"Resolved destination escapes target root: {dest}") from exc
    return dest


@dataclass
class RuleDedupSnapshot:
    """In-memory O(1) dedup preload for a single (job_id, rule_id, remote_host) scope."""

    meta_keys: set[tuple[str, str, int, int]] = field(default_factory=set)
    digest_keys: set[tuple[int, str]] = field(default_factory=set)

    def add(
        self,
        *,
        remote_dir: str,
        filename: str,
        size: int,
        mtime: int,
        digest: str,
    ) -> None:
        self.meta_keys.add((remote_dir, filename, int(size), int(mtime)))
        self.digest_keys.add((int(size), digest))


@dataclass
class FilterDecision:
    should_download: bool
    reason: SkipReason
    detail: str | None = None


def evaluate_file_pipeline(
    *,
    job_id: str,
    rule: DirectoryRuleResponse,
    remote_host: str,
    remote_full_path: str,
    rel_path: str,
    filename: str,
    size: int,
    mtime_epoch: int,
    local_dest: Path,
    dedup: RuleDedupSnapshot,
    default_tz: ZoneInfo,
    reference_now_utc: datetime,
) -> FilterDecision:
    """
    Stages 3..6 of the filter pipeline (Stages 1-2 enumeration and pruning happen during traversal):
    include/exclude -> time_filter (UTC) -> size -> dedup (in-memory snapshot, zero per-file SQLite queries).
    """
    if rule.include and not matches_any_pattern(filename, rel_path, rule.include):
        return FilterDecision(
            should_download=False,
            reason="NotIncluded",
            detail=f"未匹配包含规则 {rule.include}",
        )
    if rule.exclude and matches_any_pattern(filename, rel_path, rule.exclude):
        return FilterDecision(
            should_download=False,
            reason="Excluded",
            detail=f"命中排除规则 {rule.exclude}",
        )

    passes_time, time_detail = check_time_window(
        mtime_epoch,
        rule.time_filter,
        default_tz=default_tz,
        reference_now_utc=reference_now_utc,
    )
    if not passes_time:
        return FilterDecision(should_download=False, reason="Outdated", detail=time_detail)

    if rule.min_file_size is not None and size < rule.min_file_size:
        return FilterDecision(
            should_download=False,
            reason="SizeFiltered",
            detail=f"文件大小 {size} B 小于最小文件大小限制 {rule.min_file_size} B",
        )
    if rule.max_file_size is not None and size > rule.max_file_size:
        return FilterDecision(
            should_download=False,
            reason="SizeFiltered",
            detail=f"文件大小 {size} B 大于最大文件大小限制 {rule.max_file_size} B",
        )

    remote_dir = posixpath.dirname(remote_full_path) or "/"
    if (remote_dir, filename, int(size), int(mtime_epoch)) in dedup.meta_keys:
        return FilterDecision(
            should_download=False,
            reason="AlreadyDownloaded",
            detail="已匹配历史下载记录（任务、规则、主机、路径、文件名、修改时间与大小一致）",
        )

    if local_dest.exists() and local_dest.is_file():
        try:
            st = local_dest.stat()
            if st.st_size == size:
                local_digest = compute_file_sha256(local_dest)
                if (int(size), local_digest) in dedup.digest_keys:
                    return FilterDecision(
                        should_download=False,
                        reason="DigestExists",
                        detail=f"本地文件 SHA-256 摘要 {local_digest[:12]}... 与已校验文件一致",
                    )
        except OSError:
            pass

    return FilterDecision(should_download=True, reason="WillDownload", detail=None)
