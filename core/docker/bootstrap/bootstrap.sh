#!/bin/bash
# Provision agent accounts, repositories, permissions and service tokens once per profile.
# Reuse valid credentials when run again. The completion marker is written last: a failed
# provisioning exits non-zero without it, so the stack does not start on half of its accounts.

set -euo pipefail

: "${GITEA_HOST:=http://gitea:3000}"
: "${GITEA_ADMIN_USER:=chairman}"
: "${GITEA_ADMIN_PASSWORD:?GITEA_ADMIN_PASSWORD required}"
: "${GITEA_ORG:=agensh}"
: "${AGENTS:?AGENTS required (the workers' account names, comma-separated)}"
: "${REPOS:?REPOS required (the team's repositories, comma-separated)}"
: "${BOOTSTRAP_DATA_DIR:=/data}"

TOKENS_DIR="$BOOTSTRAP_DATA_DIR/tokens"
DONE_MARK="$TOKENS_DIR/.bootstrap-done"
ADMIN_TOKEN_FILE="$TOKENS_DIR/admin.token"

mkdir -p "$TOKENS_DIR"
chmod 700 "$TOKENS_DIR"

log() { echo "[bootstrap] $*" >&2; }

# No call waits for ever on a service that stopped answering.
curl() { command curl --connect-timeout 10 --max-time 120 "$@"; }

# Passwords and tokens never go on a command line, which every user of the host can read in the process list:
# curl gets them from a config on a file descriptor (-K), request bodies come on standard input, and jq reads
# them from its environment (env.NAME).
curl_cfg() {   # curl_cfg NAME VALUE: one line of a curl config
    local value="${2//\\/\\\\}"
    value="${value//\"/\\\"}"
    printf '%s = "%s"\n' "$1" "$value"
}
write_secret() {   # write_secret FILE: standard input to FILE, mode 0600, replacing it whole
    local file="$1"
    ( umask 077 && cat > "$file.tmp.$$" ) && mv -f "$file.tmp.$$" "$file"
}

log "Waiting for Gitea at $GITEA_HOST ..."
for i in $(seq 1 120); do
    if curl -fsS "$GITEA_HOST/api/v1/version" >/dev/null 2>&1; then
        log "Gitea up after ${i}s"
        break
    fi
    sleep 1
    if [ "$i" = "120" ]; then
        log "Gitea NOT up after 120s — abort"
        exit 1
    fi
done

admin_check_code=$(curl -s -o /dev/null -w "%{http_code}" \
    -K <(curl_cfg user "${GITEA_ADMIN_USER}:${GITEA_ADMIN_PASSWORD}") \
    "${GITEA_HOST}/api/v1/users/${GITEA_ADMIN_USER}" || true)
if [ "$admin_check_code" != "200" ]; then
    log "Admin user '$GITEA_ADMIN_USER' check failed (HTTP $admin_check_code)."
    log "The stack's gitea-admin-init service creates that account with GITEA_ADMIN_PASSWORD;"
    log "its log says whether it did, and an existing Gitea data directory keeps its first password."
    exit 1
fi
log "Admin user OK"

