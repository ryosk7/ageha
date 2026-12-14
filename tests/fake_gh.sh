#!/bin/sh
# Stand-in for `gh` in agentkit tests. Logs calls to $FAKE_DIR/gh.log; CI result from $FAKE_GH_CHECKS (pass|fail|none).
echo "$*" >> "$FAKE_DIR/gh.log"
case "$1 $2" in
  "auth status") exit 0 ;;
  "pr list") [ -n "$FAKE_GH_EXISTING" ] && echo "$FAKE_GH_EXISTING"; exit 0 ;;
  "pr create") echo "https://github.com/o/r/pull/1" ;;
  "pr checks")
    case "${FAKE_GH_CHECKS:-pass}" in
      pass) echo "ci  pass" ;;
      none) echo "no checks reported on the 'x' branch" >&2; exit 1 ;;
      fail) echo "ci  fail" ; exit 1 ;;
    esac ;;
  "pr merge") git push -q origin HEAD:refs/heads/main ;;  # simulate the squash merge landing on main
  "pr view") printf '{"mergeCommit":{"oid":"%s"}}\n' "$(git rev-parse HEAD)" ;;
  "pr close") ;;
  *) echo "fake gh: unexpected: $*" >&2; exit 2 ;;
esac
