#!/usr/bin/env bash
set -Eeuo pipefail

MAX_VIDEOS="${MAX_VIDEOS:-3}"
FETCH_LIMIT=$(( MAX_VIDEOS * 5 > 20 ? MAX_VIDEOS * 5 : 20 ))
HASHTAG="${HASHTAG:-booktok}"
TIKTOK_SEARCH_URL="${TIKTOK_SEARCH_URL:-https://www.tiktok.com/search?q=${HASHTAG}}"
MODEL_NAME="${LIBRISENSE_MODEL:-llama3.1:8b}"
DB_PATH="${LIBRISENSE_DB_PATH:-artifacts/librisense.duckdb}"
ALLOW_STUB_FALLBACK="${LIBRISENSE_ALLOW_STUB_FALLBACK:-false}"
LOG_LEVEL="${LIBRISENSE_LOG_LEVEL:-DEBUG}"
TIMEOUT_SECONDS="${LIBRISENSE_TIMEOUT_SECONDS:-90}"
STRICT_MODE="${STRICT_MODE:-false}"
TRACE_BASH="${TRACE_BASH:-false}"
URLS_FILE="${URLS_FILE:-}"
SKIP_EXISTING_IN_DB="${SKIP_EXISTING_IN_DB:-true}"
TIKTOK_USER_DATA_DIR="${TIKTOK_USER_DATA_DIR:-${HOME}/.config/tiktok-playwright-session}"

if [[ "${TRACE_BASH}" == "true" ]]; then
  set -x
fi

timestamp() {
  date +"%Y-%m-%dT%H:%M:%S%z"
}

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SEED_URLS_FILE="${SEED_URLS_FILE:-${ROOT_DIR}/config/booktok_seed_urls.txt}"
RUN_ID="$(date +"%Y%m%d_%H%M%S")"
RUN_DIR="${ROOT_DIR}/artifacts/e2e/${RUN_ID}"
mkdir -p "${RUN_DIR}"

RUN_LOG="${RUN_DIR}/run.log"
TRACE_LOG="${RUN_DIR}/trace.log"
URLS_OUT="${RUN_DIR}/urls.txt"
SUMMARY_JSON="${RUN_DIR}/summary.json"
LAST_GOOD_URLS="${ROOT_DIR}/artifacts/e2e/last_good_urls.txt"
PLAYWRIGHT_READY="false"
PLAYWRIGHT_REASON="not checked"
SCRAPE_LAST_REASON="not started"

log() {
  local level="$1"
  local message="$2"
  printf '%s [%s] %s\n' "$(timestamp)" "${level}" "${message}" | tee -a "${RUN_LOG}"
}

file_size_bytes() {
  local path="$1"
  [[ -f "${path}" ]] || { echo 0; return; }
  wc -c <"${path}" | tr -d ' '
}

count_video_urls_in_file() {
  local path="$1"
  [[ -f "${path}" ]] || { echo 0; return; }
  grep -Ec '^https://www\.tiktok\.com/@[^/]+/video/[0-9]+(\?.*)?$' "${path}" || true
}

log_url_file_preview() {
  local path="$1"
  local label="$2"
  local max_lines="${3:-5}"
  if [[ -f "${path}" ]]; then
    local lines
    lines="$(count_video_urls_in_file "${path}")"
    local bytes
    bytes="$(file_size_bytes "${path}")"
    log "INFO" "${label}: path=${path} bytes=${bytes} extracted_video_urls=${lines}"
    if [[ "${lines}" -gt 0 ]]; then
      local preview
      preview="$(sed -n "1,${max_lines}p" "${path}" | tr '\n' '; ')"
      log "INFO" "${label}: preview=${preview}"
    fi
  else
    log "WARN" "${label}: file missing at ${path}"
  fi
}