get_or_create_token() {
    # Reuse a working cached token; otherwise remove its stale namesake before rotation.
    local user="$1" pass="$2" name="$3" scopes_json="$4" out_file="$5"

    if [ -f "$out_file" ]; then
        local tok
        tok=$(cat "$out_file")
        local code
        code=$(curl -s -o /dev/null -w "%{http_code}" \
            -K <(curl_cfg header "Authorization: token $tok") \
            "${GITEA_HOST}/api/v1/user" || true)
        if [ "$code" = "200" ]; then
            log "Token reused for $user from $out_file"
            return 0
        fi
        log "Cached token in $out_file invalid (HTTP $code); will rotate"
    fi

    local existing
    existing=$(curl -fsS -K <(curl_cfg user "${user}:${pass}") \
        "${GITEA_HOST}/api/v1/users/${user}/tokens" | jq -c ".[] | select(.name==\"$name\") | .id" || true)
    for id in $existing; do
        log "Deleting stale token $name (id=$id) for $user"
        curl -fsS -K <(curl_cfg user "${user}:${pass}") -X DELETE \
            "${GITEA_HOST}/api/v1/users/${user}/tokens/${id}" >/dev/null
    done

    local body
    body=$(jq -nc --arg n "$name" --argjson s "$scopes_json" '{name:$n, scopes:$s}')
    local resp
    resp=$(curl -fsS -K <(curl_cfg user "${user}:${pass}") \
        -H "Content-Type: application/json" \
        -X POST "${GITEA_HOST}/api/v1/users/${user}/tokens" --data-binary @- <<<"$body")
    local sha1
    sha1=$(echo "$resp" | jq -r '.sha1')
    if [ -z "$sha1" ] || [ "$sha1" = "null" ]; then
        log "FAILED creating token for $user: $resp"
        exit 1
    fi
    write_secret "$out_file" <<<"$sha1"
    log "Token created for $user → $out_file"
}

ADMIN_SCOPES='["write:admin","write:repository","write:user","write:organization","write:issue","read:issue"]'
get_or_create_token "$GITEA_ADMIN_USER" "$GITEA_ADMIN_PASSWORD" "agensh-admin" "$ADMIN_SCOPES" "$ADMIN_TOKEN_FILE"
ADMIN_TOKEN=$(cat "$ADMIN_TOKEN_FILE")

api_token() {
    local m="$1" p="$2" d="${3:-}"
    if [ -n "$d" ]; then
        curl -fsS -K <(curl_cfg header "Authorization: token $ADMIN_TOKEN") \
            -H "Content-Type: application/json" \
            -X "$m" "${GITEA_HOST}${p}" --data-binary @- <<<"$d"
    else
        curl -fsS -K <(curl_cfg header "Authorization: token $ADMIN_TOKEN") \
            -X "$m" "${GITEA_HOST}${p}"
    fi
}

api_token_status() {   # the HTTP status, 000 when there was no answer
    local m="$1" p="$2" d="${3:-}"
    if [ -n "$d" ]; then
        curl -s -o /dev/null -w "%{http_code}" \
            -K <(curl_cfg header "Authorization: token $ADMIN_TOKEN") \
            -H "Content-Type: application/json" \
            -X "$m" "${GITEA_HOST}${p}" --data-binary @- <<<"$d" || true
    else
        curl -s -o /dev/null -w "%{http_code}" \
            -K <(curl_cfg header "Authorization: token $ADMIN_TOKEN") \
            -X "$m" "${GITEA_HOST}${p}" || true
    fi
}

make_repo_private() {
    api_token PATCH "/api/v1/repos/$1/$2" '{"private":true}' >/dev/null
}

IFS=',' read -r -a AGENT_LIST <<<"$AGENTS"
IFS=',' read -r -a REPO_LIST <<<"$REPOS"

# The team's repositories are private: only the team's accounts read the workers' code.
if [ -f "$DONE_MARK" ]; then
    for repo in "${REPO_LIST[@]}"; do make_repo_private "$GITEA_ORG" "$repo"; done
    log "Already provisioned; repository privacy enforced"
    exit 0
fi


ensure_user() {
    local name="$1"
    local password="$2"
    local code
    code=$(api_token_status GET "/api/v1/users/${name}")
    if [ "$code" != "200" ]; then
        local body
        body=$(PASSWORD="$password" jq -nc --arg u "$name" \
            --arg e "${name}@agensh.local" \
            '{username:$u, password:env.PASSWORD, email:$e, must_change_password:false}')
        api_token POST "/api/v1/admin/users" "$body" >/dev/null
        log "User $name created"
    else
        log "User $name exists"
    fi
    local pbody
    pbody=$(PASSWORD="$password" jq -nc --arg n "$name" \
        '{source_id:0, login_name:$n, max_repo_creation:0, password:env.PASSWORD, must_change_password:false}')
    api_token PATCH "/api/v1/admin/users/${name}" "$pbody" >/dev/null
    log "User $name max_repo_creation=0 enforced, password synced to file"
}

