#!/bin/bash
#
# tail-all.sh — 聚合实时查看 VersTTS 所有日志
#
# 用法:
#   ./tail-all.sh              # 实时 tail 所有 *.log（业务日志），彩色 [来源] 前缀
#   ./tail-all.sh main         # 只看主进程 logs/main/*.log
#   ./tail-all.sh services     # 只看子服务 logs/services/*.log
#   ./tail-all.sh cosyvoice    # 只看指定服务（cosyvoice/gptsovits/pilottts/omnivoice/fishspeech/fireredtts3）
#   ./tail-all.sh --all        # 同时包含 *.log.stdout（早期崩溃/import 输出）
#   ./tail-all.sh --no-color   # 关闭彩色
#   ./tail-all.sh -n 50        # 每个文件先打印最近 50 行再进入实时跟随
#   ./tail-all.sh -n 0         # 不回放历史，只看启动后的新行
#
# 实现要点:
#   - 用 tail -F（大写）跟踪轮转：日志被 RotatingFileHandler 改名后仍跟随新建的同名文件。
#   - 每个文件起一个后台 tail 进程，输出经 sed 注入彩色 [来源] 前缀，合并到前台。
#   - Ctrl-C 统一清理所有后台 tail。
#   - 文件动态发现（find），新增服务无需改脚本。
#

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# 脚本位于项目根目录，故 PROJECT_DIR 即 SCRIPT_DIR
PROJECT_DIR="$SCRIPT_DIR"
LOGS_DIR="$PROJECT_DIR/logs"

# 解析参数
INCLUDE_STDOUT=false
USE_COLOR=true
# 用 REPLAY_LINES 而非 LINES，避免与 bash 内建变量 LINES（终端行数）重名
REPLAY_LINES=20         # 默认回放每个文件最近 20 行，避免打开后空白干等
FILTER=""

while [ $# -gt 0 ]; do
    case "$1" in
        --all)      INCLUDE_STDOUT=true; shift ;;
        --no-color) USE_COLOR=false; shift ;;
        -n)         REPLAY_LINES="${2:?用法: -n <行数>}"; shift 2 ;;
        -n*)        REPLAY_LINES="${1#-n}"; shift ;;
        main|services) FILTER="$1"; shift ;;
        cosyvoice|gptsovits|pilottts|omnivoice|fishspeech|fireredtts3)
            FILTER="service:$1"; shift ;;
        -h|--help)
            sed -n '2,/^$/p' "$0" | sed 's/^# \?//'
            exit 0 ;;
        *) echo "未知参数: $1（用 --help 查看用法）" >&2; exit 1 ;;
    esac
done

# 校验 -n 参数必须为非负整数，避免误传服务名等非数字值导致 "integer expression expected"
case "$REPLAY_LINES" in
    ''|*[!0-9]*)
        echo "-n 参数必须是数字: $REPLAY_LINES" >&2
        exit 1 ;;
esac

if [ ! -d "$LOGS_DIR" ]; then
    echo "日志目录不存在: $LOGS_DIR" >&2
    echo "请先启动服务: ./start_server.sh start" >&2
    exit 1
fi

# ---------- 收集要 tail 的文件 ----------
# 选取规则：*.log（业务日志）；--all 时再加 *.log.stdout（崩溃输出）。
# 排除轮转备份 *.log.1 *.log.2 ...
gather_files() {
    local pattern="$1"
    # shellcheck disable=SC2086
    find "$LOGS_DIR" -type f -name "$pattern" ! -name '*.log.[0-9]*' 2>/dev/null | sort
}

files=()
if $INCLUDE_STDOUT; then
    while IFS= read -r f; do files+=("$f"); done < <(gather_files '*.log*')
else
    while IFS= read -r f; do files+=("$f"); done < <(gather_files '*.log')
fi