log_tail_if_exists() {
  local path="$1"
  local label="$2"
  local lines="${3:-12}"
  if [[ -f "${path}" ]]; then
    local tail_text
    tail_text="$(tail -n "${lines}" "${path}" 2>/dev/null | tr '\n' '; ')"
    [[ -n "${tail_text}" ]] && log "WARN" "${label}: tail=${tail_text}"
  fi
}

filter_existing_urls_from_db() {
  local in_file="$1"
  local out_file="$2"

  if [[ "${SKIP_EXISTING_IN_DB}" != "true" ]]; then
    cp "${in_file}" "${out_file}"
    log "INFO" "DB skip filter disabled (SKIP_EXISTING_IN_DB=false)."
    return 0
  fi

  if [[ ! -f "${DB_PATH}" ]]; then
    cp "${in_file}" "${out_file}"
    log "INFO" "DB skip filter: DB file not found, no URLs skipped. db_path=${DB_PATH}"
    return 0
  fi

  if ! python3 - "${DB_PATH}" "${in_file}" "${out_file}" <<'PY'
import re, sys
from pathlib import Path
import duckdb

db_path = sys.argv[1]
in_path = Path(sys.argv[2])
out_path = Path(sys.argv[3])

urls = [line.strip() for line in in_path.read_text(encoding="utf-8").splitlines() if line.strip()]
video_re = re.compile(r"/video/(\d+)")
video_ids = []
for u in urls:
    m = video_re.search(u)
    if m:
        video_ids.append(m.group(1))

if not video_ids:
    out_path.write_text("\n".join(urls) + ("\n" if urls else ""), encoding="utf-8")
    print("input=0 skipped=0 kept=0")
    raise SystemExit(0)

con = duckdb.connect(db_path, read_only=True)
rows = con.execute(
    f"SELECT DISTINCT video_id FROM videos WHERE video_id IN ({','.join(['?'] * len(video_ids))})",
    video_ids,
).fetchall()
existing = {str(r[0]) for r in rows}

kept = []
skipped = 0
for u in urls:
    m = video_re.search(u)
    vid = m.group(1) if m else ""
    if vid and vid in existing:
        skipped += 1
        continue
    kept.append(u)

out_path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
print(f"input={len(urls)} skipped={skipped} kept={len(kept)}")
PY
  then
    cp "${in_file}" "${out_file}"
    log "WARN" "DB skip filter failed; continuing with unfiltered URL list."
    return 0
  fi

  local stat_line
  stat_line="$(python3 - "${in_file}" "${out_file}" <<'PY'
import sys
from pathlib import Path
i = [ln.strip() for ln in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines() if ln.strip()]
o = [ln.strip() for ln in Path(sys.argv[2]).read_text(encoding="utf-8").splitlines() if ln.strip()]
print(f"input={len(i)} skipped={max(len(i)-len(o),0)} kept={len(o)}")
PY
)"
  log "INFO" "DB skip filter applied. ${stat_line} db_path=${DB_PATH}"
  return 0
}

on_err() {
  log "ERROR" "Script failed at line ${BASH_LINENO[0]}. Check ${TRACE_LOG} and per-video logs in ${RUN_DIR}."
}
trap on_err ERR

check_cmd() {
  local cmd="$1"
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    log "ERROR" "Required command not found: ${cmd}"
    return 1
  fi
  return 0
}