PASSWORDS_DIR="$TOKENS_DIR"
# Persist passwords because the router's Gitea SSE feed requires browser-form login.

for agent in "${AGENT_LIST[@]}"; do
    pwfile="$PASSWORDS_DIR/agent-${agent}.password"
    if [ ! -f "$pwfile" ]; then
        openssl rand -hex 16 | write_secret "$pwfile"
    fi
    pw=$(cat "$pwfile")
    ensure_user "$agent" "$pw"
    AGENT_SCOPES='["read:repository","write:repository","write:issue","write:user","read:notification"]'
    get_or_create_token "$agent" "$pw" "agensh-agent" "$AGENT_SCOPES" "$TOKENS_DIR/agent-${agent}.token"
done

# Optional human product owner shares the coders team; password kept in tokens dir.
HUMAN_USER="${AGENSH_HUMAN:-}"
# The owner's account is created with a password of its own: an administrator's would be replaced.
case "$HUMAN_USER" in
    "$GITEA_ADMIN_USER"|"${MATTERMOST_ADMIN_USER:-}")
        [ -z "$HUMAN_USER" ] || { log "FATAL: AGENSH_HUMAN names an administrator account: $HUMAN_USER"; exit 1; } ;;
esac
if [ -n "$HUMAN_USER" ]; then
    human_pwfile="$PASSWORDS_DIR/human-${HUMAN_USER}.password"
    if [ ! -f "$human_pwfile" ]; then
        openssl rand -hex 16 | write_secret "$human_pwfile"
    fi
    ensure_user "$HUMAN_USER" "$(cat "$human_pwfile")"
fi

ensure_org() {
    local code
    code=$(api_token_status GET "/api/v1/orgs/${GITEA_ORG}")
    if [ "$code" = "200" ]; then
        log "Org ${GITEA_ORG} exists"
        return 0
    fi
    local body
    body=$(jq -nc --arg n "$GITEA_ORG" \
        '{username:$n, full_name:"agensh", visibility:"public", repo_admin_change_team_access:true}')
    api_token POST "/api/v1/orgs" "$body" >/dev/null
    log "Org ${GITEA_ORG} created"
}

team_id_of() {
    local name="$1"
    api_token GET "/api/v1/orgs/${GITEA_ORG}/teams/search?q=${name}" \
        | jq -r ".data[]? | select(.name==\"${name}\") | .id" | head -n1
}

ensure_team() {
    local name="$1" permission="$2"
    local id
    id=$(team_id_of "$name" || true)
    local body
    body=$(jq -nc --arg n "$name" --arg p "$permission" '{
        name:$n, permission:$p, can_create_org_repo:false, includes_all_repositories:true,
        units:["repo.code","repo.issues","repo.pulls","repo.releases","repo.wiki","repo.ext_wiki","repo.ext_issues","repo.projects"],
        units_map:{"repo.code":$p,"repo.issues":$p,"repo.pulls":$p,"repo.releases":$p,"repo.wiki":$p,"repo.ext_wiki":$p,"repo.ext_issues":$p,"repo.projects":$p}
    }')
    if [ -n "$id" ]; then
        api_token PATCH "/api/v1/teams/${id}" "$body" >/dev/null
        log "Team ${name} updated (id=$id, permission=$permission)"
    else
        api_token POST "/api/v1/orgs/${GITEA_ORG}/teams" "$body" >/dev/null
        log "Team ${name} created (permission=$permission)"
    fi
}

