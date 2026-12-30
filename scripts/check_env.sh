#!/bin/sh
# Check that the shell can read an env file before anything sources it.
# Usage: ./scripts/check_env.sh [file]   (default .env)
#
# Docker Compose reads NAME=Jane Doe as one value; the shell runs Doe as a
# command. This refuses the lines the shell would run, redirect or fail on,
# and says which. A value the shell only cuts short or changes gets a warning:
# installs start with those today. It never prints a value.
file="${1:-.env}"
[ -f "$file" ] || exit 0

LC_ALL=C awk -v file="$file" -v SQ="'" '
function bad(line, name, why) {
  printf "ERROR: %s line %d%s %s.\n", file, line, (name == "" ? "" : ": " name), why
  problems++
}

function change(why) { if (changed == "") changed = why }

# Is the $ at the front of s safe? Sets skip to the characters it covers.
function dollar(s,    c, name, depth, k) {
  skip = 1
  c = substr(s, 2, 1)
  if (c == "(" || c == "!" || c ~ /[1-9]/) return 0
  if (c == "{") {
    if (!match(s, /^..[A-Za-z_][A-Za-z0-9_]*/)) return 0
    name = substr(s, 3, RLENGTH - 2)
    k = RLENGTH + 1
    c = substr(s, k, 1)
    for (depth = 1; k <= length(s) && depth > 0; k++) {
      if (substr(s, k, 1) == "{") depth++
      if (substr(s, k, 1) == "}") depth--
    }
    if (depth > 0) return 0
    skip = k - 1
    if (index(substr(s, 1, skip), "$(") || index(substr(s, 1, skip), "`")) return 0
    return c != "}" || (name in known) || (name in ENVIRON)
  }
  if (c == "$") { skip = 2; change("has $$, which the shell replaces with a number"); return 1 }
  if (c ~ /[0?#*@-]/) { skip = 2; change("has a $ before 0 ? # * @ or -, which the shell replaces"); return 1 }
  if (c !~ /[A-Za-z_]/) return 1
  match(s, /^.[A-Za-z0-9_]+/)
  skip = RLENGTH
  name = substr(s, 2, RLENGTH - 1)
  return (name in known) || (name in ENVIRON)
}

# Read s as the shell would. Returns what is wrong with it, or "".
function scan(s,    i, c, rest, first) {
  first = 1
  for (i = 1; i <= length(s); i++) {
    c = substr(s, i, 1)
    if (quote == SQ) {
      if (c == SQ) quote = ""
    } else if (c == "\\") {
      if (i == length(s) && quote == "") return "ends in a backslash, which joins the next line to it"
      if (quote == "") change("has a backslash, which the shell drops")
      i++
    } else if (c == "`") {
      return "has a backquote, which runs a command"
    } else if (c == "$") {
      if (!dollar(substr(s, i))) return "has a $ the shell would expand"
      i += skip - 1
    } else if (quote == "\"") {
      if (c == "\"") quote = ""
    } else if (c == SQ || c == "\"") {
      quote = c
      if (!first && !index(substr(s, i + 1), c)) return "has a quote that never closes"
    } else if (c == " " || c == "\t" || c == ";" || c == "&") {
      rest = substr(s, i + 1)
      sub(/^[ \t]+/, "", rest)
      if (rest == "" || substr(rest, 1, 1) == "#") {
        if (c == ";" || c == "&") change("has a " c ", where the shell ends the value")
        return ""
      }
      return "has " (c == ";" || c == "&" ? "a " c : "a space") " outside quotes"
    } else if (index("|<>()", c)) {
      return "has a " c " outside quotes"
    }
    first = 0
  }
  return ""
}

/\r$/ {
  bad(NR, "", "ends in a Windows line break; save the file with Unix ones")
  quote = ""
  exit
}

{
  if (quote == "") {
    start = NR
    changed = ""
    line = $0
    sub(/^[ \t]+/, "", line)
    if (line == "" || substr(line, 1, 1) == "#") next
    exported = sub(/^export[ \t]+/, "", line)
    if (!match(line, /^[A-Za-z_][A-Za-z0-9_]*=/)) {
      if (exported && line ~ /^[A-Za-z_][A-Za-z0-9_]*[ \t]*$/) next
      name = ""
      if (match(line, /^[A-Za-z_][A-Za-z0-9_]*[ \t]*[=:]/)) {
        name = line
        sub(/[ \t]*[=:].*/, "", name)
      }
      bad(NR, name, "is not NAME=value, with no space around the =")
      next
    }
    name = substr(line, 1, RLENGTH - 1)
    why = scan(substr(line, RLENGTH + 1))
  } else {
    why = scan($0)
    if (why != "") why = "opens a quote that does not close where the value ends"
  }
  if (why != "") {
    bad(start, name, why)
    quote = ""
  }
  if (quote == "" && why == "" && changed != "") {
    printf "WARNING: %s line %d: %s %s. Put it in single quotes.\n", file, start, name, changed
  }
  known[name] = 1
}

END {
  if (quote != "") bad(start, name, "has a quote that never closes")
  if (problems) {
    printf "  Put the value in single quotes, as in NAME=%svalue%s (in double quotes if it\n", SQ, SQ
    print "  holds a single quote). The shell and Docker Compose both read that."
    exit 1
  }
}
' "$file" >&2