check_playwright_readiness() {
  local py="${ROOT_DIR}/.venv/bin/python"
  local status_file="${RUN_DIR}/playwright_status.txt"
  : >"${status_file}"

  if [[ ! -x "${py}" ]]; then
    PLAYWRIGHT_READY="false"
    PLAYWRIGHT_REASON=".venv python not found"
    log "WARN" "Playwright fallback unavailable: ${PLAYWRIGHT_REASON}"
    return 0
  fi

  if ! "${py}" - <<'PY' >"${status_file}" 2>>"${TRACE_LOG}"
import importlib.util
from pathlib import Path

module_ok = importlib.util.find_spec("playwright") is not None
print(f"module_ok={int(module_ok)}")
if not module_ok:
    raise SystemExit(0)

try:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        exe = p.chromium.executable_path
    print(f"browser_path={exe}")
    print(f"browser_exists={int(Path(exe).exists())}")
except Exception as exc:
    print("browser_path=")
    print("browser_exists=0")
    print(f"error={type(exc).__name__}: {exc}")
PY
  then
    PLAYWRIGHT_READY="false"
    PLAYWRIGHT_REASON="status probe failed"
    log "WARN" "Playwright fallback unavailable: ${PLAYWRIGHT_REASON}"
    return 0
  fi

  local module_ok browser_exists browser_path
  module_ok="$(sed -n 's/^module_ok=//p' "${status_file}" | head -n1)"
  browser_exists="$(sed -n 's/^browser_exists=//p' "${status_file}" | head -n1)"
  browser_path="$(sed -n 's/^browser_path=//p' "${status_file}" | head -n1)"

  if [[ "${module_ok}" != "1" ]]; then
    PLAYWRIGHT_READY="false"
    PLAYWRIGHT_REASON="python package not installed in .venv"
    log "WARN" "Playwright fallback unavailable: ${PLAYWRIGHT_REASON}"
    log "WARN" "Install with: .venv/bin/pip install -e '.[scrape]'"
    return 0
  fi

  if [[ "${browser_exists}" != "1" ]]; then
    PLAYWRIGHT_READY="false"
    PLAYWRIGHT_REASON="Chromium browser binary missing"
    log "WARN" "Playwright module is installed, but fallback is unavailable: ${PLAYWRIGHT_REASON}"
    log "WARN" "Expected browser path: ${browser_path:-<unknown>}"
    log "WARN" "Install with: .venv/bin/python -m playwright install chromium"
    return 0
  fi

  PLAYWRIGHT_READY="true"
  PLAYWRIGHT_REASON="ready"
  log "INFO" "Playwright fallback ready. chromium_path=${browser_path}"
}