ensure_team_member() {
    local team_name="$1" user="$2"
    local id
    id=$(team_id_of "$team_name" || true)
    if [ -z "$id" ]; then
        log "ERROR: team $team_name not found"; return 1
    fi
    local code
    code=$(api_token_status PUT "/api/v1/teams/${id}/members/${user}")
    case "$code" in
        2*) log "Team ${team_name} += ${user}" ;;
        *) log "ERROR: adding ${user} to team ${team_name} returned HTTP $code"; return 1 ;;
    esac
}

ensure_team_membership_strict() {
    # Keep the Gitea coders team to exactly the configured accounts.
    local team_name="$1"; shift
    local want=("$@")
    local id
    id=$(team_id_of "$team_name" || true)
    [ -z "$id" ] && { log "ERROR: team $team_name missing"; return 1; }
    # Every page of the team: an account left on a later one would keep its access.
    local current="" batch page=1
    while :; do
        batch=$(api_token GET "/api/v1/teams/${id}/members?limit=50&page=${page}" | jq -r '.[].login') \
            || { log "ERROR: cannot list the members of team ${team_name}"; return 1; }
        current+="${batch}"$'\n'
        [ -n "$batch" ] && [ "$(wc -l <<<"$batch")" -ge 50 ] || break
        page=$((page + 1))
    done
    for u in $current; do
        local keep="no"
        for w in "${want[@]}"; do [ "$w" = "$u" ] && keep="yes"; done
        if [ "$keep" = "no" ]; then
            api_token DELETE "/api/v1/teams/${id}/members/${u}" >/dev/null || true
            log "Team ${team_name} -= ${u}"
        fi
    done
    for w in "${want[@]}"; do
        ensure_team_member "$team_name" "$w"
    done
}

ensure_org
ensure_team "coders" "write"
CODERS=("${AGENT_LIST[@]}")
[ -z "$HUMAN_USER" ] || CODERS+=("$HUMAN_USER")
ensure_team_membership_strict "coders" "${CODERS[@]}"

ensure_repo() {
    local repo="$1"
    local code
    code=$(api_token_status GET "/api/v1/repos/${GITEA_ORG}/${repo}")
    if [ "$code" = "200" ]; then
        make_repo_private "$GITEA_ORG" "$repo"
        log "Repo ${GITEA_ORG}/${repo} exists (private)"
        return 0
    fi
    local body
    body=$(jq -nc --arg n "$repo" --argjson init "${REPO_AUTO_INIT:-true}" \
        '{name:$n, private:true, auto_init:$init, default_branch:"main", description:"Agent team collaboration repository"}')
    api_token POST "/api/v1/orgs/${GITEA_ORG}/repos" "$body" >/dev/null
    log "Repo ${GITEA_ORG}/${repo} created"
}

ensure_branch_protection() {
    # Agents integrate through PR merges; direct main pushes are reserved for the admin.
    local repo="$1"
    local body checks
    checks=$(jq -nc --arg c "${AGENSH_REQUIRED_CHECKS:-}" '$c | split(";") | map(select(length > 0))')
    body=$(jq -nc --arg b "main" \
        --arg admin "$GITEA_ADMIN_USER" \
        --argjson checks "$checks" \
        '{branch_name:$b,
          enable_push:true,
          enable_push_whitelist:true,
          push_whitelist_usernames:[$admin],
          push_whitelist_teams:[],
          push_whitelist_deploy_keys:false,
          required_approvals:0,
          enable_approvals_whitelist:true,
          approvals_whitelist_username:[],
          approvals_whitelist_teams:[],
          enable_merge_whitelist:true,
          merge_whitelist_usernames:[],
          merge_whitelist_teams:["coders"],
          dismiss_stale_approvals:false,
          block_on_rejected_reviews:false,
          block_on_official_review_requests:false,
          block_on_outdated_branch:false,
          require_code_owner_review:false,
          enable_status_check:($checks | length > 0),
          status_check_contexts:$checks}')
    local code
    code=$(api_token_status GET "/api/v1/repos/${GITEA_ORG}/${repo}/branch_protections/main")
    if [ "$code" = "200" ]; then
        api_token PATCH "/api/v1/repos/${GITEA_ORG}/${repo}/branch_protections/main" "$body" >/dev/null
        log "Branch protection updated on ${GITEA_ORG}/${repo}/main"
    else
        api_token POST "/api/v1/repos/${GITEA_ORG}/${repo}/branch_protections" "$body" >/dev/null
        log "Branch protection created on ${GITEA_ORG}/${repo}/main"
    fi
}

