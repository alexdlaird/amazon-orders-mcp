#!/usr/bin/env bash

# Docker Hub renders every README image as a block, so badges stack vertically. Converting the
# badge block to a single-row table keeps them side by side there, while GitHub keeps the plain badges.

set -o errexit

README="${1:-README.md}"

awk '
  function flush_badges() {
    if (badge_count == 0) return
    row = "|"
    divider = "|"
    for (i = 1; i <= badge_count; i++) {
      row = row " " all_badges[i] " |"
      divider = divider ":-:|"
    }
    print row
    print divider
    badge_count = 0
  }
  /^\[!\[/ {
    n = split($0, badges, /\) \[!\[/)
    for (i = 1; i <= n; i++) {
      badge = badges[i]
      if (i > 1) badge = "[![" badge
      if (i < n) badge = badge ")"
      all_badges[++badge_count] = badge
    }
    next
  }
  {
    flush_badges()
    print
  }
  END {
    flush_badges()
  }
' "$README"