scrape_urls_with_playwright() {
  local out_file="$1"
  local script_path="${ROOT_DIR}/scripts/scrape_booktok_with_playwright.py"
  local py="${ROOT_DIR}/.venv/bin/python"
  local debug_json="${RUN_DIR}/playwright_debug.json"
  local stderr_file="${RUN_DIR}/playwright_stderr.log"
  local started
  started="$(date +%s)"
  : >"${stderr_file}"
  if [[ "${PLAYWRIGHT_READY}" != "true" ]]; then
    SCRAPE_LAST_REASON="playwright skipped: ${PLAYWRIGHT_REASON}"
    log "WARN" "Skipping Playwright fallback: ${PLAYWRIGHT_REASON}"
    return 1
  fi
  [[ -x "${py}" ]] || { log "WARN" "Skipping Playwright fallback: python missing at ${py}"; return 1; }
  [[ -f "${script_path}" ]] || { log "WARN" "Skipping Playwright fallback: scraper missing at ${script_path}"; return 1; }
  log "INFO" "URL source attempt=playwright start search_url=${TIKTOK_SEARCH_URL} limit=${FETCH_LIMIT} script=${script_path}"

  local _udd_args=()
  if [[ -d "${TIKTOK_USER_DATA_DIR}" ]]; then
    _udd_args=("--user-data-dir" "${TIKTOK_USER_DATA_DIR}")
    log "INFO" "playwright.session user_data_dir=${TIKTOK_USER_DATA_DIR}"
  else
    log "WARN" "playwright.session no saved session found at ${TIKTOK_USER_DATA_DIR} — TikTok may show a login wall. Run: .venv/bin/python scripts/tiktok_login.py"
  fi

  if "${py}" "${script_path}" \
    --search-url "${TIKTOK_SEARCH_URL}" \
    --limit "${FETCH_LIMIT}" \
    --out "${out_file}" \
    --debug-file "${debug_json}" \
    --log-dir "${RUN_DIR}" \
    "${_udd_args[@]}" >>"${TRACE_LOG}" 2>"${stderr_file}"; then
    cat "${stderr_file}" >>"${TRACE_LOG}" || true
    local elapsed
    elapsed=$(( $(date +%s) - started ))
    log "INFO" "URL source attempt=playwright done elapsed_s=${elapsed}"
    log_url_file_preview "${out_file}" "playwright.filtered"
    if [[ -f "${debug_json}" ]]; then
      local summary
      summary="$(python3 - "${debug_json}" <<'PY'
import json,sys
from pathlib import Path
p=Path(sys.argv[1])
try:
  d=json.loads(p.read_text(encoding="utf-8"))
except Exception as e:
  print(f"debug_json_parse_error={e}")
  raise SystemExit(0)
print(
  "status=%s rounds=%s html_chars=%s anchors=%s candidate_total=%s selected=%s final_url=%s title=%s"
  % (
    d.get("status"),
    d.get("scroll_rounds_executed"),
    d.get("last_html_chars"),
    d.get("last_anchor_count"),
    d.get("candidate_total"),
    d.get("selected_url_count"),
    d.get("final_page_url"),
    d.get("page_title"),
  )
)
print(
  "diag: html_chars=%s anchors=%s anchor_sample=%s scripts_with_video=%s json_url_sample=%s snapshot=%s"
  % (
    d.get("diag_html_chars"),
    d.get("diag_anchor_count"),
    d.get("diag_anchor_sample"),
    d.get("diag_scripts_with_video"),
    d.get("diag_json_url_sample"),
    d.get("diag_html_snapshot"),
  )
)
PY
)"
      log "INFO" "playwright.debug ${summary}"
    fi
    SCRAPE_LAST_REASON="playwright succeeded"
    return 0
  fi
  cat "${stderr_file}" >>"${TRACE_LOG}" || true
  local elapsed
  elapsed=$(( $(date +%s) - started ))
  SCRAPE_LAST_REASON="playwright failed"
  log "WARN" "URL source attempt=playwright failed elapsed_s=${elapsed} trace=${TRACE_LOG}"
  log_tail_if_exists "${stderr_file}" "playwright.stderr"
  # Log path to persistent playwright log + HTML snapshots
  local _pw_log
  _pw_log="$(ls -1t "${RUN_DIR}/"*_playwright_scrape.log 2>/dev/null | head -1 || true)"
  if [[ -n "${_pw_log}" ]]; then
    log "WARN" "playwright.log=${_pw_log}"
    log "WARN" "playwright.snapshots=$(ls "${RUN_DIR}/"*.html 2>/dev/null | tr '\n' ' ' || true)"
  fi
  if [[ -f "${debug_json}" ]]; then
    log "WARN" "playwright.debug_file=${debug_json} bytes=$(file_size_bytes "${debug_json}")"
    python3 - "${debug_json}" <<'PY' | while IFS= read -r line; do log "WARN" "playwright.diag ${line}"; done
import json,sys
from pathlib import Path
try:
  d=json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
  for dom_key in ("dom_after_goto","dom_after_tab_bar_wait","dom_after_tab_click","dom_after_content_wait"):
    dom=d.get(dom_key,{})
    if dom:
      print(f"{dom_key}: anchors={dom.get('anchor_count')} video_anchors={dom.get('video_anchor_count')} "
            f"e2e={dom.get('data_e2e_attrs',[])} json_urls={dom.get('json_video_urls',[])[:3]}")
  print(f"videos_tab_clicked={d.get('videos_tab_clicked')}")
  print(f"api_responses_count={len(d.get('api_responses',[]))}")
  for r in d.get('api_responses',[])[:10]:
    print(f"  api: status={r.get('status')} url={r.get('url','')[:100]}")
  print(f"log_file={d.get('log_file','')}")
