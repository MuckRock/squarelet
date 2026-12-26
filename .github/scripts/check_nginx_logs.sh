#!/bin/bash
# Run the production nginx config and check which parts of a URL reach its access log

set -euo pipefail

cd "$(dirname "$0")/../.."
config=$(mktemp)
PORT=80 erb config/nginx.conf.erb > "$config"
chmod 644 "$config"

container=$(docker run -d -v "$config":/etc/nginx/nginx.conf:ro nginx:stable \
    sh -c 'mkdir -p /etc/nginx/logs/nginx && exec nginx')
trap 'docker rm -f "$container" > /dev/null; rm -f "$config"' EXIT

# Each URL, and how it should be logged
cases=(
    "/accounts/login/?next=/foi/&url_auth_token=SECRET" "/accounts/login/?next=/foi/&url_auth_token=REDACTED"
    "/accounts/login/?url_auth_token=SECRET&next=/foi/" "/accounts/login/?url_auth_token=REDACTED&next=/foi/"
    "/callback?code=SECRET&state=1&token=SECRET&id_token=SECRET" "/callback?code=REDACTED&state=1&token=REDACTED&id_token=REDACTED"
    "/accounts/login/?next=%2Fa%3Furl_auth_token%3DSECRET" "/accounts/login/?next=%2Fa%3Furl_auth_token%3DREDACTED"
    "/accounts/login/?next=%252Fa%253Fb%253D1%2526code%253DSECRET" "/accounts/login/?next=%252Fa%253Fb%253D1%2526code%253DREDACTED"
    "/accounts/password/reset/key/SECRET/" "/accounts/password/reset/key/REDACTED/"
    "/accounts/confirm-email/SECRET/?next=/" "/accounts/confirm-email/REDACTED/?next=/"
    "/organizations/?search=police+dept&page=3" "/organizations/?search=police+dept&page=3"
    "/users/?postcode=02139&page=2" "/users/?postcode=02139&page=2"
)

for _ in {1..20}; do
    docker exec "$container" curl -s -o /dev/null http://localhost/ && break
    sleep 0.5
done

site="https://accounts.muckrock.com"
for ((i = 0; i < ${#cases[@]}; i += 2)); do
    docker exec "$container" curl -s -o /dev/null --max-time 5 \
        -H "X-Forwarded-Proto: https" -H "X-Request-ID: case-$i" \
        -e "$site${cases[i]}" "http://localhost${cases[i]}" || true
done
sleep 1
log=$(docker exec "$container" cat /etc/nginx/logs/nginx/access.log) || {
    docker logs "$container"
    exit 1
}

failed=0
for ((i = 0; i < ${#cases[@]}; i += 2)); do
    expected=${cases[i + 1]}
    line=$(grep "request_id=case-$i\$" <<< "$log" || true)
    if [[ $line != *"\"GET $expected HTTP/1.1\""*"\"$site$expected\""* ]]; then
        echo "FAIL ${cases[i]}"
        echo "  expected $expected"
        echo "  logged   ${line:-nothing}"
        failed=1
    fi
done

[ $failed -eq 0 ] && echo "All $((${#cases[@]} / 2)) URLs were logged as expected."
exit $failed
