# A git server inside the cluster, so the drill can push a commit and time how
# long the cluster takes to agree with it. Anonymous push is fine here and only
# here: the cluster is a throwaway kind node with no ingress, and the whole
# point is to script commits without an auth dance. Never run this on a network
# anyone else can reach.
FROM alpine:3.20
RUN apk add --no-cache git git-daemon
RUN mkdir -p /srv/git && git init --bare /srv/git/drill.git \
    && git -C /srv/git/drill.git config http.receivepack true \
    && git -C /srv/git/drill.git config receive.denyCurrentBranch ignore
EXPOSE 9418
CMD ["git", "daemon", "--verbose", "--reuseaddr", "--export-all", \
     "--enable=receive-pack", "--base-path=/srv/git", "/srv/git"]