except Exception as e:
  print(f"parse_error={e}")
PY
  fi
  return 1
}

scrape_urls_with_html() {
  local search_url="${TIKTOK_SEARCH_URL}"
  local out_file="$1"
  local html_file="${RUN_DIR}/tag_page.html"
  local started
  started="$(date +%s)"
  log "INFO" "URL source attempt=html start url=${search_url}"

  if ! curl -sSL \
    -A "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0 Safari/537.36" \
    "${search_url}" >"${html_file}" 2>>"${TRACE_LOG}"; then
    SCRAPE_LAST_REASON="html curl failed"
    log "WARN" "URL source attempt=html failed during curl url=${search_url}"
    return 1
  fi

  python3 - "${html_file}" "${out_file}" "${FETCH_LIMIT}" <<'PY'
import re, sys
from pathlib import Path

html_path = Path(sys.argv[1])
out_path = Path(sys.argv[2])
limit = int(sys.argv[3])
text = html_path.read_text(encoding="utf-8", errors="ignore")

matches = re.findall(r'/@[^/"\']+/video/\d+', text)
urls = []
for m in matches:
    u = "https://www.tiktok.com" + m
    if u not in urls:
        urls.append(u)
    if len(urls) >= limit:
        break

out_path.write_text("\n".join(urls) + ("\n" if urls else ""), encoding="utf-8")
PY

  local elapsed
  elapsed=$(( $(date +%s) - started ))
  log "INFO" "URL source attempt=html done elapsed_s=${elapsed} html_bytes=$(file_size_bytes "${html_file}")"
  log_url_file_preview "${out_file}" "html.filtered"
  if [[ "$(count_video_urls_in_file "${out_file}")" -eq 0 ]]; then
    SCRAPE_LAST_REASON="html parsed zero URLs"
  else
    SCRAPE_LAST_REASON="html succeeded"
  fi
  [[ -s "${out_file}" ]]
}

scrape_urls_with_amp_html() {
  local amp_url="https://www.tiktok.com/amp/tag/${HASHTAG}"
  local out_file="$1"
  local html_file="${RUN_DIR}/amp_tag_page.html"
  local started
  started="$(date +%s)"
  log "INFO" "URL source attempt=amp_html start url=${amp_url}"

  if ! curl -sSL \
    -A "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0 Safari/537.36" \
    "${amp_url}" >"${html_file}" 2>>"${TRACE_LOG}"; then
    SCRAPE_LAST_REASON="amp html curl failed"
    log "WARN" "URL source attempt=amp_html failed during curl url=${amp_url}"
    return 1
  fi

  python3 - "${html_file}" "${out_file}" "${FETCH_LIMIT}" <<'PY'
import re, sys
from pathlib import Path

html_path = Path(sys.argv[1])
out_path = Path(sys.argv[2])
limit = int(sys.argv[3])
text = html_path.read_text(encoding="utf-8", errors="ignore")

patterns = [
    r'https?://www\.tiktok\.com/@[^/"\']+/video/\d+',
    r'/@[^/"\']+/video/\d+',
    r'https:\\u002F\\u002Fwww\.tiktok\.com\\u002F@[^"\\]+\\u002Fvideo\\u002F\d+',
]

urls = []
for pat in patterns:
    for m in re.findall(pat, text):
        u = m
        if u.startswith("/@"):
            u = "https://www.tiktok.com" + u
        u = u.replace("\\u002F", "/")
        if u not in urls:
            urls.append(u)
        if len(urls) >= limit:
            break
    if len(urls) >= limit:
        break

out_path.write_text("\n".join(urls) + ("\n" if urls else ""), encoding="utf-8")
PY

  local elapsed
  elapsed=$(( $(date +%s) - started ))
  log "INFO" "URL source attempt=amp_html done elapsed_s=${elapsed} html_bytes=$(file_size_bytes "${html_file}")"
  log_url_file_preview "${out_file}" "amp_html.filtered"
  if [[ "$(count_video_urls_in_file "${out_file}")" -eq 0 ]]; then
    SCRAPE_LAST_REASON="amp html parsed zero URLs"
  else
    SCRAPE_LAST_REASON="amp html succeeded"
  fi
  [[ -s "${out_file}" ]]
}

