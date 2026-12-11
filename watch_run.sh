#!/bin/bash
# watch_run.sh - run a t3000 sequence and stop early when the board/build goes wrong.
#
# The runner returns rc=0 even when the kernel panics mid-sequence, so a plain
# "rc=0" is not a success signal. This wrapper tails the runner log (which also
# carries the UART output) with grep only (no LLM), and aborts on the first hit.
#
# usage: watch_run.sh [-l RUNLOG] [-i IDLE_SEC] [-n STORM_N] [-p EXTRA_REGEX] -- <sequence_runner command...>
#   -l  runner log path            (default /tmp/runner_logs/watch_<ts>.log)
#   -i  abort if the log does not grow for this many seconds (default 300; the
#       compile step prints continuously, UART steps sleep at most ~90 s)
#   -n  abort if the same line (ignoring timestamps) repeats this many times (default 50)
#   -p  extra egrep pattern to treat as fatal
#
# exit codes: the command's rc when it finishes normally and nothing matched,
#   10 fatal pattern matched, 11 log idle, 12 repeated-line storm, 13 command rc!=0
# on abort it writes <RUNLOG>.verdict (reason, matched line, line number, last 30 lines)
# and kills the whole runner process group so the board is not left in a half-driven state.
#
# example:
#   ./watch_run.sh -l /tmp/runner_logs/x.log -- python3 client/sequence_runner.py \
#       --host 10.64.68.116 --device maili --sequence client/sequence/base/tmp/foo.yaml

IDLE=300
STORM=50
EXTRA=""
RUNLOG=""
while getopts "l:i:n:p:" o; do
    case $o in
        l) RUNLOG=$OPTARG ;;
        i) IDLE=$OPTARG ;;
        n) STORM=$OPTARG ;;
        p) EXTRA=$OPTARG ;;
        *) echo "bad option" >&2; exit 2 ;;
    esac
done
shift $((OPTIND - 1))
[ "$1" = "--" ] && shift
[ $# -eq 0 ] && { echo "no command given" >&2; exit 2; }

mkdir -p /tmp/runner_logs
[ -z "$RUNLOG" ] && RUNLOG=/tmp/runner_logs/watch_$(date +%Y%m%d_%H%M%S).log
VERDICT=$RUNLOG.verdict
rm -f "$VERDICT"
: > "$RUNLOG"

# fatal patterns: kernel death, runner step failure, gcc errors
FATAL='Kernel panic|Oops[: ]|Internal error:|synchronous external abort|Unable to handle kernel|BUG: |Step .* FAILED \(on_fail=abort\)|linux_shell FAILED|: error: |make(\[[0-9]+\])?: \*\*\* '
[ -n "$EXTRA" ] && FATAL="$FATAL|$EXTRA"

# run in its own session/process group so we can kill the whole tree
setsid "$@" > "$RUNLOG" 2>&1 &
PID=$!

abort() {  # code reason line lineno
    {
        echo "reason: $2"
        echo "exit_code: $1"
        echo "log: $RUNLOG"
        echo "line_no: $4"
        echo "line: $3"
        echo "--- last 30 lines ---"
        tail -n 30 "$RUNLOG"
    } > "$VERDICT"
    kill -TERM -"$PID" 2>/dev/null; sleep 2; kill -KILL -"$PID" 2>/dev/null
    echo "WATCH ABORT ($2) at line $4: $3"
    echo "verdict: $VERDICT"
    exit "$1"
}

SCANNED=0      # lines already scanned
LASTSIZE=0
LASTGROW=$(date +%s)
while kill -0 "$PID" 2>/dev/null; do
    sleep 5
    SIZE=$(stat -c %s "$RUNLOG")
    NOW=$(date +%s)
    if [ "$SIZE" -ne "$LASTSIZE" ]; then
        LASTSIZE=$SIZE; LASTGROW=$NOW
        TOTAL=$(wc -l < "$RUNLOG")
        if [ "$TOTAL" -gt "$SCANNED" ]; then
            HIT=$(tail -n +$((SCANNED + 1)) "$RUNLOG" | grep -nE -m1 "$FATAL")
            if [ -n "$HIT" ]; then
                N=${HIT%%:*}; L=${HIT#*:}
                abort 10 "fatal pattern" "$L" $((SCANNED + N))
            fi
            # repeated-line storm (e.g. firmware error irq loop), timestamps stripped
            REP=$(tail -n +$((SCANNED + 1)) "$RUNLOG" | sed -E 's/\[ *[0-9]+\.[0-9]+\]//; s/^[0-9-]+ [0-9:,]+ //' \
                  | sort | uniq -c | sort -rn | head -n1)
            CNT=$(echo "$REP" | awk '{print $1}')
            if [ -n "$CNT" ] && [ "$CNT" -ge "$STORM" ]; then
                abort 12 "line repeated $CNT times in one poll" "${REP#* }" "$TOTAL"
            fi
            SCANNED=$TOTAL
        fi
    elif [ $((NOW - LASTGROW)) -ge "$IDLE" ]; then
        abort 11 "log idle for ${IDLE}s" "(no new output)" "$(wc -l < "$RUNLOG")"
    fi
done

wait "$PID"; RC=$?
# the process may have ended between polls: scan the remainder once
if [ "$(wc -l < "$RUNLOG")" -gt "$SCANNED" ]; then
    HIT=$(tail -n +$((SCANNED + 1)) "$RUNLOG" | grep -nE -m1 "$FATAL")
    if [ -n "$HIT" ]; then
        N=${HIT%%:*}; L=${HIT#*:}
        abort 10 "fatal pattern (after exit)" "$L" $((SCANNED + N))
    fi
fi
if [ "$RC" -ne 0 ]; then
    abort 13 "command rc=$RC" "(see tail)" "$(wc -l < "$RUNLOG")"
fi
echo "WATCH OK rc=0, no fatal pattern. log: $RUNLOG"
exit 0