# 应用过滤
filtered=()
for f in "${files[@]}"; do
    rel="${f#$LOGS_DIR/}"
    case "$FILTER" in
        "")           filtered+=("$f") ;;
        main)         [[ "$rel" == main/* ]] && filtered+=("$f") ;;
        services)     [[ "$rel" == services/* ]] && filtered+=("$f") ;;
        # 评审 2567602 高危：子串匹配会误命中（cosyvoice 命中 fcosyvoice.log）——改文件名全等
        service:*)    svc="${FILTER#service:}"; base="${rel##*/}"; [[ "$base" == "$svc.log" || "$base" == "$svc.log.stdout" ]] && filtered+=("$f") ;;
    esac
done
files=("${filtered[@]}")

if [ ${#files[@]} -eq 0 ]; then
    echo "没有匹配的日志文件。" >&2
    echo "已扫描: $LOGS_DIR （过滤: ${FILTER:-无}，含 stdout: $INCLUDE_STDOUT）" >&2
    exit 0
fi

# ---------- 颜色 ----------
# 用 printf 生成真实的 ESC 字符（\033），避免在 sed/awk 替换串里被二次转义。
if $USE_COLOR && [ -t 1 ]; then
    C_RESET=$(printf '\033[0m')
    C_DIM=$(printf '\033[2m')
    COLORS=(
        "$(printf '\033[36m')" "$(printf '\033[33m')" "$(printf '\033[35m')"
        "$(printf '\033[34m')" "$(printf '\033[32m')" "$(printf '\033[91m')"
        "$(printf '\033[94m')" "$(printf '\033[95m')"
    )
else
    C_RESET=''; C_DIM=''; COLORS=( '' )
fi

# ---------- 启动后台 tail ----------
PIDS=()
cleanup() {
    # 杀掉所有后台 tail
    for pid in "${PIDS[@]:-}"; do
        kill "$pid" 2>/dev/null
    done
    wait 2>/dev/null
}
trap cleanup EXIT INT TERM

tail_opts="-F"
if [ "$REPLAY_LINES" -gt 0 ]; then
    tail_opts="-F -n $REPLAY_LINES"
else
    tail_opts="-F -n 0"   # 不打印历史，从当前末尾开始
fi

echo -e "${C_DIM}=== VersTTS 日志聚合（Ctrl-C 退出）===" >&2
echo -e "${C_DIM}监控 ${#files[@]} 个文件:" >&2
for f in "${files[@]}"; do
    echo -e "${C_DIM}  ${f#$LOGS_DIR/}" >&2
done
echo -e "${C_DIM}====================================${C_RESET}" >&2

idx=0
for f in "${files[@]}"; do
    # 来源标签：取文件名去掉 .log / .log.stdout 后缀，主进程文件标 main/app、main/audit
    rel="${f#$LOGS_DIR/}"
    label="$rel"
    # 简化标签：services/cosyvoice.log -> cosyvoice；main/app.log -> app
    case "$rel" in
        main/app.log)        label="app" ;;
        main/app.log.stdout) label="app[stdout]" ;;
        main/audit.log)      label="audit" ;;
        services/*.log)          label="${rel#services/}"; label="${label%.log}" ;;
        services/*.log.stdout)   label="${rel#services/}"; label="${label%.log.stdout}"; label="$label[stdout]" ;;
    esac

    color="${COLORS[$(( idx % ${#COLORS[@]} ))]}"
    idx=$((idx + 1))

    # 后台 tail，每行加彩色前缀。
    # 用 bash while-read 循环注入前缀（printf 输出真实 ESC 字符，无转义问题）；
    # 不用 awk/sed——它们在后台管道里会缓冲导致无输出。
    prefix="${color}[$label]${C_RESET} "
    (
        tail $tail_opts "$f" 2>/dev/null | while IFS= read -r line; do
            printf '%s%s\n' "$prefix" "$line"
        done
    ) &
    PIDS+=($!)
done

# 等待所有后台进程（被 Ctrl-C 时 trap 会清理）
wait