scrape_urls_from_duckdb() {
  local out_file="$1"
  local db_path="${LIBRISENSE_DB_PATH:-artifacts/librisense.duckdb}"
  local started
  started="$(date +%s)"
  log "INFO" "URL source attempt=duckdb start db_path=${db_path}"

  if [[ ! -f "${db_path}" ]]; then
    SCRAPE_LAST_REASON="duckdb file missing"
    log "WARN" "URL source attempt=duckdb skipped: db file missing"
    return 1
  fi

  if ! python3 - "${db_path}" "${out_file}" "${MAX_VIDEOS}" <<'PY'
import re, sys
from pathlib import Path
import duckdb

db_path = sys.argv[1]
out_path = Path(sys.argv[2])
limit = int(sys.argv[3])

con = duckdb.connect(db_path, read_only=True)
rows = con.execute(
    """
    SELECT DISTINCT source_url
    FROM books_analysis
    WHERE source_url LIKE 'https://www.tiktok.com/@%/video/%'
      AND source_url NOT LIKE 'https://www.tiktok.com/@example/video/%'
    ORDER BY source_url
    LIMIT ?
    """,
    [limit],
).fetchall()
urls = [r[0] for r in rows if isinstance(r[0], str) and re.search(r'/video/\d+', r[0])]
out_path.write_text("\n".join(urls) + ("\n" if urls else ""), encoding="utf-8")
PY
  then
    SCRAPE_LAST_REASON="duckdb query failed"
    log "WARN" "URL source attempt=duckdb failed while querying"
    return 1
  fi

  local elapsed
  elapsed=$(( $(date +%s) - started ))
  log "INFO" "URL source attempt=duckdb done elapsed_s=${elapsed}"
  log_url_file_preview "${out_file}" "duckdb.filtered"
  if [[ "$(count_video_urls_in_file "${out_file}")" -eq 0 ]]; then
    SCRAPE_LAST_REASON="duckdb returned zero URLs"
  else
    SCRAPE_LAST_REASON="duckdb succeeded"
  fi
  [[ -s "${out_file}" ]]
}

scrape_urls_from_file() {
  local source_file="$1"
  local out_file="$2"
  local label="${3:-file}"
  log "INFO" "URL source attempt=${label} start source_file=${source_file}"
  [[ -f "${source_file}" ]] || { SCRAPE_LAST_REASON="${label} file missing"; log "WARN" "URL source attempt=${label} skipped: file missing"; return 1; }
  grep -Ev '^\s*(#|$)' "${source_file}" \
    | grep -E '^https://www\.tiktok\.com/@[^/]+/video/[0-9]+(\?.*)?$' \
    | grep -Ev '^https://www\.tiktok\.com/@example/video/[0-9]+' \
    | awk '!seen[$0]++' \
    | head -n "${FETCH_LIMIT}" >"${out_file}" || true
  log_url_file_preview "${out_file}" "${label}.filtered"
  if [[ "$(count_video_urls_in_file "${out_file}")" -eq 0 ]]; then
    SCRAPE_LAST_REASON="${label} returned zero URLs"
  else
    SCRAPE_LAST_REASON="${label} succeeded"
  fi
  [[ -s "${out_file}" ]]
}

