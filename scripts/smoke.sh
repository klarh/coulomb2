#!/bin/sh
# Check a build end to end: scripts/smoke.sh CMD...   (e.g. scripts/smoke.sh dist/coulomb)
# Starts a dev server in an empty folder, signs up, posts, and fetches the script.
set -eu
tmp=$(mktemp -d)
port=${PORT:-8791}
root=$PWD
cmd=$1
case $cmd in /*) ;; */*) cmd=$root/$cmd ;; esac
shift
cd "$tmp"
"$cmd" "$@" serve --dev "$tmp/data" --open-signup --port "$port" >"$tmp/log" 2>&1 &
pid=$!
trap 'kill $pid 2>/dev/null || true; wait $pid 2>/dev/null || true; rm -rf "$tmp"' EXIT
url=http://localhost:$port/app
i=0
until curl -sf -o /dev/null "$url/"; do
    i=$((i + 1))
    [ $i -lt 100 ] || { cat "$tmp/log"; exit 1; }
    sleep 0.2
done
csrf() { curl -s -c jar -b jar "$url/" | grep -o "name=csrf value='[^']*'" | head -1 | cut -d"'" -f2; }
t=$(csrf)
curl -sf -c jar -b jar -o /dev/null --data "csrf=$t&name=zed&password=correct+horse+battery" "$url/signup"
t=$(csrf)
curl -sf -c jar -b jar -o /dev/null --data "csrf=$t&text=smoke+test+post&back=/app/" "$url/post"
curl -s -b jar "$url/" | grep -q "smoke test post" || { echo FAIL post; cat "$tmp/log"; exit 1; }
curl -sf "$url/app.js" | grep -q . || { echo FAIL app.js; exit 1; }
echo OK