ensure_agent_unwatched() {
    # Avoid broadcasting every repository action to every worker through auto-watch.
    local repo="$1" agent="$2"
    local pwfile="$TOKENS_DIR/agent-${agent}.token"
    local agent_token
    agent_token=$(cat "$pwfile")
    local code
    code=$(curl -s -o /dev/null -w "%{http_code}" \
        -K <(curl_cfg header "Authorization: token $agent_token") \
        -X DELETE "${GITEA_HOST}/api/v1/repos/${GITEA_ORG}/${repo}/subscription" || true)
    case "$code" in
        204|404) ;;
        *) log "WARN: unwatch ${agent}@${repo} returned HTTP $code (continuing)" ;;
    esac
    log "Unwatched ${agent} on ${GITEA_ORG}/${repo}"
}

ensure_labels() {
    # Labels read by CI/main-health hooks (e.g. fix-main); the stack passes them separated by semicolons.
    local repo="$1" label existing
    local -a wanted
    [ -n "${AGENSH_LABELS:-}" ] || return 0
    existing=$(api_token GET "/api/v1/repos/${GITEA_ORG}/${repo}/labels?limit=50" | jq -r '.[].name' || true)
    IFS=';' read -r -a wanted <<<"$AGENSH_LABELS"
    for label in "${wanted[@]}"; do
        [ -n "$label" ] || continue
        if grep -qxF "$label" <<<"$existing"; then
            log "Label ${label} exists on ${GITEA_ORG}/${repo}"
            continue
        fi
        api_token POST "/api/v1/repos/${GITEA_ORG}/${repo}/labels" \
            "$(jq -nc --arg n "$label" '{name:$n, color:"#d93f0b",
                description:(if $n == "fix-main" then "Fixes a failing main; may merge while main is red"
                             else "Read by the run'"'"'s skills" end)}')" >/dev/null
        log "Label ${label} created on ${GITEA_ORG}/${repo}"
    done
}

for repo in "${REPO_LIST[@]}"; do
    ensure_repo "$repo"
    ensure_branch_protection "$repo"
    ensure_labels "$repo"
    for agent in "${AGENT_LIST[@]}"; do
        ensure_agent_unwatched "$repo" "$agent"
    done
done

RUNNER_TOKEN_FILE="$TOKENS_DIR/runner.token"
runner_tok=$(api_token GET "/api/v1/admin/runners/registration-token" 2>/dev/null \
    | jq -r '.token // empty' || true)
if [ -n "$runner_tok" ]; then
    write_secret "$RUNNER_TOKEN_FILE" <<<"$runner_tok"
    log "Runner registration token written to $RUNNER_TOKEN_FILE"
elif [ -n "${AGENSH_REQUIRED_CHECKS:-}" ]; then
    log "ERROR: no runner registration token, and merges require checks only a runner reports (${AGENSH_REQUIRED_CHECKS})"
    exit 1
else
    log "WARN: failed to fetch runner registration token (Actions may be disabled)"
fi

if [ -n "${MATTERMOST_HOST:-}" ]; then
    : "${MATTERMOST_ADMIN_USER:=mmadmin}"
    : "${MATTERMOST_ADMIN_PASSWORD:?MATTERMOST_ADMIN_PASSWORD required when MATTERMOST_HOST set}"
    : "${MATTERMOST_ADMIN_EMAIL:=mmadmin@agensh.local}"
    : "${MATTERMOST_TEAM_NAME:=agensh}"
    : "${MATTERMOST_TEAM_DISPLAY:=agensh}"

    # Every worker needs its chat account and token: the identity service and the routers read them.
    mm_fail() {
        log "ERROR: $*"
        log "Mattermost provisioning failed; not marking this profile as provisioned"
        exit 1
    }

    mm_login() {
        # Print the session token of a login, or nothing.
        PASSWORD="$2" jq -nc --arg u "$1" '{login_id:$u, password:env.PASSWORD}' \
            | curl -sS -i -H "Content-Type: application/json" --data-binary @- \
            "${MATTERMOST_HOST}/api/v4/users/login" 2>/dev/null \
            | awk -F': ' 'tolower($1) == "token" && !seen {gsub(/\r/, ""); print $2; seen = 1}' || true
    }

    mm_admin_curl() { curl -K <(curl_cfg header "Authorization: Bearer $mm_admin_token") "$@"; }

    mm_id() {
        # Print the id in a Mattermost reply. An error reply has an "id" too, the error's, and a status_code.
        jq -r 'select(.status_code == null) | .id // empty' 2>/dev/null || true
    }

    log "MATTERMOST_HOST=$MATTERMOST_HOST — provisioning users + tokens"

    mm_ok=0
    log "Waiting for Mattermost at $MATTERMOST_HOST ..."
    for i in $(seq 1 180); do
        if curl -fsS "$MATTERMOST_HOST/api/v4/system/ping" >/dev/null 2>&1; then
            log "Mattermost up after ${i}s"
            mm_ok=1
            break
        fi
        sleep 1
    done
    [ "$mm_ok" = "1" ] || mm_fail "Mattermost is not up after 180s"

    mm_admin_token=$(mm_login "$MATTERMOST_ADMIN_USER" "$MATTERMOST_ADMIN_PASSWORD")
    if [ -z "$mm_admin_token" ]; then
        log "Mattermost admin login failed; creating admin via /api/v4/users (first user gets system_admin)"
        PASSWORD="$MATTERMOST_ADMIN_PASSWORD" jq -nc --arg u "$MATTERMOST_ADMIN_USER" --arg e "$MATTERMOST_ADMIN_EMAIL" \
                '{username:$u, password:env.PASSWORD, email:$e, allow_marketing:false}' \
            | curl -fsS -X POST -H "Content-Type: application/json" --data-binary @- \
            "${MATTERMOST_HOST}/api/v4/users" >/dev/null || true
        mm_admin_token=$(mm_login "$MATTERMOST_ADMIN_USER" "$MATTERMOST_ADMIN_PASSWORD")
    fi
    [ -n "$mm_admin_token" ] || mm_fail "cannot get a Mattermost admin session"
    log "Mattermost admin session OK"

    team_id=$(mm_admin_curl -sS \
        "${MATTERMOST_HOST}/api/v4/teams/name/${MATTERMOST_TEAM_NAME}" | mm_id || true)
    if [ -z "$team_id" ]; then
        team_id=$(mm_admin_curl -sS -H "Content-Type: application/json" \
            -X POST -d "$(jq -nc --arg n "$MATTERMOST_TEAM_NAME" --arg d "$MATTERMOST_TEAM_DISPLAY" \
                '{name:$n, display_name:$d, type:"O"}')" \
            "${MATTERMOST_HOST}/api/v4/teams" | mm_id || true)
        [ -n "$team_id" ] || mm_fail "cannot create the Mattermost team ${MATTERMOST_TEAM_NAME}"
        log "Mattermost team ${MATTERMOST_TEAM_NAME} created (id=$team_id)"
    else
        log "Mattermost team ${MATTERMOST_TEAM_NAME} exists (id=$team_id)"
    fi

    ensure_mm_user_token() {
        # Share the worker identity/password with Gitea and cache its chat session.
        local agent="$1"
        local password_file="$TOKENS_DIR/agent-${agent}.password"
        local mm_token_file="$TOKENS_DIR/agent-${agent}-mm.token"
        local password code
        password=$(cat "$password_file")

        if [ -f "$mm_token_file" ]; then
            local tok
            tok=$(cat "$mm_token_file")
            code=$(curl -s -o /dev/null -w "%{http_code}" -K <(curl_cfg header "Authorization: Bearer $tok") \
                "${MATTERMOST_HOST}/api/v4/users/me" || true)
            if [ "$code" = "200" ]; then
                log "Mattermost token reused for $agent"
                return 0
            fi
        fi

        local user_id user_resp
        user_id=$(mm_admin_curl -sS \
            "${MATTERMOST_HOST}/api/v4/users/username/${agent}" | mm_id)
        if [ -z "$user_id" ]; then
            user_resp=$(PASSWORD="$password" jq -nc --arg u "$agent" --arg e "${agent}@agensh.local" \
                    '{username:$u, password:env.PASSWORD, email:$e}' \
                | mm_admin_curl -sS -H "Content-Type: application/json" -X POST --data-binary @- \
                "${MATTERMOST_HOST}/api/v4/users" || true)
            user_id=$(mm_id <<<"$user_resp")
            if [ -z "$user_id" ]; then
                log "ERROR: Mattermost user $agent was not created: $(head -c 200 <<<"$user_resp")"
                return 1
            fi
            log "Mattermost user $agent created (id=$user_id)"
        fi

        # A password that did not take shows as the failed login below.
        PASSWORD="$password" jq -nc '{new_password:env.PASSWORD}' \
            | mm_admin_curl -sS -o /dev/null -H "Content-Type: application/json" -X PUT --data-binary @- \
            "${MATTERMOST_HOST}/api/v4/users/${user_id}/password" || true

        mm_admin_curl -sS -o /dev/null -H "Content-Type: application/json" \
            -X POST -d "$(jq -nc --arg t "$team_id" --arg u "$user_id" '{team_id:$t, user_id:$u}')" \
            "${MATTERMOST_HOST}/api/v4/teams/${team_id}/members" || true
        code=$(mm_admin_curl -s -o /dev/null -w "%{http_code}" \
            "${MATTERMOST_HOST}/api/v4/teams/${team_id}/members/${user_id}" || true)
        if [ "$code" != "200" ]; then
            log "ERROR: Mattermost user $agent is not a member of team ${MATTERMOST_TEAM_NAME} (HTTP $code)"
            return 1
        fi

        local sess
        sess=$(mm_login "$agent" "$password")
        if [ -z "$sess" ]; then
            log "ERROR: cannot log in to Mattermost as $agent"
            return 1
        fi
        write_secret "$mm_token_file" <<<"$sess" || return 1
        log "Mattermost token written for $agent → $mm_token_file"
    }

    for agent in "${AGENT_LIST[@]}"; do
        ensure_mm_user_token "$agent" || mm_fail "no Mattermost account and token for $agent"
    done
    if [ -n "$HUMAN_USER" ]; then
        # The human signs in with the password; only the account and its team membership are needed.
        cp "$human_pwfile" "$TOKENS_DIR/agent-${HUMAN_USER}.password"
        human_ok=1
        ensure_mm_user_token "$HUMAN_USER" || human_ok=0
        rm -f "$TOKENS_DIR/agent-${HUMAN_USER}.password" "$TOKENS_DIR/agent-${HUMAN_USER}-mm.token"
        [ "$human_ok" = "1" ] || mm_fail "no Mattermost account for the human owner $HUMAN_USER"
    fi
fi

date -u +%FT%TZ > "$DONE_MARK"
log "Bootstrap done."