preflight() {
  log "INFO" "Starting preflight checks. run_dir=${RUN_DIR}"
  local missing=0
  local ollama_url="${LIBRISENSE_OLLAMA_URL:-http://localhost:11434}"
  local ollama_tags_json="${RUN_DIR}/ollama_tags.json"

  check_cmd yt-dlp || missing=1
  check_cmd ffmpeg || missing=1
  check_cmd curl || missing=1
  check_playwright_readiness

  if [[ ! -x "${ROOT_DIR}/.venv/bin/librisense" ]]; then
    log "ERROR" "Missing ${ROOT_DIR}/.venv/bin/librisense. Install with: .venv/bin/pip install -e '.[dev,ai]'"
    missing=1
  fi

  if ! curl -sSf "${ollama_url}/api/tags" >"${ollama_tags_json}" 2>>"${TRACE_LOG}"; then
    log "ERROR" "Ollama API unreachable at ${ollama_url}. Start server with: ollama serve"
    missing=1
  elif ! python3 -c 'import json,sys; data=json.load(open(sys.argv[1])); names={m.get("name","") for m in data.get("models",[])}; sys.exit(0 if sys.argv[2] in names else 1)' "${ollama_tags_json}" "${MODEL_NAME}"; then
    log "ERROR" "Ollama model '${MODEL_NAME}' not found in ${ollama_url}/api/tags. Run: ollama pull ${MODEL_NAME}"
    missing=1
  fi

  if [[ "${missing}" -ne 0 ]]; then
    if [[ "${STRICT_MODE}" == "true" ]]; then
      log "ERROR" "Preflight failed in STRICT_MODE. Exiting."
      exit 1
    fi
    log "WARN" "Preflight failed, but continuing because STRICT_MODE=false."
  else
    log "INFO" "Preflight checks passed."
  fi
}

collect_urls() {
  log "INFO" "Collecting up to ${MAX_VIDEOS} videos from #${HASHTAG}."
  log "INFO" "URL collection config: search_url=${TIKTOK_SEARCH_URL} urls_file=${URLS_FILE:-<none>} seed_file=${SEED_URLS_FILE} last_good=${LAST_GOOD_URLS} db_path=${DB_PATH}"
  : >"${URLS_OUT}"

  if [[ -n "${URLS_FILE}" ]]; then
    log "INFO" "Using URLS_FILE=${URLS_FILE}"
    grep -Ev '^\s*(#|$)' "${URLS_FILE}" | head -n "${MAX_VIDEOS}" >"${URLS_OUT}"
  else
    if scrape_urls_with_playwright "${URLS_OUT}"; then
      log "INFO" "Collected URLs using Playwright scraping."
    elif scrape_urls_with_html "${URLS_OUT}"; then
      log "INFO" "Collected URLs using HTML fallback scraping."
    elif scrape_urls_with_amp_html "${URLS_OUT}"; then
      log "INFO" "Collected URLs using AMP hashtag fallback scraping."
    elif scrape_urls_from_duckdb "${URLS_OUT}"; then
      log "WARN" "Online scraping failed. Reusing URLs from DuckDB history."
    elif scrape_urls_from_file "${LAST_GOOD_URLS}" "${URLS_OUT}" "last_good"; then
      log "WARN" "Online scraping failed. Reusing last_good_urls cache."
    elif scrape_urls_from_file "${SEED_URLS_FILE}" "${URLS_OUT}" "seed"; then
      log "WARN" "Online scraping failed. Using seed URLs file: ${SEED_URLS_FILE}"
    else
      log "ERROR" "Failed to collect URLs via Playwright, hashtag HTML, AMP HTML, and DuckDB history."
      log "ERROR" "Last scrape failure reason: ${SCRAPE_LAST_REASON}"
      log_tail_if_exists "${TRACE_LOG}" "trace.tail"
      log "ERROR" "Tip: provide URLS_FILE=<path> or create ${SEED_URLS_FILE} with explicit TikTok video URLs."
      return 1
    fi
  fi

  local count
  local sanitized="${RUN_DIR}/urls_sanitized.txt"
  local filtered="${RUN_DIR}/urls_db_filtered.txt"
  grep -E '^https://www\.tiktok\.com/@[^/]+/video/[0-9]+(\?.*)?$' "${URLS_OUT}" \
    | grep -Ev '^https://www\.tiktok\.com/@example/video/[0-9]+' \
    | awk '!seen[$0]++' >"${sanitized}" || true
  filter_existing_urls_from_db "${sanitized}" "${filtered}"
  head -n "${MAX_VIDEOS}" "${filtered}" >"${URLS_OUT}" || true
  log_url_file_preview "${URLS_OUT}" "urls.sanitized"

  count="$(grep -c '^https://www\.tiktok\.com/' "${URLS_OUT}" || true)"
  if [[ "${count}" -eq 0 ]]; then
    log "ERROR" "No valid TikTok URLs found after filtering. All candidates may already be in DB."
    return 1
  fi
  log "INFO" "Collected ${count} video URLs. Saved to ${URLS_OUT}"
  cp "${URLS_OUT}" "${LAST_GOOD_URLS}" || true
  log "INFO" "Cached URLs to ${LAST_GOOD_URLS}"
}

