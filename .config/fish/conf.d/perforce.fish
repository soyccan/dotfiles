if not status is-interactive || not command -q p4
    exit
end

if [ (count $HOME/p4/*) -gt 0 ]
    # P4ROOT is for user scripts to discovery Perforce files,
    # unused by Perforce itself.
    # System may have already defined P4ROOT in /etc/environment,
    # only override it when user has his Perforce clone.
    set -x P4ROOT $HOME/p4
end

set -x P4CONFIG .p4config
