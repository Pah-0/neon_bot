#!/usr/bin/env bash
# In a function so bash reads all of it before running any: updates
# replace this file while it runs
main() {
    clear 2>/dev/null || true
    python3 update.py || exit 1
    while true; do
        # Capture stderr to .bot_stderr.log synchronously so tee flushes
        # before update.py reads it on crash.
        { python3 -m bot 2>&1 1>&3 3>&- | tee .bot_stderr.log >&2; } 3>&1
        code=${PIPESTATUS[0]}
        # Clean exits and stops (Ctrl+C, SIGTERM, SIGKILL) end here as before
        case $code in 0|130|137|143) exit $code ;; esac
        # A crash while testing a PR goes back to main and starts again;
        # any other crash ends here as before
        [ -f .pr_test ] || exit $code
        python3 update.py --revert $code
        if [ -f .pr_test ]; then
            # The PR's update.py predates --revert: update the old way
            rm -f .pr_test && touch update && python3 update.py
        fi
    done
}
main
exit
