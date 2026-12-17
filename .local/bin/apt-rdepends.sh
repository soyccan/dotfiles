#!/usr/bin/env bash
# Print a deduplicated dependency tree of installed APT packages using apt-rdepends.
# Usage: apt-rdepends.sh [PKG ...]
# If no packages are given, defaults to all manually installed packages (apt-mark showmanual).

set -euo pipefail

export LC_ALL=C

readarray -t manual_pkgs < <(apt-mark showmanual | sort)

if (($# > 0)); then
	roots=("$@")
else
	roots=("${manual_pkgs[@]}")
fi

if ((${#roots[@]} == 0)); then
	echo "No packages to inspect." >&2
	exit 1
fi

dep_types="Depends,PreDepends"

apt-rdepends \
	--follow="${dep_types}" \
	--show="${dep_types}" \
	--state-follow=Installed \
	--state-show=Installed \
	"${roots[@]}" 2>/dev/null |
	awk \
		-v manual_list="${manual_pkgs[*]}" \
		-v root_list="${roots[*]}" '
BEGIN {
	n_man = split(manual_list, man_arr, " ")
	for (i = 1; i <= n_man; i++) {
		isman[man_arr[i]] = 1
	}
	n_roots = split(root_list, root_arr, " ")
}
function walk(p, prefix,   i, tag) {
	if (p in seen) {
		print prefix p " [seen]"
		return
	}
	seen[p] = 1
	tag = (prefix != "" && (p in isman)) ? " [manual]" : ""
	print prefix p tag
	for (i = 1; i <= nch[p]; i++) {
		walk(ch[p, i], prefix "  ")
	}
}
/^ / {
	if ($1 == "Depends:" || $1 == "PreDepends:") {
		nch[cur]++
		ch[cur, nch[cur]] = $2
	}
	next
}
NF {
	cur = $1
}
END {
	for (i = 1; i <= n_roots; i++) {
		if (i > 1) {
			print ""
		}
		walk(root_arr[i], "")
	}
}
'