run_pipeline_for_urls() {
  local total=0
  local success=0
  local failure=0
  local started ended
  started="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"

  while IFS= read -r url; do
    [[ -z "${url}" ]] && continue
    total=$((total + 1))
    local video_log="${RUN_DIR}/video_${total}.log"

    log "INFO" "(${total}) Processing ${url}"
    local status=0
    if (
      cd "${ROOT_DIR}" && \
      PYTHONPATH=src \
      LIBRISENSE_LOG_LEVEL="${LOG_LEVEL}" \
      LIBRISENSE_ALLOW_STUB_FALLBACK="${ALLOW_STUB_FALLBACK}" \
      LIBRISENSE_TIMEOUT_SECONDS="${TIMEOUT_SECONDS}" \
      LIBRISENSE_MODEL="${MODEL_NAME}" \
      LIBRISENSE_DB_PATH="${DB_PATH}" \
      LIBRISENSE_PERSIST_TO_DB=true \
      .venv/bin/librisense run --url "${url}"
    ) 2>&1 | tee "${video_log}"; then
      status=0
    else
      status=${PIPESTATUS[0]}
    fi

    if [[ "${status}" -eq 0 ]]; then
      success=$((success + 1))
      log "INFO" "(${total}) Success. log=${video_log}"
    else
      failure=$((failure + 1))
      log "ERROR" "(${total}) Failed with exit=${status}. log=${video_log}"
      if [[ "${STRICT_MODE}" == "true" ]]; then
        log "ERROR" "Stopping early because STRICT_MODE=true."
        break
      fi
    fi
  done <"${URLS_OUT}"

  ended="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  cat >"${SUMMARY_JSON}" <<EOF
{
  "run_id": "${RUN_ID}",
  "started_at_utc": "${started}",
  "ended_at_utc": "${ended}",
  "max_videos": ${MAX_VIDEOS},
  "hashtag": "${HASHTAG}",
  "model": "${MODEL_NAME}",
  "db_path": "${DB_PATH}",
  "allow_stub_fallback": "${ALLOW_STUB_FALLBACK}",
  "strict_mode": "${STRICT_MODE}",
  "totals": {
    "attempted": ${total},
    "success": ${success},
    "failure": ${failure}
  },
  "artifacts_dir": "${RUN_DIR}",
  "urls_file": "${URLS_OUT}"
}
EOF

  log "INFO" "Run complete. attempted=${total} success=${success} failure=${failure}"
  log "INFO" "Summary: ${SUMMARY_JSON}"
  log "INFO" "Trace log: ${TRACE_LOG}"

  if [[ "${failure}" -gt 0 ]]; then
    return 1
  fi
  return 0
}

main() {
  preflight
  collect_urls
  run_pipeline_for_urls
}

main "$@"
